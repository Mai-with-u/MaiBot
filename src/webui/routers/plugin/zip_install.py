"""ZIP 插件安装：隔离解压并校验，通过后才发布到 plugins。"""

from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, Dict, List, Tuple
from zipfile import BadZipFile, ZipFile, ZipInfo

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
import asyncio
import shutil
import stat
import tempfile

from src.common.runtime_loop import run_on_main_loop
from src.plugin_runtime.integration import get_plugin_runtime_manager
from src.plugin_runtime.runner.manifest_validator import ManifestValidator, PluginManifest

from .management import _reserve_plugin_operation
from .release_install import preserve_plugin_user_files, run_stopped_plugin_update
from .support import (
    get_plugin_candidate_paths,
    get_plugins_dir,
    resolve_mutable_plugin_path,
)

router = APIRouter()
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_EXTRACTED_BYTES = 300 * 1024 * 1024
MAX_ZIP_ENTRIES = 10000
_WINDOWS_RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {
    f"{prefix}{index}" for prefix in ("com", "lpt") for index in range(1, 10)
}


def _archive_entries(archive: ZipFile) -> List[Tuple[ZipInfo, PurePosixPath]]:
    """在写入任何文件前检查完整目录表，拒绝路径别名和特殊文件。"""
    infos = archive.infolist()
    if len(infos) > MAX_ZIP_ENTRIES or sum(info.file_size for info in infos) > MAX_EXTRACTED_BYTES:
        raise HTTPException(status_code=400, detail="ZIP 解压后超过 300 MB 或文件数量超过 10000")
    entries: List[Tuple[ZipInfo, PurePosixPath]] = []
    seen = set()
    for info in infos:
        name = info.orig_filename
        path = PurePosixPath(name)
        parts = name.rstrip("/").split("/")
        mode = stat.S_IFMT(info.external_attr >> 16)
        if (
            not name
            or "\\" in name
            or path.is_absolute()
            or any(
                part in {"", ".", ".."}
                or part.endswith((".", " "))
                or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
                or part.split(".")[0].casefold() in _WINDOWS_RESERVED_NAMES
                or part.casefold() in {".git", ".maibot-release.json"}
                for part in parts
            )
            or mode not in {0, stat.S_IFREG, stat.S_IFDIR}
            or bool(info.flag_bits & 1)
        ):
            raise HTTPException(status_code=400, detail=f"ZIP 包含非法路径、链接或加密文件：{name}")
        key = str(path).casefold()
        if key in seen:
            raise HTTPException(status_code=400, detail=f"ZIP 包含重复路径：{name}")
        seen.add(key)
        entries.append((info, path))
    return entries


def _prepare_zip_archive(source: BinaryIO, staging: Path) -> Tuple[Path, PluginManifest]:
    """无锁准备阶段：校验体积、解压到临时目录并验证插件清单。"""
    source.seek(0, 2)
    if source.tell() > MAX_ZIP_BYTES:
        raise HTTPException(status_code=413, detail="ZIP 文件不能超过 100 MB")
    source.seek(0)
    try:
        with ZipFile(source) as archive:
            entries = _archive_entries(archive)
            manifests = [path for info, path in entries if not info.is_dir() and path.name == "_manifest.json"]
            if PurePosixPath("_manifest.json") in manifests:
                root = PurePosixPath(".")
            else:
                candidates = [path.parent for path in manifests if len(path.parts) == 2]
                if len(candidates) != 1:
                    raise HTTPException(
                        status_code=400, detail="ZIP 根目录或唯一一层插件目录中必须包含 _manifest.json"
                    )
                root = candidates[0]
                if any(not path.is_relative_to(root) for _, path in entries):
                    raise HTTPException(status_code=400, detail="ZIP 必须只包含一个插件目录")
            for info, path in entries:
                destination = staging.joinpath(*path.parts)
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as uploaded, destination.open("xb") as output:
                        shutil.copyfileobj(uploaded, output, length=1024 * 1024)
    except (BadZipFile, OSError, RuntimeError, NotImplementedError, EOFError) as exc:
        raise HTTPException(status_code=400, detail=f"ZIP 解压失败：{exc}") from exc

    candidate = staging.joinpath(*root.parts)
    validator = ManifestValidator(log_errors=False)
    manifest = validator.load_from_plugin_path(candidate)
    if manifest is None:
        raise HTTPException(status_code=400, detail=f"插件校验失败：{'；'.join(validator.errors)}")
    return candidate, manifest


def _collect_zip_target_paths(plugin_id: str) -> Tuple[Path, List[Path], List[Path]]:
    """解析 ZIP 安装的目标目录、互斥刷新路径及已安装旧目录。"""
    target, old_target = get_plugin_candidate_paths(plugin_id)
    # 内置插件在这里抛 403；overwrite 也不能覆盖内置目录。
    mutable_path = resolve_mutable_plugin_path(plugin_id)
    all_paths = list(dict.fromkeys(path for path in (target, old_target, mutable_path) if path is not None))
    existing_paths: List[Path] = []
    seen_paths = set()
    for path in all_paths:
        if not path.exists():
            continue
        resolved = path.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        existing_paths.append(path)
    return target, all_paths, existing_paths


def _swap_zip_directory(
    candidate: Path,
    target: Path,
    existing_paths: List[Path],
    plugins_root: Path,
) -> None:
    """原子替换插件目录，覆盖更新时保留配置与数据并在失败时回滚。"""
    if existing_paths:
        preserve_plugin_user_files(existing_paths[0], candidate)
        backup_dir = Path(tempfile.mkdtemp(prefix=".zip-backup-", dir=plugins_root))
        moved: List[Tuple[Path, Path]] = []
        try:
            for index, orig_path in enumerate(existing_paths):
                moved_backup_path = backup_dir / f"{index}_{orig_path.name}"
                orig_path.rename(moved_backup_path)
                moved.append((orig_path, moved_backup_path))
            candidate.rename(target)
        except Exception:
            for orig_path, moved_backup_path in reversed(moved):
                moved_backup_path.rename(orig_path)
            raise
        finally:
            shutil.rmtree(backup_dir, ignore_errors=True)
    else:
        candidate.rename(target)


async def _commit_zip_archive(
    candidate: Path,
    manifest: PluginManifest,
    plugins_root: Path,
    *,
    overwrite: bool,
) -> Dict[str, Any]:
    """受锁切换阶段：停运旧实例后通过统一文件更新事务原子替换并恢复/刷新。"""
    target, plugin_paths, existing_paths = await asyncio.to_thread(_collect_zip_target_paths, manifest.id)
    operation = "update" if existing_paths else "install"
    with _reserve_plugin_operation(manifest.id, operation, plugin_paths):
        # 复核现有目录状态，防止在准备阶段并发发生变化。
        target, plugin_paths, existing_paths = await asyncio.to_thread(_collect_zip_target_paths, manifest.id)
        if existing_paths and not overwrite:
            raise HTTPException(status_code=409, detail=f"插件 {manifest.id} 已安装，请先卸载后再从 ZIP 安装")

        updated = bool(existing_paths)
        manager = get_plugin_runtime_manager()

        async def replace_and_reload() -> None:
            async def swap_only() -> None:
                await asyncio.to_thread(_swap_zip_directory, candidate, target, existing_paths, plugins_root)

            if existing_paths:
                await run_stopped_plugin_update(
                    manifest.id,
                    reason="zip_update",
                    operation=swap_only,
                    manager=manager,
                    failure_prefix="ZIP 替换失败",
                )
            else:
                await swap_only()

        await run_on_main_loop(manager.run_plugin_file_update(replace_and_reload, plugin_paths=plugin_paths))

    return {
        "success": True,
        "plugin_id": manifest.id,
        "path": str(target),
        "updated": updated,
        "message": (
            f"{manifest.name} 更新成功，请重启麦麦使其生效"
            if updated
            else f"{manifest.name} 安装成功，请重启麦麦使其生效"
        ),
    }


@router.post("/install-zip")
async def install_plugin_zip(file: UploadFile = File(...), overwrite: bool = Form(default=False)):
    """在线程池无锁解压并校验，随后停运并通过统一文件更新锁原子替换与刷新索引。"""
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="请选择 ZIP 文件")

    async def publish() -> Dict[str, Any]:
        plugins_root = await asyncio.to_thread(get_plugins_dir)
        plugins_root.mkdir(parents=True, exist_ok=True)
        # 临时目录与目标同处 plugins，确保最终重命名不会跨文件系统；结束时统一清理。
        with TemporaryDirectory(prefix=".zip-install-", dir=plugins_root) as temporary:
            candidate, manifest = await asyncio.to_thread(_prepare_zip_archive, file.file, Path(temporary))
            return await _commit_zip_archive(candidate, manifest, plugins_root, overwrite=overwrite)

    try:
        install_task = asyncio.create_task(publish())
        try:
            return await asyncio.shield(install_task)
        except asyncio.CancelledError:
            # 发布文件的线程不能被取消；等待其收尾后才可关闭上传文件。
            await install_task
            raise
    finally:
        file.file.close()
