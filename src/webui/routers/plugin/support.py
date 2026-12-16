from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException

import json
import re

from src.common.logger import get_logger
from src.common.paths import PACKAGE_ROOT
from src.plugin_runtime.runner.manifest_validator import is_reserved_plugin_directory
from src.webui.services import plugin_config_service as _plugin_service

logger = get_logger("webui.plugin_routes")


def validate_safe_path(user_path: str, base_path: Path) -> Path:
    return _plugin_service.validate_safe_path(user_path, base_path, log=logger)


def _resolve_safe_plugin_directory(plugin_path: Path, plugins_dir: Path, strict: bool) -> Optional[Path]:
    return _plugin_service.resolve_safe_plugin_directory(plugin_path, plugins_dir, strict, log=logger)


def resolve_plugin_file_path(plugin_path: Path, relative_path: str, allow_missing: bool = True) -> Path:
    return _plugin_service.resolve_plugin_file_path(plugin_path, relative_path, allow_missing=allow_missing)


def validate_plugin_id(plugin_id: str) -> str:
    if not plugin_id or not plugin_id.strip():
        logger.warning("非法插件 ID: 空字符串")
        raise HTTPException(status_code=400, detail="插件 ID 不能为空")

    for pattern in ["/", "\\", "\x00", "..", "\n", "\r", "\t"]:
        if pattern in plugin_id:
            logger.warning(f"非法插件 ID 格式: {plugin_id} (包含危险字符)")
            raise HTTPException(status_code=400, detail="插件 ID 包含非法字符")

    if plugin_id.startswith(".") or plugin_id.endswith("."):
        logger.warning(f"非法插件 ID: {plugin_id}")
        raise HTTPException(status_code=400, detail="插件 ID 不能以点开头或结尾")

    return plugin_id


def parse_version(version_str: str) -> Tuple[int, int, int]:
    base_version = re.split(r"[-.](?:snapshot|dev|pre|alpha|beta|rc)", version_str, flags=re.IGNORECASE)[0]
    parts = base_version.split(".")
    if len(parts) < 3:
        parts.extend(["0"] * (3 - len(parts)))

    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except (ValueError, IndexError):
        logger.warning(f"无法解析版本号: {version_str}，返回默认值 (0, 0, 0)")
        return 0, 0, 0


def deep_merge(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    _plugin_service.deep_merge(dst, src)


def normalize_dotted_keys(obj: Dict[str, Any]) -> Dict[str, Any]:
    return _plugin_service.normalize_dotted_keys(obj, log=logger)


def get_plugins_dir() -> Path:
    return _plugin_service.get_plugins_dir()


def get_plugin_config_path(plugin_id: str, plugin_path: Path) -> Path:
    return _plugin_service.get_plugin_config_path(plugin_id, plugin_path)


def get_plugin_candidate_paths(plugin_id: str) -> Tuple[Path, Path]:
    plugins_dir = get_plugins_dir()
    folder_name = plugin_id.replace(".", "_")
    return validate_safe_path(folder_name, plugins_dir), validate_safe_path(plugin_id, plugins_dir)


def is_plugin_install_residue(plugin_path: Path) -> bool:
    """判断目录是否只是卸载失败留下的插件安装残留。"""
    if not plugin_path.exists() or not plugin_path.is_dir() or plugin_path.is_symlink():
        return False

    manifest_path = resolve_plugin_file_path(plugin_path, "_manifest.json")
    if manifest_path.exists():
        return False

    allowed_residue_files = {"config.toml"}
    try:
        return all(entry.is_file() and entry.name in allowed_residue_files for entry in plugin_path.iterdir())
    except OSError:
        return False


def resolve_mutable_plugin_path(plugin_id: str) -> Optional[Path]:
    """文件变更只允许操作唯一匹配的外部插件，未安装返回 None。"""
    path = find_plugin_path_by_id(plugin_id, require_unique=True)
    if path is not None and path.is_relative_to((PACKAGE_ROOT / "plugins" / "built_in").resolve()):
        raise HTTPException(status_code=403, detail="内置插件随本体维护，不允许单独更新或卸载；可在管理页启用或停用")
    return path


def parse_repository_url(repository_url: str) -> Tuple[str, str, str]:
    repo_url = repository_url.rstrip("/").removesuffix(".git")
    parts = repo_url.split("/")
    if len(parts) < 2:
        raise HTTPException(status_code=400, detail="无效的仓库 URL")
    return repo_url, parts[-2], parts[-1]


def load_manifest_json(manifest_path: Path) -> Optional[Dict[str, Any]]:
    return _plugin_service.load_manifest_json(manifest_path, log=logger, json_load=json.load)


def iter_plugin_directories() -> List[Path]:
    """枚举内置与外部插件；可见性和依赖解析使用相同的目录范围。"""
    roots = [PACKAGE_ROOT / "plugins" / "built_in", get_plugins_dir()]
    plugin_directories: List[Path] = []
    for plugins_dir in roots:
        if not plugins_dir.is_dir():
            continue
        for path in plugins_dir.iterdir():
            if is_reserved_plugin_directory(path):
                continue
            safe_path = _resolve_safe_plugin_directory(path, plugins_dir, strict=False)
            if safe_path is not None:
                plugin_directories.append(safe_path)
    return plugin_directories


def find_plugin_path_by_id(plugin_id: str, *, require_unique: bool = False) -> Optional[Path]:
    return _plugin_service.find_plugin_path_by_id(
        plugin_id,
        require_unique=require_unique,
        plugin_directories=iter_plugin_directories(),
        load_manifest_fn=load_manifest_json,
        log=logger,
    )


def backup_file(file_path: Path, action: str, move_file: bool = False) -> Optional[Path]:
    return _plugin_service.backup_file(file_path, action, move_file=move_file)


def remove_tree(path: Path) -> None:
    _plugin_service.remove_tree(path)
