"""无需导入插件代码即可读取宿主保留的启用开关。"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

import tomllib

from src.common.logger import get_logger
from src.common.paths import resolve_plugin_config_path

logger = get_logger("plugin_runtime.plugin_enabled")

_FALSY_ENABLED_VALUES = frozenset({"0", "false", "no", "off", "disabled", "f", "n"})
_TRUTHY_ENABLED_VALUES = frozenset({"1", "true", "yes", "on", "enabled", "t", "y"})


def parse_plugin_enabled(value: Any, *, strict: bool = False) -> bool:
    """统一解析插件配置中的 ``plugin.enabled`` 开关值。

    Args:
        value: ``plugin.enabled`` 原始配置值。
        strict: 为 ``True`` 时对非法类型或未知字符串抛出 ``ValueError``，否则按启用处理。

    Returns:
        bool: 解析后的启用状态。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value in (0, 1):
            return bool(value)
    elif isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _FALSY_ENABLED_VALUES:
            return False
        if normalized in _TRUTHY_ENABLED_VALUES:
            return True
    if strict:
        raise ValueError(f"无效的 plugin.enabled 布尔值: {value!r}")
    return True


def is_plugin_config_enabled(config_data: Optional[Mapping[str, Any]]) -> bool:
    """根据已解析的配置字典判断插件是否处于启用状态。"""
    if not isinstance(config_data, Mapping):
        return True
    plugin_section = config_data.get("plugin")
    if not isinstance(plugin_section, Mapping) or "enabled" not in plugin_section:
        return True
    return parse_plugin_enabled(plugin_section["enabled"])


def is_plugin_disabled(plugin_dir: Path) -> bool:
    """只跳过明确禁用的插件；配置错误交由 Runner 原有配置管理流程报告。"""
    config_path = resolve_plugin_config_path(plugin_dir)
    try:
        with config_path.open("rb") as config_file:
            config = tomllib.load(config_file)
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        logger.error(f"读取插件配置失败 {config_path}: {exc}")
        return False

    section = config.get("plugin")
    if not isinstance(section, dict) or "enabled" not in section:
        return False
    try:
        return not parse_plugin_enabled(section["enabled"], strict=True)
    except ValueError as exc:
        logger.error(f"插件配置 plugin.enabled 无效 {config_path}: {exc}")
        return False
