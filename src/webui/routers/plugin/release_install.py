"""按索引中固定的 commit 安装插件，校验失败不改动现有目录。"""

from fastapi import HTTPException
from packaging.version import Version
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Tuple, TypeVar
from uuid import uuid4

import asyncio
import json
import shutil
import subprocess

from src.common.code_update import (
    backup_code, replace_code, restore_code, update_conflict,
)
from src.plugin_market.releases import PluginRelease, PluginReleaseEntry
from src.plugin_runtime.plugin_catalog import RECEIPT_NAME
from src.plugin_runtime.runner.manifest_validator import ManifestValidator, PluginDependencyDefinition
from src.webui.services.git_mirror_service import clone_repository, finish_plugin_update

from .progress import update_progress
from .support import (
    iter_plugin_directories,
    load_manifest_json,
    parse_repository_url,
    remove_tree,
    resolve_plugin_file_path,
)


T = TypeVar("T")


def build_plugin_work_path(target: Path, name: str) -> Path:
    """在插件根目录的专用工作目录下生成尚未占用的候选或备份路径。"""
    plugin_root = target.parent
    directory = plugin_root / name
    if directory.is_symlink() or directory.is_junction() or not directory.resolve().is_relative_to(plugin_root.resolve()):
        raise HTTPException(status_code=400, detail=f"插件工作目录越界或包含链接：{name}")
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{target.name}.{uuid4().hex}"


async def commit_plugin_candidate(candidate: Path, operation: Coroutine[Any, Any, T]) -> T:
    """克隆成功后接管候选目录，等文件替换和运行时重载结束再清理。"""
    async def commit() -> T:
        try:
            return await operation
        finally:
            if await asyncio.to_thread(candidate.exists):
                await asyncio.to_thread(remove_tree, candidate)

    return await finish_plugin_update(commit())


def replace_plugin_directory(candidate: Path, target: Path, previous: Optional[Path], backup: Path) -> None:
    """保留原目录，候选目录移入失败时恢复原位置。"""
    if target != previous and target.exists():
        raise HTTPException(status_code=409, detail="插件目标目录已存在")
    if previous is not None:
        previous.rename(backup)
    try:
        candidate.rename(target)
    except OSError:
        if previous is not None:
            backup.rename(previous)
        raise


def read_release_receipt(plugin_path: Path) -> Optional[Dict[str, Any]]:
    receipt_path = resolve_plugin_file_path(plugin_path, RECEIPT_NAME)
    if not receipt_path.exists():
        return None
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict):
        raise HTTPException(status_code=409, detail="插件安装记录损坏，请检查 .maibot-release.json")
    return receipt


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=120)
    if result.returncode:
        raise HTTPException(status_code=400, detail=f"Git 操作失败：{result.stderr.decode('utf-8', errors='replace')}")
    return result.stdout.decode("utf-8")


def _check_tree(path: Path) -> None:
    """拒绝链接，确保后续复制、清理只访问当前工作目录内的真实文件。"""
    for child in path.rglob("*"):
        if child.is_symlink() or child.is_junction():
            raise HTTPException(status_code=400, detail=f"插件目录不能包含链接：{child.relative_to(path)}")


def preserve_plugin_user_files(source: Path, candidate: Path) -> None:
    """覆盖安装前从旧插件目录保留 config.toml、config_back 与 data，不复制旧代码文件。"""
    source_root = source.resolve()
    candidate_root = candidate.resolve()
    for name in ("config.toml", "config_back", "data"):
        raw_source = source / name
        if raw_source.is_symlink() or raw_source.is_junction():
            raise HTTPException(status_code=400, detail=f"插件目录不能包含链接：{name}")
        if not raw_source.exists():
            continue
        original = resolve_plugin_file_path(source_root, name)
        destination = resolve_plugin_file_path(candidate_root, name)
        if name == "config.toml":
            if not original.is_file():
                raise HTTPException(status_code=400, detail="原插件 config.toml 不是文件")
            if destination.exists() and not destination.is_file():
                raise HTTPException(status_code=409, detail="新版本 config.toml 不是文件")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, destination)
            continue
        if not original.is_dir():
            raise HTTPException(status_code=400, detail=f"原插件 {name} 不是目录")
        _check_tree(original)
        if destination.exists():
            raise HTTPException(status_code=409, detail=f"新版本代码与本地数据路径冲突：{name}")
        shutil.copytree(original, destination)


def _preserve_user_files(source: Path, target: Path) -> None:
    _check_tree(source)
    names = {"config.toml", "config_back", "data"}
    if (source / ".git").is_dir():
        modified = _git(source, "diff", "HEAD", "--name-only", "-z").split("\0")
        changed_code = [name for name in modified if name and name not in {"config.toml", RECEIPT_NAME}]
        if changed_code:
            raise HTTPException(status_code=409, detail=f"插件存在本地代码修改，请先处理：{', '.join(changed_code)}")
        # 同时保留未跟踪和被忽略的数据文件；运行缓存和虚拟环境不复制到新版本。
        for name in _git(source, "ls-files", "--others", "-z").split("\0"):
            if not name or name == RECEIPT_NAME:
                continue
            if any(part in {".venv", "venv", "__pycache__", ".pytest_cache"} for part in Path(name).parts):
                continue
            names.add(name)
    copied: List[Path] = []
    for name in sorted(names, key=lambda value: (len(Path(value).parts), value)):
        relative = Path(name)
        if any(relative.is_relative_to(parent) for parent in copied):
            continue
        original = resolve_plugin_file_path(source, name)
        if not original.exists():
            continue
        destination = resolve_plugin_file_path(target, name)
        if destination.exists():
            if name != "config.toml":
                raise HTTPException(status_code=409, detail=f"新版本代码与本地数据路径冲突：{name}")
            if not destination.is_file():
                raise HTTPException(status_code=409, detail="新版本 config.toml 不是文件")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if original.is_dir():
            shutil.copytree(original, destination)
        else:
            shutil.copy2(original, destination)
        copied.append(relative)


def _validate_candidate(candidate: Path, entry: PluginReleaseEntry, release: PluginRelease) -> List[str]:
    _check_tree(candidate)
    if _git(candidate, "rev-parse", "HEAD").strip() != release.commit:
        raise HTTPException(status_code=409, detail="Tag 当前指向的 commit 与版本索引不一致，已停止安装")
    # 下载来源与索引必须对应同一份 manifest，不能只比较版本字符串。
    manifest = load_manifest_json(resolve_plugin_file_path(candidate, "_manifest.json"))
    if manifest != release.manifest:
        raise HTTPException(status_code=409, detail="下载的 manifest 与版本索引不一致")
    validator = ManifestValidator(log_errors=False)
    parsed = validator.load_from_plugin_path(candidate)
    if parsed is None:
        raise HTTPException(status_code=400, detail="；".join(validator.errors))
    if parsed.id != entry.manifest_id:
        raise HTTPException(status_code=400, detail="下载的插件 ID 与索引不一致")
    manifests = [
        installed for directory in iter_plugin_directories()
        if (installed := load_manifest_json(directory / "_manifest.json")) is not None
    ]
    available = {
        item["id"]: item["version"] for item in manifests
        if isinstance(item.get("id"), str) and isinstance(item.get("version"), str)
    }
    missing = validator.get_unsatisfied_plugin_dependencies(parsed, available)
    if missing:
        raise HTTPException(status_code=400, detail=f"插件依赖不满足：{'；'.join(missing)}")
    # 其他已安装插件的版本约束仅作提醒，不阻止用户切换基础插件的版本。
    warnings: List[str] = []
    for installed in manifests:
        if installed.get("manifest_version") != 2 or installed.get("id") == parsed.id:
            continue
        for declaration in installed.get("dependencies", []):
            if not isinstance(declaration, dict) or declaration.get("type") != "plugin" or declaration.get("id") != parsed.id:
                continue
            dependency = PluginDependencyDefinition.model_validate(declaration)
            if not validator.is_plugin_dependency_satisfied(dependency, parsed.version):
                warnings.append(
                    f"已安装插件 {installed['name']}（{installed['id']}）要求 {parsed.id} "
                    f"版本 {dependency.version_spec}，本次安装 {parsed.version}，该插件可能无法运行"
                )
    return warnings


def check_existing_code(target: Path, candidate: Path, force: bool) -> None:
    if force or not (target / ".git").is_dir():
        return
    commit = _git(candidate, "rev-parse", "HEAD").strip()
    conflict = update_conflict(target, candidate, commit)
    if conflict:
        raise HTTPException(status_code=409, detail=conflict)


def replace_existing_code(target: Path, candidate: Path, backup: Path) -> None:
    """只备份插件代码与配置，原地保留配置和数据。"""
    _check_tree(target)
    if not (target / ".git").is_dir():
        raise HTTPException(status_code=400, detail="强制替换代码需要 Git 安装")
    commit = _git(candidate, "rev-parse", "HEAD").strip()
    _git(target, "fetch", "--update-shallow", "--no-tags", str(candidate.resolve()), commit)
    backup_code(target, backup, commit)
    try:
        replace_code(target, commit)
    except Exception:
        restore_code(target, backup)
        raise


async def stop_plugin_runtime(plugin_id: str, *, reason: str, manager: Any = None) -> List[str]:
    """在主循环的插件文件锁内停止已加载的插件，由 Runner 决定卸载顺序。"""
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    runtime_manager = manager if manager is not None else get_plugin_runtime_manager()
    stopped: List[str] = []
    for supervisor in runtime_manager.supervisors:
        loaded = supervisor.get_loaded_plugin_ids()
        if plugin_id not in loaded:
            continue
        targets = {plugin_id}
        if reason == "uninstall":
            # 永久删除时沿用同一 Runner 的反向依赖联动，先停依赖方。
            dependencies = runtime_manager._build_registered_dependency_map()
            targets = runtime_manager._collect_reverse_dependents(targets, {key: dependencies[key] for key in loaded})
        result = await supervisor.unload_plugins(sorted(targets), reason=reason)
        if not result.success:
            raise HTTPException(status_code=409, detail=f"停止插件失败：{result.failed_plugins}")
        stopped.extend(result.unloaded_plugins)
    return stopped


async def _resume_runtime(plugin_ids: List[str], *, reason: str = "release_update", manager: Any = None) -> None:
    if not plugin_ids:
        return
    from src.common.runtime_loop import run_on_main_loop
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    runtime_manager = manager if manager is not None else get_plugin_runtime_manager()
    success = await run_on_main_loop(
        runtime_manager.reload_plugins_globally(plugin_ids, reason=reason)
    )
    if not success:
        raise HTTPException(status_code=409, detail="版本文件已替换，但插件重新加载失败，请检查插件运行日志")


async def run_stopped_plugin_update(
    plugin_id: str,
    *,
    reason: str,
    operation: Callable[[], Awaitable[None]],
    manager: Any = None,
    failure_prefix: str = "版本替换失败",
) -> List[str]:
    """先停运已加载插件并执行更新回调，退出时始终尝试恢复先前停运的插件。"""
    stopped: List[str] = []
    failure: Optional[Exception] = None
    try:
        stopped = await stop_plugin_runtime(plugin_id, reason=reason, manager=manager)
        await operation()
    except Exception as exc:
        failure = exc
        raise
    finally:
        if stopped:
            try:
                await _resume_runtime(stopped, reason=reason, manager=manager)
            except Exception as resume_error:
                if failure is not None:
                    detail = failure.detail if isinstance(failure, HTTPException) else str(failure)
                    raise HTTPException(
                        status_code=500,
                        detail=f"{failure_prefix}：{detail}；恢复插件运行也失败：{resume_error}",
                    ) from failure
                raise
    return stopped


async def install_release(
    plugin_id: str,
    entry: PluginReleaseEntry,
    release: PluginRelease,
    *,
    existing: Optional[Path],
    plugin_paths: List[Path],
    updating: bool,
    automatic: bool,
    force: bool = False,
    expected_commit: Optional[str] = None,
) -> Dict[str, Any]:
    from src.common.runtime_loop import run_on_main_loop
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    operation = "update" if updating else "install"
    if force and release.commit != expected_commit:
        raise HTTPException(status_code=409, detail="目标版本已变化，请重新发起更新并确认")
    canonical_id = entry.manifest_id or entry.id
    if updating and existing is None:
        raise HTTPException(status_code=404, detail="插件未安装")
    if not updating and existing is not None:
        raise HTTPException(status_code=409, detail="插件已安装")
    target = existing or plugin_paths[0]

    def prepare_paths() -> Tuple[Optional[str], Path, Path]:
        old_version = None
        if existing is not None:
            old_manifest = load_manifest_json(target / "_manifest.json")
            if old_manifest is None:
                raise HTTPException(409, "已安装插件的清单无法读取")
            old_version = old_manifest["version"]
            read_release_receipt(target)  # 安装记录损坏时在动文件之前报错
            if automatic and old_version and (Version(release.version) < Version(old_version)
                                             or Version(release.version) == Version(old_version) and not force):
                raise HTTPException(status_code=409, detail="当前已是最新兼容版本，不会自动降级或重装")
        elif any(path.exists() for path in plugin_paths):
            raise HTTPException(status_code=409, detail="插件目标目录已存在，请先处理现有目录")
        return old_version, build_plugin_work_path(target, ".update_tmp"), build_plugin_work_path(target, ".update_backups")

    old_version, candidate, backup = await asyncio.to_thread(prepare_paths)
    swapped = False

    async def report_step(progress: int, message: str) -> None:
        # 克隆后的百分比表示处理阶段；等待运行时锁及加载插件也必须报告，避免一直停留在校验文件。
        await update_progress(
            stage="loading", progress=progress, message=message,
            operation=operation, plugin_id=plugin_id,
        )

    def replace_files() -> None:
        receipt_data = {
            "plugin_id": canonical_id, "version": release.version, "tag": release.tag,
            "commit": release.commit, "repository_url": entry.repositoryUrl,
        }
        if existing and force:
            replace_existing_code(target, candidate, backup)
            (target / RECEIPT_NAME).write_text(json.dumps(receipt_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return
        (candidate / RECEIPT_NAME).write_text(json.dumps(receipt_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        replace_plugin_directory(candidate, target, existing, backup)

    async def replace_and_reload() -> None:
        nonlocal swapped
        stopped: List[str] = []
        failure: Optional[Exception] = None
        try:
            if existing:
                # 停止运行时后再备份或复制用户文件，避免更新期间继续写入。
                await report_step(88, "正在检查已安装插件目录...")
                await asyncio.to_thread(_check_tree, target)
                await report_step(90, "正在停止旧版本插件，等待插件退出...")
                stopped = await stop_plugin_runtime(canonical_id, reason="release_update")
                await report_step(92, "正在保留插件配置和本地数据...")
                if not force:
                    await asyncio.to_thread(_preserve_user_files, target, candidate)
            await report_step(95, "正在替换插件版本文件...")
            await asyncio.to_thread(replace_files)
            swapped = True
            if existing is None:
                # 整个目录移入时可能没有源码事件，首次安装必须主动同步运行时。
                try:
                    await report_step(98, "正在同步插件依赖并加载插件...")
                    await get_plugin_runtime_manager().activate_installed_plugin(canonical_id)
                except RuntimeError as exc:
                    raise HTTPException(status_code=409, detail=f"插件文件已安装，但运行时加载失败：{exc}") from exc
        except Exception as exc:
            failure = exc
            raise
        finally:
            # 恢复也处于同一更新事务内，源码监听不能在停止与恢复之间重启运行时。
            if stopped:
                try:
                    await report_step(98, "正在加载新版本插件..." if swapped else "正在恢复原版本插件运行...")
                    await _resume_runtime(stopped)
                except Exception as resume_error:
                    if failure is not None:
                        detail = failure.detail if isinstance(failure, HTTPException) else str(failure)
                        raise HTTPException(status_code=500, detail=f"版本替换失败：{detail}；恢复插件运行也失败：{resume_error}") from failure
                    raise

    async def validate_and_replace() -> List[str]:
        warnings = await asyncio.to_thread(_validate_candidate, candidate, entry, release)
        if existing:
            await asyncio.to_thread(check_existing_code, target, candidate, force)
        await report_step(85, "文件校验通过，等待其他插件操作或运行环境重启完成...")
        await run_on_main_loop(
            get_plugin_runtime_manager().run_plugin_file_update(replace_and_reload, plugin_paths=plugin_paths)
        )
        message = f"已安装发布版本 {release.version}"
        if warnings:
            message += f"；依赖提醒：{'；'.join(warnings)}"
        await update_progress(stage="success", progress=100, message=message, operation=operation, plugin_id=plugin_id)
        return warnings

    await report_step(15, f"下载发布版本 {release.version}")
    _, owner, repo = parse_repository_url(entry.repositoryUrl)
    await clone_repository(
        owner=owner,
        repo=repo,
        target_path=candidate,
        branch=release.tag,
        depth=1,
        operation=operation,
        plugin_id=plugin_id,
    )
    warnings = await commit_plugin_candidate(candidate, validate_and_replace())
    return {
        "success": swapped, "message": "插件版本安装成功", "plugin_id": canonical_id,
        "plugin_name": release.manifest["name"], "version": release.version,
        "old_version": old_version, "new_version": release.version, "commit": release.commit,
        "update_mode": "release", "backup_path": str(backup) if existing else None,
        "warnings": warnings,
    }
