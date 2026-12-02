"""插件配置能力的插件名解析回归测试。"""

from typing import Any, Dict, List, Optional

import pytest

from src.plugin_runtime.capabilities.core import RuntimeCoreCapabilityMixin
from src.plugin_runtime.component_query import component_query_service

PLUGIN_CONFIGS: Dict[str, Dict[str, Any]] = {
    "demo.plugin": {"section": {"value": 1}},
    "other.plugin": {"section": {"value": 2}},
}


@pytest.fixture
def requested_names(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """固定插件配置并记录能力层查询的插件名。"""
    names: List[str] = []

    def _fake_get_plugin_config(plugin_name: str) -> Optional[dict]:
        names.append(plugin_name)
        return PLUGIN_CONFIGS.get(plugin_name)

    monkeypatch.setattr(component_query_service, "get_plugin_config", _fake_get_plugin_config)
    return names


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{}, {"plugin_name": None}])
async def test_get_plugin_defaults_to_caller(args: Dict[str, Any], requested_names: List[str]) -> None:
    """SDK 的 get_plugin() 不传插件名时会带上 plugin_name=None，应读取调用方插件的配置。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_config_get_plugin("demo.plugin", "config.get_plugin", args)

    assert result == {"success": True, "value": PLUGIN_CONFIGS["demo.plugin"]}
    assert requested_names == ["demo.plugin"]


@pytest.mark.asyncio
async def test_get_plugin_reads_named_plugin(requested_names: List[str]) -> None:
    """显式传入插件名时读取指定插件的配置。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_config_get_plugin(
        "demo.plugin", "config.get_plugin", {"plugin_name": "other.plugin", "key": "section.value"}
    )

    assert result == {"success": True, "value": 2}
    assert requested_names == ["other.plugin"]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{}, {"plugin_name": None}])
async def test_get_all_defaults_to_caller(args: Dict[str, Any], requested_names: List[str]) -> None:
    """config.get_all 未指定插件名时同样读取调用方插件的配置。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_config_get_all("demo.plugin", "config.get_all", args)

    assert result == {"success": True, "value": PLUGIN_CONFIGS["demo.plugin"]}
    assert requested_names == ["demo.plugin"]
