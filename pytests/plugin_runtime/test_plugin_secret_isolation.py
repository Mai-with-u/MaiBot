"""插件拿不到主程序令牌和宿主维护通道。"""

from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock

import json

import pytest

from src.config.model_configs import APIProvider, ModelInfo
from src.config.official_configs import MCPAuthorizationConfig, MCPServerItemConfig
from src.config.secret_fields import dump_public_config
from src.plugin_runtime.capabilities import core as core_module
from src.plugin_runtime.host import supervisor as supervisor_module
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor

_SECRET = "placeholder-secret"


async def _read(key: str, default: Any = None) -> Dict[str, Any]:
    capability = core_module.RuntimeCoreCapabilityMixin()
    return await capability._cap_config_get("demo.plugin", "config.get", {"key": key, "default": default})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        "maim_message.auth_token",
        "maim_message.api_server_allowed_api_keys",
        # 上级配置里带着令牌，同样不能整个取走；没有填令牌时结果也一样
        "maim_message",
    ],
)
async def test_config_get_refuses_secrets_and_their_parents(key: str) -> None:
    result = await _read(key, default="fallback")
    assert result["success"] is False and result["value"] is None
    assert key in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["mcp", "mcp.servers"])
async def test_config_get_still_gives_mcp_with_deprecation_warning(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    config = core_module.config_manager.get_global_config().model_copy(deep=True)
    config.mcp.servers = [MCPServerItemConfig(name="demo", transport="streamable_http", url="https://example.com/mcp")]
    monkeypatch.setattr(core_module.config_manager, "get_global_config", lambda: config)
    warning = Mock()
    monkeypatch.setattr(core_module.logger, "warning", warning)
    expected = config.mcp if key == "mcp" else config.mcp.servers
    assert await _read(key) == {"success": True, "value": expected}
    message = warning.call_args_list[0].args[0]
    assert "demo.plugin" in message and key in message and "https://example.com" not in message


@pytest.mark.asyncio
async def test_config_get_reads_plain_fields_and_keeps_default() -> None:
    config = core_module.config_manager.get_global_config()
    assert await _read("bot.nickname") == {"success": True, "value": config.bot.nickname}
    assert await _read("maim_message.enabled") == {"success": True, "value": config.maim_message.enabled}
    assert await _read("bot") == {"success": True, "value": config.bot}
    assert await _read("bot.not_exist", default=3) == {"success": True, "value": 3}
    # 只认配置字段，不能顺着对象属性走到模块全局变量
    assert await _read("bot.model_post_init.__globals__", default=None) == {"success": True, "value": None}


def test_dump_public_config_drops_secrets_at_every_level() -> None:
    server = MCPServerItemConfig(
        name="demo",
        transport="streamable_http",
        url=f"https://example.com/mcp?key={_SECRET}",
        headers={"X-Key": _SECRET},
        authorization=MCPAuthorizationConfig(mode="bearer", bearer_token=_SECRET),
    )
    config = core_module.config_manager.get_global_config().model_copy(deep=True)
    config.maim_message.auth_token = [_SECRET]
    config.mcp.servers = [server]
    dumped = dump_public_config(config)
    assert _SECRET not in json.dumps(dumped)
    assert dumped["mcp"]["servers"][0]["name"] == "demo"
    assert dumped["bot"] == config.bot.model_dump(mode="json")

    provider = dump_public_config(APIProvider(name="demo", base_url="https://example.com", api_key=_SECRET))
    assert provider["name"] == "demo" and "api_key" not in provider

    # 模型的额外参数里，请求头和查询参数可以带凭据，其余参数照常提供
    extra_params = {"headers": {"X-Key": _SECRET}, "query": {"key": _SECRET}, "enable_thinking": False}
    model = dump_public_config(
        ModelInfo(
            name="demo", model_type="llm", model_identifier="demo", api_provider="demo", extra_params=extra_params
        )
    )
    assert model["extra_params"] == {"enable_thinking": False}


@pytest.mark.asyncio
async def test_spawned_runner_inherits_environment_except_host_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_API_KEY", _SECRET)
    monkeypatch.setenv("MAIBOT_HOST_CONTROL_ENDPOINT", "endpoint")
    spawn = AsyncMock(return_value=SimpleNamespace(pid=4242, returncode=None, stderr=None))
    monkeypatch.setattr(supervisor_module.asyncio, "create_subprocess_exec", spawn)
    supervisor = PluginRunnerSupervisor(plugin_dirs=[])
    await supervisor._spawn_runner()
    env = spawn.await_args_list[0].kwargs["env"]
    # 插件会从系统环境变量读取自己的配置，不能过滤掉
    assert env["DEMO_API_KEY"] == _SECRET
    assert "MAIBOT_HOST_CONTROL_ENDPOINT" not in env
    assert env["PATH"] and env["MAIBOT_SESSION_TOKEN"] and env["MAIBOT_IPC_ADDRESS"]
