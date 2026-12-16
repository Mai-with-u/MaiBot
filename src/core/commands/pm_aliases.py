"""读取和保存 /pm 的实例级快捷别名。"""

from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Tuple

import os
import shlex
import tomllib
import tomlkit

from src.common.paths import get_instance_root
from src.common.utils.toml_utils import save_toml_with_format

PM_COMMAND_ID = "core.pm"
PM_PATTERN = r"^/pm(?:\s+.+)?\s*$"
_ALIAS_LOCK = Lock()
_AliasCacheEntry = Tuple[Path, Tuple[int, int] | None, Dict[str, str], Tuple[Tuple[str, str], ...]]
_ALIAS_CACHE: _AliasCacheEntry | None = None


def _config_path() -> Path:
    return get_instance_root() / "config" / "commands" / "pm.toml"


def _read_readonly_config(path: Path) -> Tuple[Dict[str, Any], Tuple[int, int] | None]:
    """使用标准库 tomllib 只读加载别名配置并记录同次打开的文件签名。"""
    try:
        with path.open("rb") as config_file:
            stat_result = os.fstat(config_file.fileno())
            return tomllib.load(config_file), (stat_result.st_mtime_ns, stat_result.st_size)
    except FileNotFoundError:
        return {}, None


def _read_editable_config(path: Path) -> Dict[str, Any]:
    """使用 tomlkit 加载可编辑配置以保留注释与格式。"""
    try:
        with path.open("r", encoding="utf-8") as config_file:
            return tomlkit.load(config_file)
    except FileNotFoundError:
        return {}


def split_command(raw_command: str) -> List[str]:
    try:
        return shlex.split(raw_command)
    except ValueError:
        return raw_command.split()


def command_startswith_alias(command: str, alias: str) -> bool:
    if not command.startswith(alias):
        return False
    return len(command) == len(alias) or command[len(alias)].isspace()


def is_pm_command(command: str) -> bool:
    return command_startswith_alias(command, "/pm")


def normalize_alias_target(raw_target: str) -> str:
    return " ".join(split_command(raw_target.strip()))


def validate_alias_shortcut(alias: str, target: str) -> str:
    if not alias:
        return "别名不能为空"
    if not alias.startswith("/"):
        return "别名必须以 / 开头"
    if any(char.isspace() for char in alias):
        return "别名不能包含空格"
    if alias == "/pm":
        return "不能把 /pm 本身设置为别名"
    if not target:
        return "目标命令不能为空"
    if not is_pm_command(target):
        return "目标命令必须以 /pm 开头"
    return ""


def build_alias_mapping_from_config(config: Dict[str, Any]) -> Dict[str, str]:
    aliases_config = config.get("aliases") if isinstance(config, dict) else None
    if not isinstance(aliases_config, dict):
        return {}

    mapping: Dict[str, str] = {}
    prefixes = aliases_config.get("management_prefixes", [])
    if isinstance(prefixes, list):
        for alias in prefixes:
            normalized_alias = str(alias).strip()
            if normalized_alias:
                mapping[normalized_alias] = "/pm"

    shortcuts = aliases_config.get("shortcuts", {})
    if isinstance(shortcuts, dict):
        for alias, target in shortcuts.items():
            normalized_alias = str(alias).strip()
            normalized_target = normalize_alias_target(str(target))
            if normalized_alias and is_pm_command(normalized_target):
                mapping[normalized_alias] = normalized_target

    return mapping


def _build_aliases_state(config: Dict[str, Any]) -> Tuple[Dict[str, str], Tuple[Tuple[str, str], ...]]:
    """补全默认管理前缀并生成按长度降序预排序的别名映射。"""
    if isinstance(config, dict):
        aliases_section = config.get("aliases")
        if aliases_section is None:
            config = {**config, "aliases": {"management_prefixes": ["/插件管理"]}}
        elif isinstance(aliases_section, dict) and "management_prefixes" not in aliases_section:
            config = {
                **config,
                "aliases": {**aliases_section, "management_prefixes": ["/插件管理"]},
            }
    mapping = build_alias_mapping_from_config(config)
    ordered = tuple(sorted(mapping.items(), key=lambda item: len(item[0]), reverse=True))
    return mapping, ordered


def _get_cached_aliases() -> Tuple[Dict[str, str], Tuple[Tuple[str, str], ...]]:
    """按 `(path, st_mtime_ns, st_size)` 缓存只读别名映射，避免热路径重复读盘与解析。"""
    global _ALIAS_CACHE
    path = _config_path()
    try:
        stat_result = path.stat()
        signature: Tuple[int, int] | None = (stat_result.st_mtime_ns, stat_result.st_size)
    except FileNotFoundError:
        signature = None

    with _ALIAS_LOCK:
        if _ALIAS_CACHE is not None and _ALIAS_CACHE[0] == path and _ALIAS_CACHE[1] == signature:
            return _ALIAS_CACHE[2], _ALIAS_CACHE[3]
        config, actual_signature = _read_readonly_config(path)
        mapping, ordered = _build_aliases_state(config)
        _ALIAS_CACHE = (path, actual_signature, mapping, ordered)
        return mapping, ordered


def load_aliases() -> Dict[str, str]:
    mapping, _ = _get_cached_aliases()
    return dict(mapping)


def resolve_alias(raw_command: str) -> str:
    normalized_command = raw_command.strip()
    if not normalized_command or is_pm_command(normalized_command):
        return normalized_command

    _, ordered_aliases = _get_cached_aliases()
    for alias, target in ordered_aliases:
        if not command_startswith_alias(normalized_command, alias):
            continue
        suffix = normalized_command[len(alias) :].strip()
        return f"{target} {suffix}".strip()
    return normalized_command


def update_shortcut(alias: str, target: str | None) -> bool:
    global _ALIAS_CACHE
    with _ALIAS_LOCK:
        path = _config_path()
        config = _read_editable_config(path)
        shortcuts = config.setdefault("aliases", {}).setdefault("shortcuts", {})
        if target is None:
            if alias not in shortcuts:
                return False
            del shortcuts[alias]
        else:
            shortcuts[alias] = target
        path.parent.mkdir(parents=True, exist_ok=True)
        save_toml_with_format(config, str(path))
        _ALIAS_CACHE = None
        return True
