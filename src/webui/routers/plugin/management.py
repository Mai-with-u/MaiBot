from contextlib import asynccontextmanager, contextmanager, suppress
from fastapi import APIRouter, HTTPException, Request
from pathlib import Path
from threading import Lock
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import asyncio
import shutil

from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.plugin_market import service as market_service
from src.plugin_market.errors import MarketError
from src.plugin_market.releases import PluginRelease, PluginReleaseEntry
from src.plugin_runtime.runner.manifest_validator import ManifestValidator
from src.webui.services.git_mirror_service import (
    apply_fetched_plugin_update,
    clone_repository,
    fetch_repository_updates,
    finish_plugin_update,
    validate_direct_git_url,
    validate_git_branch,
)
from src.webui.services.plugin_config_service import collect_installed_plugins, get_installed_plugins_payload

from .progress import update_progress
from .release_install import (
    _check_tree,
    build_plugin_work_path,
    commit_plugin_candidate,
    install_release,
    preserve_plugin_user_files,
    read_release_receipt,
    replace_plugin_directory,
    run_stopped_plugin_update,
    stop_plugin_runtime,
)
from .schemas import InstallGitPluginRequest, InstallPluginRequest, UninstallPluginRequest, UpdatePluginRequest
from .support import (
    get_plugin_candidate_paths,
    get_plugins_dir,
    is_plugin_install_residue,
    load_manifest_json,
    parse_repository_url,
    remove_tree,
    resolve_mutable_plugin_path,
    resolve_plugin_file_path,
    validate_plugin_id,
)

logger = get_logger("webui.plugin_routes")

router = APIRouter()

_PLUGIN_OPERATION_MUTEX = Lock()
_ACTIVE_PLUGIN_OPERATIONS: Dict[str, str] = {}
_PLUGIN_OPERATION_LABELS = {
    "install": "安装",
    "uninstall": "卸载",
    "update": "更新",
}


def _get_plugin_operation_paths(plugin_id: str) -> Tuple[List[Path], Optional[Path]]:
    """新安装目标排在首位，旧目录与实际安装位置一同参与操作互斥和目录刷新。"""

    target_path, old_format_path = get_plugin_candidate_paths(plugin_id)
    paths = [target_path, old_format_path]
    installed_path = resolve_mutable_plugin_path(plugin_id)
    if installed_path is not None:
        paths.append(installed_path)
    return list(dict.fromkeys(paths)), installed_path


@contextmanager
def _reserve_plugin_operation(
    plugin_id: str, operation: str, paths: Optional[List[Path]] = None
) -> Iterator[None]:
    """为单个插件保留操作权；冲突操作立即返回 409，不等待也不覆盖原进度。"""

    if paths is None:
        paths, _ = _get_plugin_operation_paths(plugin_id)
    operation_keys = {f"id:{plugin_id.casefold()}"}
    operation_keys.update(f"path:{str(path).casefold()}" for path in paths)
    with _PLUGIN_OPERATION_MUTEX:
        conflicting_operation = next(
            (
                _ACTIVE_PLUGIN_OPERATIONS[key]
                for key in operation_keys
                if key in _ACTIVE_PLUGIN_OPERATIONS
            ),
            None,
        )
        if conflicting_operation is not None:
            active_label = _PLUGIN_OPERATION_LABELS[conflicting_operation]
            raise HTTPException(
                status_code=409,
                detail=f"插件 {plugin_id} 正在执行{active_label}操作，请等待完成后重试",
            )
        for key in operation_keys:
            _ACTIVE_PLUGIN_OPERATIONS[key] = operation

    try:
        yield
    finally:
        with _PLUGIN_OPERATION_MUTEX:
            for key in operation_keys:
                if _ACTIVE_PLUGIN_OPERATIONS.get(key) == operation:
                    _ACTIVE_PLUGIN_OPERATIONS.pop(key, None)


async def resolve_release(plugin_id: str, version: str) -> Tuple[PluginReleaseEntry, Optional[PluginRelease]]:
    """安装路由只映射公共服务的错误，不另行获取或筛选版本。"""
    try:
        return await market_service.resolve_release(plugin_id, version)
    except MarketError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=502, detail=f"获取插件发布版本失败：{exc}") from exc


@asynccontextmanager
async def _exclusive_plugin_operation(
    plugin_id: str, operation: str,
) -> AsyncIterator[Tuple[List[Path], Optional[Path]]]:
    """与 ZIP 安装共用目录锁。"""
    paths, installed = await asyncio.to_thread(_get_plugin_operation_paths, plugin_id)
    with _reserve_plugin_operation(plugin_id, operation, paths):
        yield paths, installed


def _operation_error_message(detail: object) -> str:
    """进度只显示冲突说明，HTTP 响应保留完整的文件和版本信息。"""
    return str(detail["message"]) if isinstance(detail, dict) else str(detail)


async def _install_or_update_plugin(request: InstallPluginRequest | UpdatePluginRequest) -> Dict[str, Any]:
    """同一次解析决定互斥目录与安装版本，登记 ID 和 manifest ID 共用锁。"""
    plugin_id = validate_plugin_id(request.plugin_id)
    updating = isinstance(request, UpdatePluginRequest)
    operation = "update" if updating else "install"
    if request.version is not None:
        # 先拒绝内置插件，再请求市场索引。
        await asyncio.to_thread(resolve_mutable_plugin_path, plugin_id)
        entry, release = await resolve_release(plugin_id, request.version)
        plugin_id = validate_plugin_id(entry.manifest_id or entry.id)
        if release is not None:
            # 发布版在运行时文件锁内刷新目录，完成后才向客户端报告成功。
            async with _exclusive_plugin_operation(plugin_id, operation) as (paths, installed):
                try:
                    return await install_release(
                        request.plugin_id, entry, release, existing=installed, plugin_paths=paths, updating=updating,
                        automatic=request.version == "latest",
                        force=request.force if updating else False,
                        expected_commit=request.expected_commit if updating else None,
                    )
                except Exception as exc:
                    message = _operation_error_message(exc.detail if isinstance(exc, HTTPException) else exc)
                    await update_progress(
                        stage="error", progress=0, message="插件版本安装失败", error=message,
                        operation=operation, plugin_id=request.plugin_id,
                    )
                    raise
        request = request.model_copy(update={"plugin_id": plugin_id, "repository_url": entry.repositoryUrl})

    async with _exclusive_plugin_operation(plugin_id, operation) as (paths, installed):
        try:
            if isinstance(request, UpdatePluginRequest):
                result = await _update_from_branch(request, installed, plugin_paths=paths)
                message = f"成功更新 {result['plugin_name']}: {result['old_version']} → {result['new_version']}"
            else:
                if installed is not None:
                    raise HTTPException(status_code=409, detail="插件已安装")
                result = await _install_from_branch(request, paths)
                message = f"成功安装插件: {result['plugin_name']} v{result['version']}"
        except Exception as exc:
            error = _operation_error_message(exc.detail if isinstance(exc, HTTPException) else exc)
            action = _PLUGIN_OPERATION_LABELS[operation]
            logger.exception(f"{action}插件 {plugin_id} 失败: {error}")
            await update_progress(
                stage="error", progress=0, message=f"{action}失败", operation=operation,
                plugin_id=plugin_id, error=error,
            )
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(status_code=500, detail=error) from exc

        async def report_success() -> Dict[str, Any]:
            warnings = result.get("warnings")
            progress_message = f"{message}；{warnings[0]}" if warnings else message
            await update_progress(
                stage="success", progress=100, message=progress_message, operation=operation, plugin_id=plugin_id,
            )
            return result

        return await finish_plugin_update(report_success())


def _require_manifest_plugin_id(manifest: Dict[str, Any]) -> str:
    plugin_id = str(manifest.get("id") or "").strip()
    if not plugin_id:
        raise HTTPException(status_code=400, detail="无效的插件：_manifest.json 缺少 id")
    return plugin_id


def _remove_path(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"拒绝删除符号链接路径: {path}")
    if not path.exists():
        return
    if path.is_dir():
        remove_tree(path)
    else:
        path.unlink()


def _restore_known_user_files(source_plugin_path: Path, target_plugin_path: Path) -> None:
    """只恢复 WebUI 明确管理的用户文件，不自动混入未知文件。"""
    config_path = source_plugin_path / "config.toml"
    if config_path.is_symlink():
        raise HTTPException(status_code=400, detail="插件配置文件不能是符号链接")
    if config_path.is_file():
        target_config_path = target_plugin_path / "config.toml"
        _remove_path(target_config_path)
        shutil.copy2(config_path, target_config_path)

    config_backup_dir = source_plugin_path / "config_back"
    if config_backup_dir.is_dir() and not config_backup_dir.is_symlink():
        target_backup_dir = target_plugin_path / "config_back"
        _remove_path(target_backup_dir)
        shutil.copytree(config_backup_dir, target_backup_dir)


def _read_required_manifest(plugin_path: Path) -> Dict[str, Any]:
    manifest = load_manifest_json(resolve_plugin_file_path(plugin_path, "_manifest.json"))
    if manifest is None:
        raise HTTPException(status_code=400, detail="无效的插件：_manifest.json 不存在或无法读取")
    return manifest


def _validate_branch_manifest(
    plugin_path: Path, expected_plugin_id: str, *, installing: bool = False,
) -> Dict[str, Any]:
    manifest = _read_required_manifest(plugin_path)
    if installing:
        for field in ("manifest_version", "id", "name", "version", "author"):
            if field not in manifest:
                raise HTTPException(status_code=400, detail=f"无效的 _manifest.json: 缺少必需字段: {field}")
    new_plugin_id = _require_manifest_plugin_id(manifest)
    if new_plugin_id != expected_plugin_id:
        raise HTTPException(
            status_code=400,
            detail=f"新版本插件 ID 不匹配：期望 {expected_plugin_id}，实际 {new_plugin_id}",
        )
    return manifest


def _install_residue(paths: List[Path]) -> Optional[Path]:
    """只接管单个空目录或单个仅有 config.toml 的旧目录。"""
    occupied = [path for path in paths if path.exists()]
    if not occupied:
        return None
    if len(occupied) == 1 and is_plugin_install_residue(occupied[0]):
        return occupied[0]
    raise HTTPException(status_code=409, detail="插件目标目录已存在，请先处理现有目录")


async def _run_catalog_safe_file_update(
    manager: Any,
    plugin_id: str,
    plugin_paths: List[Path],
    operation: Callable[[], Awaitable[None]],
) -> Optional[str]:
    """在文件更新锁内执行替换；若替换和运行时激活/恢复已成功，目录刷新失败仅记告警。"""
    operation_completed = False

    async def guarded_operation() -> None:
        nonlocal operation_completed
        await operation()
        operation_completed = True

    try:
        await run_on_main_loop(manager.run_plugin_file_update(guarded_operation, plugin_paths=plugin_paths))
    except Exception as exc:
        if not operation_completed:
            raise
        warning = f"插件目录索引刷新失败：{exc}"
        logger.exception(f"{plugin_id} {warning}")
        return warning
    return None


async def _clone_branch(
    request: InstallPluginRequest | UpdatePluginRequest,
    target: Path,
    previous: Optional[Path],
    expected_id: str,
    plugin_paths: Optional[List[Path]] = None,
) -> Tuple[Dict[str, Any], Path, Optional[str]]:
    """分支安装和非 Git 更新先无锁克隆校验，再停运并在文件锁内原子切换目录。"""
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    updating = isinstance(request, UpdatePluginRequest)
    operation = "update" if updating else "install"
    repo_url, owner, repo = parse_repository_url(request.repository_url)
    candidate = await asyncio.to_thread(build_plugin_work_path, target, ".update_tmp")
    resolved_paths = plugin_paths or [target]

    await update_progress(
        stage="loading", progress=15, message=f"准备克隆仓库: {owner}/{repo}",
        operation=operation, plugin_id=request.plugin_id,
    )
    await clone_repository(
        owner=owner,
        repo=repo,
        target_path=candidate,
        branch=request.branch,
        custom_url=None if (urlsplit(repo_url).hostname or "").lower() == "github.com" else repo_url,
        depth=1,
        operation=operation,
        plugin_id=request.plugin_id,
    )

    try:
        manifest = await asyncio.to_thread(_validate_branch_manifest, candidate, expected_id, installing=not updating)
    except Exception:
        if await asyncio.to_thread(candidate.exists):
            await asyncio.to_thread(remove_tree, candidate)
        raise

    manager = get_plugin_runtime_manager()
    backup_path: Optional[Path] = None

    def swap_directories() -> Path:
        if previous is not None:
            if not updating and not is_plugin_install_residue(previous):
                raise HTTPException(status_code=409, detail="下载期间插件目标目录已改变")
            _restore_known_user_files(previous, candidate)
        backup = build_plugin_work_path(target, ".update_backups")
        replace_plugin_directory(candidate, target, previous, backup)
        return backup

    async def replace_and_reload() -> None:
        nonlocal backup_path
        if updating and previous is not None:
            await asyncio.to_thread(_check_tree, previous)

            async def swap_existing() -> None:
                nonlocal backup_path
                backup_path = await asyncio.to_thread(swap_directories)

            await run_stopped_plugin_update(
                expected_id,
                reason="branch_update",
                operation=swap_existing,
                manager=manager,
            )
            return

        backup_path = await asyncio.to_thread(swap_directories)
        try:
            await manager.activate_installed_plugin(expected_id)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=f"插件文件已安装，但运行时加载失败：{exc}") from exc

    async def commit_with_runtime() -> Tuple[Dict[str, Any], Path, Optional[str]]:
        refresh_warning = await _run_catalog_safe_file_update(
            manager, request.plugin_id, resolved_paths, replace_and_reload,
        )
        assert backup_path is not None
        return manifest, backup_path, refresh_warning

    return await commit_plugin_candidate(candidate, commit_with_runtime())


async def _update_non_git_plugin(
    plugin_id: str,
    plugin_path: Path,
    old_manifest: Dict[str, Any],
    request: UpdatePluginRequest,
    plugin_paths: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    old_manifest_id = _require_manifest_plugin_id(old_manifest)
    new_manifest, backup_path, refresh_warning = await _clone_branch(
        request, plugin_path, plugin_path, old_manifest_id, plugin_paths=plugin_paths,
    )
    result: Dict[str, Any] = {
        "success": True,
        "message": "插件更新成功",
        "plugin_id": plugin_id,
        "plugin_name": str(new_manifest.get("name", plugin_id)),
        "old_version": str(old_manifest.get("version", "unknown")),
        "new_version": str(new_manifest.get("version", "unknown")),
        "update_mode": "reinstall_from_backup",
        "backup_path": str(backup_path),
    }
    if refresh_warning is not None:
        result["warnings"] = [refresh_warning]
    return result


@router.post("/install")
async def install_plugin(request: InstallPluginRequest) -> Dict[str, Any]:
    return await _install_or_update_plugin(request)


@router.post("/install-git")
async def install_plugin_git(request: InstallGitPluginRequest) -> Dict[str, Any]:
    """从自定义 HTTP/HTTPS Git 仓库克隆并安装或覆盖更新插件（覆盖时保留配置与数据）。"""
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    validated_url = validate_direct_git_url(request.repository_url)
    _, owner, repo = parse_repository_url(validated_url)
    normalized_branch = request.branch.strip() or None if isinstance(request.branch, str) else None
    if normalized_branch is not None:
        normalized_branch = validate_git_branch(normalized_branch)

    plugins_root = await asyncio.to_thread(get_plugins_dir)
    candidate = await asyncio.to_thread(build_plugin_work_path, plugins_root / "git_install", ".update_tmp")

    await update_progress(
        stage="loading",
        progress=15,
        message=f"准备克隆 Git 仓库: {owner}/{repo}",
        operation="install",
    )
    clone_result = await clone_repository(
        owner=owner,
        repo=repo,
        target_path=candidate,
        branch=normalized_branch,
        custom_url=validated_url,
        depth=1,
        operation="install",
    )

    try:
        await asyncio.to_thread(_check_tree, candidate)
        validator = ManifestValidator(log_errors=False)
        parsed_manifest = await asyncio.to_thread(validator.load_from_plugin_path, candidate)
        if parsed_manifest is None:
            raise HTTPException(status_code=400, detail=f"插件校验失败：{'；'.join(validator.errors)}")
        plugin_id = validate_plugin_id(parsed_manifest.id)
        raw_manifest = await asyncio.to_thread(_read_required_manifest, candidate)
        await asyncio.to_thread(_get_plugin_operation_paths, plugin_id)
    except Exception:
        if await asyncio.to_thread(candidate.exists):
            await asyncio.to_thread(remove_tree, candidate)
        raise

    async def finalize_git_install() -> Dict[str, Any]:
        reserve_operation = "update" if request.overwrite else "install"
        async with _exclusive_plugin_operation(plugin_id, reserve_operation) as (resolved_paths, installed):
            target = resolved_paths[0]
            if installed is not None and not request.overwrite:
                raise HTTPException(status_code=409, detail=f"插件 {plugin_id} 已安装，请勾选覆盖更新或直接更新")

            updating = installed is not None
            operation = "update" if updating else "install"
            previous = installed if updating else await asyncio.to_thread(_install_residue, resolved_paths)
            manager = get_plugin_runtime_manager()

            async def replace_and_reload() -> None:
                def swap_directories() -> Path:
                    if updating and previous is not None:
                        _check_tree(previous)
                        preserve_plugin_user_files(previous, candidate)
                    elif previous is not None:
                        if not is_plugin_install_residue(previous):
                            raise HTTPException(status_code=409, detail="下载期间插件目标目录已改变")
                        _restore_known_user_files(previous, candidate)
                    backup = build_plugin_work_path(target, ".update_backups")
                    replace_plugin_directory(candidate, target, previous, backup)
                    return backup

                if updating and previous is not None:
                    async def swap_existing() -> None:
                        await asyncio.to_thread(swap_directories)

                    await run_stopped_plugin_update(
                        plugin_id,
                        reason="git_install_update",
                        operation=swap_existing,
                        manager=manager,
                    )
                    return

                await asyncio.to_thread(swap_directories)
                try:
                    await manager.activate_installed_plugin(plugin_id)
                except RuntimeError as exc:
                    raise HTTPException(status_code=409, detail=f"插件文件已安装，但运行时加载失败：{exc}") from exc

            refresh_warning = await _run_catalog_safe_file_update(
                manager, plugin_id, resolved_paths, replace_and_reload,
            )
            action_label = "更新" if updating else "安装"
            message = f"成功从 Git 仓库{action_label}插件: {parsed_manifest.name} v{parsed_manifest.version}"
            if refresh_warning is not None:
                message = f"{message}；{refresh_warning}"
            await update_progress(
                stage="success",
                progress=100,
                message=message,
                operation=operation,
                plugin_id=plugin_id,
            )
            payload: Dict[str, Any] = {
                "success": True,
                "message": message,
                "plugin_id": plugin_id,
                "plugin_name": str(raw_manifest.get("name", parsed_manifest.name)),
                "version": parsed_manifest.version,
                "path": str(target),
                "updated": updating,
                "branch": clone_result["branch"],
                "repository_url": validated_url,
            }
            if refresh_warning is not None:
                payload["warnings"] = [refresh_warning]
            return payload

    return await commit_plugin_candidate(candidate, finalize_git_install())


async def _install_from_branch(request: InstallPluginRequest, paths: List[Path]) -> Dict[str, Any]:
    plugin_id = request.plugin_id
    target = paths[0]
    previous = await asyncio.to_thread(_install_residue, paths)
    manifest, _, refresh_warning = await _clone_branch(request, target, previous, plugin_id, plugin_paths=paths)
    result: Dict[str, Any] = {
        "success": True,
        "message": "插件安装成功",
        "plugin_id": plugin_id,
        "plugin_name": manifest["name"],
        "version": manifest["version"],
        "path": str(target),
    }
    if refresh_warning is not None:
        result["warnings"] = [refresh_warning]
    return result


@router.post("/uninstall")
async def uninstall_plugin(request: UninstallPluginRequest) -> Dict[str, Any]:
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    plugin_id = validate_plugin_id(request.plugin_id)
    async with _exclusive_plugin_operation(plugin_id, "uninstall") as (paths, plugin_path):
        try:
            if plugin_path is None:
                raise HTTPException(status_code=404, detail="插件未安装或已被删除")
            manifest = await asyncio.to_thread(_read_required_manifest, plugin_path)
            plugin_name = str(manifest.get("name", plugin_id))
            runtime_plugin_id = _require_manifest_plugin_id(manifest)

            async def stop_and_remove() -> None:
                # 停止与删除共用运行时文件锁，避免源码监听在两步之间重新加载插件。
                await stop_plugin_runtime(runtime_plugin_id, reason="uninstall")
                await asyncio.to_thread(remove_tree, plugin_path)

            await update_progress(
                stage="loading", progress=30, message=f"正在卸载插件: {plugin_name}",
                operation="uninstall", plugin_id=plugin_id,
            )
            await run_on_main_loop(
                get_plugin_runtime_manager().run_plugin_file_update(stop_and_remove, plugin_paths=paths)
            )
        except Exception as exc:
            if isinstance(exc, HTTPException):
                detail = str(exc.detail)
            elif isinstance(exc, PermissionError):
                detail = "权限不足，无法删除插件文件"
            else:
                detail = str(exc)
            logger.exception(f"卸载插件 {plugin_id} 失败: {detail}")
            await update_progress(
                stage="error", progress=0, message="卸载失败", operation="uninstall", plugin_id=plugin_id, error=detail,
            )
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(status_code=500, detail=detail) from exc

    logger.info(f"成功卸载插件: {plugin_id} ({plugin_name})")
    await update_progress(
        stage="success", progress=100, message=f"成功卸载插件: {plugin_name}", operation="uninstall", plugin_id=plugin_id,
    )
    return {"success": True, "message": "插件卸载成功", "plugin_id": plugin_id, "plugin_name": plugin_name}


@router.post("/update")
async def update_plugin(
    request: UpdatePluginRequest,
    http_request: Request,
) -> Dict[str, Any]:
    async def watch_disconnect() -> None:
        # 请求体已由 FastAPI 解析完毕，此处直接等待 ASGI 断开事件。
        while True:
            message = await http_request.receive()
            if message["type"] == "http.disconnect":
                return

    update_task = asyncio.create_task(_install_or_update_plugin(request))
    disconnect_task = asyncio.create_task(watch_disconnect())
    try:
        done, _ = await asyncio.wait({update_task, disconnect_task}, return_when=asyncio.FIRST_COMPLETED)
        if update_task in done:
            return await update_task
        await disconnect_task
        update_task.cancel()
        with suppress(asyncio.CancelledError):
            return await update_task
        await update_progress(
            stage="error", progress=0, message="更新已取消", operation="update",
            plugin_id=request.plugin_id, error="更新已取消",
        )
        raise HTTPException(status_code=499, detail="更新已取消")
    finally:
        # 必须等待更新清理完成才释放资源，避免后台继续克隆或占用操作锁。
        for task in (disconnect_task, update_task):
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def _update_from_branch(
    request: UpdatePluginRequest,
    plugin_path: Optional[Path],
    plugin_paths: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    plugin_id = request.plugin_id
    if plugin_path is None:
        raise HTTPException(status_code=404, detail="插件未安装")

    manifest = await asyncio.to_thread(_read_required_manifest, plugin_path)
    if await asyncio.to_thread(read_release_receipt, plugin_path) is not None:
        raise HTTPException(status_code=409, detail="该插件按发布版本安装，请通过版本选择更新，不能使用分支拉取")
    old_version = str(manifest.get("version", "unknown"))
    await update_progress(
        stage="loading", progress=10, message=f"当前版本: {old_version}，准备更新...",
        operation="update", plugin_id=plugin_id,
    )
    if not await asyncio.to_thread((plugin_path / ".git").is_dir):
        return await _update_non_git_plugin(plugin_id, plugin_path, manifest, request, plugin_paths=plugin_paths)

    await update_progress(
        stage="loading", progress=30, message="正在通过 Git 拉取新版本...", operation="update", plugin_id=plugin_id
    )
    source_url = request.repository_url
    if not source_url:
        urls = manifest.get("urls")
        source_url = urls.get("repository") if isinstance(urls, dict) else None
        source_url = source_url or manifest.get("repository_url")

    # 网络 git fetch 在插件保持在线且无文件锁的情况下执行，保留断连取消能力；
    # 本地对象就绪后，再进入文件更新锁停运插件并执行短暂的工作树切换与重载。
    branch = request.branch.strip() or None if isinstance(request.branch, str) else None
    target_ref = await fetch_repository_updates(
        repository_path=plugin_path,
        branch=branch,
        remote_url=source_url,
        direct=request.direct,
    )

    runtime_plugin_id = _require_manifest_plugin_id(manifest)
    resolved_paths = plugin_paths or [plugin_path]
    manager = get_plugin_runtime_manager()
    pull_result: Optional[Dict[str, Any]] = None

    async def stop_swap_and_resume() -> None:
        async def apply_only() -> None:
            nonlocal pull_result
            pull_result = await apply_fetched_plugin_update(
                repository_path=plugin_path,
                target=target_ref,
                force=request.force,
                expected_commit=request.expected_commit,
            )

        await run_stopped_plugin_update(
            runtime_plugin_id,
            reason="branch_update",
            operation=apply_only,
            manager=manager,
            failure_prefix="Git 更新失败",
        )

    refresh_warning = await finish_plugin_update(
        _run_catalog_safe_file_update(manager, plugin_id, resolved_paths, stop_swap_and_resume)
    )
    assert pull_result is not None

    # Git 写入前已校验固定提交的插件 ID，版本与名称也取自同一份清单。
    new_manifest = pull_result["manifest"]
    new_version = str(new_manifest.get("version", "unknown"))
    logger.info(f"成功更新插件: {plugin_id} {old_version} → {new_version}")
    response_payload: Dict[str, Any] = {
        "success": True,
        "message": "插件更新成功",
        "plugin_id": plugin_id,
        "plugin_name": str(new_manifest.get("name", plugin_id)),
        "old_version": old_version,
        "new_version": new_version,
        "update_mode": "git_pull",
        "backup_path": pull_result.get("backup_path"),
    }
    if refresh_warning is not None:
        response_payload["warnings"] = [refresh_warning]
    return response_payload


@router.get("/installed")
async def get_installed_plugins() -> Dict[str, Any]:
    return await get_installed_plugins_payload()


@router.get("/usage")
async def get_plugin_usage() -> Dict[str, Dict[str, float]]:
    """只读取主循环内的累计时长，供列表刷新提醒；不扫描插件目录。"""
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    async def read_usage() -> Dict[str, float]:
        return get_plugin_runtime_manager().get_plugin_usage_seconds()

    return {"usage_seconds": await run_on_main_loop(read_usage())}


_collect_installed_plugins = collect_installed_plugins
