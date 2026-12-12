from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.chat.message_receive.chat_manager import chat_manager
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolInvocation,
    ToolRegistry,
    ToolSpec,
)
from src.maisaka.builtin_tool import get_blocked_builtin_tools
from src.maisaka.builtin_tool.provider import MaisakaBuiltinToolProvider
from src.plugin_runtime import integration
from src.plugin_runtime.capabilities.registry import register_capability_impls
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
from src.plugin_runtime.protocol.envelope import Envelope, MessageType


CAPABILITY = "tool.manage_builtin_blocks"


class OtherToolProvider:
    provider_name = "other"
    provider_type = "plugin"

    def __init__(self) -> None:
        self.invoke = AsyncMock(return_value=ToolExecutionResult(tool_name="wait", success=True))

    async def list_tools(self, context=None):
        return [ToolSpec(name="wait", provider_name=self.provider_name, provider_type=self.provider_type)]

    async def close(self) -> None:
        pass


def request(owner: str, **payload) -> Envelope:
    return Envelope(request_id=1, message_type=MessageType.REQUEST, plugin_id=owner, payload=payload)


@pytest.fixture
def supervisor(monkeypatch):
    supervisor = PluginRunnerSupervisor(plugin_dirs=[])
    supervisor._running = True
    monkeypatch.setattr(supervisor, "_runner_process", SimpleNamespace(returncode=None))
    monkeypatch.setattr(supervisor._rpc_server, "_connection", SimpleNamespace(is_closed=False))
    manager = integration.PluginRuntimeManager()
    manager._third_party_supervisor = supervisor
    monkeypatch.setattr(integration, "_manager", manager)
    register_capability_impls(manager, supervisor)
    return supervisor


async def change_rule(supervisor: PluginRunnerSupervisor, plugin_id: str, **args) -> Envelope:
    return await supervisor.capability_service.handle_capability_request(
        request(plugin_id, capability=CAPABILITY, args=args)
    )


@pytest.mark.asyncio
async def test_tool_block_rules_scope_ownership_and_stable_routes(supervisor, monkeypatch):
    for owner in ("first", "second"):
        response = await supervisor._handle_register_plugin(
            request(owner, plugin_id=owner, capabilities_required=[CAPABILITY])
        )
        assert response.error is None

    def resolve_session(session_id: str):
        return SimpleNamespace(session_id=session_id) if session_id == "chat-b" else None

    monkeypatch.setattr(chat_manager, "get_existing_session_by_session_id", resolve_session)
    native = AsyncMock(return_value=ToolExecutionResult(tool_name="wait", success=True))
    other = OtherToolProvider()
    registry = ToolRegistry(
        blocked_tools=lambda context: {("maisaka_builtin", name) for name in get_blocked_builtin_tools(context)}
    )
    registry.register_provider(MaisakaBuiltinToolProvider({"wait": native}))
    registry.register_provider(other)

    qq_group = ToolAvailabilityContext(session_id="chat-a", platform="qq", is_group_chat=True)
    tg_group = ToolAvailabilityContext(session_id="chat-c", platform="telegram", is_group_chat=True)
    qq_private = ToolAvailabilityContext(session_id="chat-b", platform="qq", is_group_chat=False)
    new_qq_private = ToolAvailabilityContext(session_id="chat-d", platform="qq", is_group_chat=False)
    execution = ToolExecutionContext(session_id="chat-a", platform="qq", is_group_chat=True)
    invocation = ToolInvocation(tool_name="wait")
    assert await registry.has_tool("wait", qq_group)
    alias = next(spec.name for spec in await registry.list_tools(qq_group) if spec.provider_name == "other")

    rule = {"action": "set", "rule_id": "mute-wait", "tool_names": ["wait"]}
    denied = await change_rule(supervisor, "unprivileged", **rule, scope={"chat_type": "group"})
    assert denied.error is not None
    assert denied.error["code"] == "E_CAPABILITY_DENIED"
    assert (await change_rule(supervisor, "first", **rule, scope={"platform": "QQ", "chat_type": "group"})).error is None
    assert (await change_rule(supervisor, "second", **rule, scope={"session_id": "chat-b"})).error is None
    assert await registry.has_tool("wait", qq_group)
    await supervisor._handle_runner_ready(request("", loaded_plugins=["first", "second"]))

    assert not await registry.has_tool("wait", qq_group)
    assert not await registry.has_tool("wait", qq_private)
    assert await registry.has_tool("wait", tg_group)
    assert await registry.get_blocked_tool_names(qq_group) == {"wait"}
    assert await registry.has_tool(alias, qq_group)
    assert "禁用" in (await registry.invoke(invocation, execution)).error_message
    native.assert_not_awaited()
    other.invoke.assert_not_awaited()
    assert (await registry.invoke(ToolInvocation(tool_name=alias), execution)).success

    for invalid in ({}, {"session_id": "missing"}, {"chat_type": "unexpected"}):
        reply = await change_rule(supervisor, "first", **rule, scope=invalid)
        assert reply.error is not None
        assert reply.error["code"] == "E_BAD_PAYLOAD"
    assert not await registry.has_tool("wait", qq_group)

    assert (await change_rule(supervisor, "first", **rule, scope={"chat_type": "group"})).error is None
    assert not await registry.has_tool("wait", tg_group)
    assert await registry.has_tool("wait", new_qq_private)
    assert (await change_rule(supervisor, "first", **rule, scope={"platform": "qq"})).error is None
    assert not await registry.has_tool("wait", new_qq_private)
    assert await registry.has_tool("wait", tg_group)
    assert (await change_rule(supervisor, "first", **rule, scope={"chat_type": "private"})).error is None
    assert await registry.has_tool("wait", qq_group)
    assert (await change_rule(supervisor, "first", action="remove", rule_id="mute-wait")).error is None
    assert not await registry.has_tool("wait", qq_private)
    await supervisor._handle_unregister_plugin(request("second", plugin_id="second"))
    assert await registry.has_tool("wait", qq_private)
    assert await registry.has_tool(alias, qq_group)

    assert (await change_rule(supervisor, "first", **rule, scope="global")).error is None
    assert not await registry.has_tool("wait", tg_group)
    supervisor._handle_usage_connection_lost()
    await supervisor._handle_runner_ready(request("", loaded_plugins=["first"]))
    assert await registry.has_tool("wait", tg_group)
