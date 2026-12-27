"""插件拿不到主程序令牌，也不继承无关环境变量。"""

from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock

import json

import pytest

from src.config.model_configs import APIProvider
from src.config.official_configs import MCPAuthorizationConfig, MCPServerItemConfig
from src.config.secret_fields import dump_public_config
from src.plugin_runtime.capabilities import core as core_module
from src.plugin_runtime.host import supervisor as supervisor_module
from src.plugin_runtime.host.runner_environment import ENV_RUNNER_EXTRA_ENV, select_runner_environment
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
        "mcp",
        "mcp.servers",
    ],
)
async def test_config_get_refuses_secrets_and_their_parents(key: str) -> None:
    result = await _read(key, default="fallback")
    assert result["success"] is False and result["value"] is None
    assert key in result["error"]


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


def test_select_runner_environment_only_passes_known_names() -> None:
    environ = {
        "PATH": "/bin",
        "https_proxy": "http://127.0.0.1:1",
        "MAIBOT_LOCALE": "zh-CN",
        "MAIBOT_HOST_CONTROL_ENDPOINT": "endpoint",
        "DEMO_API_KEY": _SECRET,
        "OTHER_TOKEN": _SECRET,
        ENV_RUNNER_EXTRA_ENV: "DEMO_API_KEY, ",
    }
    inherited, withheld = select_runner_environment(environ)
    assert set(inherited) == {"PATH", "https_proxy", "MAIBOT_LOCALE", "DEMO_API_KEY", ENV_RUNNER_EXTRA_ENV}
    assert withheld == ["MAIBOT_HOST_CONTROL_ENDPOINT", "OTHER_TOKEN"]


@pytest.mark.asyncio
async def test_spawned_runner_does_not_inherit_unrelated_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTHER_TOKEN", _SECRET)
    spawn = AsyncMock(return_value=SimpleNamespace(pid=4242, returncode=None, stderr=None))
    monkeypatch.setattr(supervisor_module.asyncio, "create_subprocess_exec", spawn)
    supervisor = PluginRunnerSupervisor(plugin_dirs=[])
    await supervisor._spawn_runner()
    env = spawn.await_args_list[0].kwargs["env"]
    assert "OTHER_TOKEN" not in env
    # Runner 启动必需的变量照常注入
    assert env["PATH"] and env["MAIBOT_SESSION_TOKEN"] and env["MAIBOT_IPC_ADDRESS"]
