"""验证按需发现和全量加载工具时的顶层声明与执行范围。"""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import List, Optional, Tuple, cast
from unittest.mock import AsyncMock, Mock

import json

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.chat_manager import BotChatSession
from src.config.config import global_config
from src.config.model_configs import ModelInfo
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation, ToolRegistry, ToolSpec
from src.llm_models.model_client.base_client import ResponseRequest
from src.llm_models.model_client.openai_client import _convert_messages
from src.llm_models.model_client.openai_responses_client import _convert_context_items
from src.llm_models.payload_content.context_item import (
    PROVIDER_REPLAY_SCHEMA_VERSION,
    ContextItem,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    FunctionCallOutputItem,
    ProviderReplayFragment,
    ProviderScope,
    build_provider_endpoint_fingerprint,
)
from src.llm_models.payload_content.context_snapshot import deserialize_context_items_snapshot, serialize_context_items_snapshot
from src.llm_models.payload_content.tool_option import ToolCall, normalize_tool_options
from src.maisaka.builtin_tool import subagent
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.builtin_tool.tool_search import get_tool_spec, handle_tool
from src.maisaka.chat_loop_service import MaisakaChatLoopService
from src.maisaka.context.messages import LLMContextMessage, ModelOutputContextMessage, ToolResultMessage
from src.maisaka.focus.group_runtime import FocusGroupRuntime
from src.maisaka.focus.tools import FocusToolRouter
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine, _tool_definition_name
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.tool_discovery import TOOL_LOADED_INSTRUCTION
from src.maisaka.tool_result_condenser import should_condense_tool_result
from src.mcp_module.provider import MCPToolProvider
from src.mcp_module.service import MCPService


def plugin_spec():
    return ToolSpec(name="plugin_query", description="查询插件", provider_name="plugin", provider_type="plugin", parameters_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})


def _tool_context(
    chat: MaisakaHeartFlowChatting, engine: Optional[MaisakaReasoningEngine] = None,
) -> BuiltinToolRuntimeContext:
    return BuiltinToolRuntimeContext(cast(MaisakaReasoningEngine, engine), chat)


def _output_item(item: ContextItem) -> FunctionCallOutputItem:
    if not isinstance(item, FunctionCallOutputItem):
        raise AssertionError(f"期望工具结果，实际是 {type(item).__name__}")
    return item


def _call_item(item: ContextItem) -> FunctionCallItem:
    if not isinstance(item, FunctionCallItem):
        raise AssertionError(f"期望工具调用，实际是 {type(item).__name__}")
    return item


def runtime(spec=None) -> MaisakaHeartFlowChatting:
    chat = object.__new__(MaisakaHeartFlowChatting)
    chat.session_id = "real-session"
    chat.chat_stream = cast(
        BotChatSession, SimpleNamespace(is_group_session=False, group_id="", user_id="owner", platform="internal"),
    )
    chat._chat_history = []
    chat.deferred_tool_specs_by_name = {}
    chat.discovered_tool_names = set()
    chat._current_action_tool_names = set()
    search = get_tool_spec()
    search.metadata.update(builtin_stage="action", visibility="visible")
    definitions = [search, spec or plugin_spec()]
    chat._tool_registry = cast(ToolRegistry, SimpleNamespace(list_tools=AsyncMock(return_value=definitions)))
    chat._chat_loop_service = cast(
        MaisakaChatLoopService, SimpleNamespace(select_llm_context_messages=lambda history, **kwargs: (history, "test")),
    )
    return chat


def mcp_runtime(blocked=None) -> Tuple[MaisakaHeartFlowChatting, List[ToolSpec], AsyncMock]:
    chat = runtime()
    chat.log_prefix = "[test]"
    chat.expand_message_id_aliases = lambda arguments: arguments
    chat._update_stage_status = Mock()
    chat._reset_consecutive_wait_count = Mock()
    tools = [
        ToolSpec(
            name="lookup", title=server, provider_name="mcp", provider_type="mcp",
            parameters_schema={"type": "object", "properties": {"key": {"type": "string"}}},
            metadata={"server_name": server},
        )
        for server in ("Alpha", "Beta")
    ]
    invoke = AsyncMock(return_value=ToolExecutionResult(tool_name="lookup", success=True))
    service = SimpleNamespace(list_tools=AsyncMock(return_value=tools), call_tool_invocation=invoke)
    chat._tool_registry = ToolRegistry(blocked_tools=blocked)
    chat._tool_registry.register_provider(MCPToolProvider(cast(MCPService, service)))
    return chat, tools, invoke


@pytest.mark.asyncio
@pytest.mark.parametrize("load_all", [False, True])
async def test_planner_keeps_mcp_source_until_next_request(monkeypatch, load_all):
    monkeypatch.setattr(global_config.capabilities, "load_all_tools", load_all)
    chat, tools, invoke = mcp_runtime()
    engine = MaisakaReasoningEngine(chat)
    engine._record_tool_execution_effects = AsyncMock()
    engine._append_tool_execution_result = Mock()
    engine._emit_planner_progress = AsyncMock()
    first = CycleRuntimeState()
    await engine._build_action_tool_definitions(first, selected_history=[])
    assert first.planned_tools["lookup"].identity.server_name == "Alpha"
    assert first.planned_tools["mcp_Beta_lookup"].identity.server_name == "Beta"

    tools.pop(0)
    call = ToolCall(call_id="old", func_name="lookup", args={"key": "alpha"})
    _, _, _, results = await engine._handle_tool_calls([call], "", CycleDetail(cycle_id=1), first)
    assert not results[0]["success"] and "来源" in results[0]["error_message"]
    assert results[0]["tool_title"] == "Alpha"
    invoke.assert_not_awaited()

    second = CycleRuntimeState()
    await engine._build_action_tool_definitions(second, selected_history=[])
    call = ToolCall(call_id="new", func_name="lookup", args={"key": "beta"})
    _, _, _, results = await engine._handle_tool_calls([call], "", CycleDetail(cycle_id=2), second)
    assert results[0]["success"]
    invoke.assert_awaited_once()
    assert invoke.await_args is not None
    assert invoke.await_args.args[0].metadata["mcp_server_name"] == "Beta"


@pytest.mark.asyncio
async def test_planner_source_binding_still_checks_current_availability():
    blocked = set()
    chat, tools, invoke = mcp_runtime(lambda _: blocked)
    registry = chat._tool_registry
    context = ToolExecutionContext(planned_tools={spec.name: spec for spec in await registry.list_tools()})
    blocked.add(("mcp", "lookup"))
    result = await registry.invoke(ToolInvocation("lookup"), context)
    assert not result.success and "禁用" in result.error_message
    blocked.clear()
    tools.clear()
    result = await registry.invoke(ToolInvocation("lookup"), context)
    assert not result.success and "未找到" in result.error_message
    tools.append(ToolSpec(name="new_tool", provider_name="mcp", metadata={"server_name": "Beta"}))
    result = await registry.invoke(ToolInvocation("new_tool"), context)
    assert not result.success and "来源" in result.error_message
    invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_focus_rechecks_source_after_schema_validation(monkeypatch):
    chat, tools, invoke = mcp_runtime()
    group = SimpleNamespace(members={chat.session_id: chat}, is_member_valid=lambda _: True, scope_id="scope")
    router = FocusToolRouter(cast(FocusGroupRuntime, group))
    await router.refresh()
    get_spec = chat._tool_registry.get_tool_spec

    async def disconnect_after_lookup(name, context):
        spec = await get_spec(name, context)
        tools.pop(0)
        return spec

    monkeypatch.setattr(chat._tool_registry, "get_tool_spec", disconnect_after_lookup)
    _, result, _, _ = await router.invoke("lookup", {"session_id": chat.session_id}, "call", "")
    assert not result.success and "来源" in result.error_message
    invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_subagent_cannot_grant_or_invoke_replacement_tool(monkeypatch):
    chat, tools, invoke = mcp_runtime()
    engine = MaisakaReasoningEngine(chat)
    ctx = _tool_context(chat, engine)
    specs = await chat._tool_registry.list_tools(engine._build_tool_availability_context())
    context = ToolExecutionContext(planned_tools={spec.name: spec for spec in specs})
    tools.pop(0)
    refused = await subagent.handle_tool(
        ctx, ToolInvocation("subagent", {"task": "query", "tools": ["lookup"]}), context,
    )
    assert not refused.success and "来源" in refused.error_message

    call = ToolCall(call_id="call", func_name="lookup", args={})
    message = ModelOutputContextMessage(FunctionCallItem(
        meta=ContextItemMeta.create(logical_turn_id="turn"),
        tool_call=ContextToolCall(call_id=call.call_id, func_name=call.func_name, args_json=b"{}"),
    ))
    chat.run_sub_agent = AsyncMock(side_effect=[
        SimpleNamespace(content="", tool_calls=[call], raw_messages=[message]),
        SimpleNamespace(content="结束", tool_calls=[]),
    ])
    monitor = AsyncMock()
    monkeypatch.setattr(subagent, "emit_subagent_round", AsyncMock())
    monkeypatch.setattr(subagent, "emit_subagent_tool_result", monitor)
    await subagent._run_sub_agent_rounds(ctx, task_id="sub", task="query", granted_specs=[specs[0]], tool_usage={})
    assert monitor.await_args is not None and not monitor.await_args.kwargs["success"]
    invoke.assert_not_awaited()


def append_search(chat, result):
    call = FunctionCallItem(meta=ContextItemMeta.create(logical_turn_id="turn"), tool_call=ContextToolCall(call_id="search-1", func_name="tool_search", args_json=b'{"query":"plugin_query"}'))
    message = ToolResultMessage(content=result.get_history_content(), timestamp=datetime.now(), tool_call_id="search-1", logical_turn_id="turn", tool_name="tool_search", success=result.success)
    chat._chat_history.extend([ModelOutputContextMessage(call), message])
    return call, message


def test_search_checks_current_blocks_against_cached_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = runtime()
    name = "view_forward_message"
    builtin = ToolSpec(name=name, provider_name="maisaka_builtin")
    other = ToolSpec(name=f"plugin_{name}", provider_name="plugin")
    chat.update_deferred_tool_specs([builtin, other])
    monkeypatch.setattr(
        "src.maisaka.runtime.get_blocked_builtin_tools",
        lambda context: {name} if context.session_id == "real-session" else set(),
    )

    assert chat.search_deferred_tool_specs(name, limit=5) == [other]
    chat.session_id = "another-session"
    assert chat.search_deferred_tool_specs(name, limit=5) == [builtin, other]


@pytest.mark.asyncio
@pytest.mark.parametrize("load_all", [False, True])
async def test_search_keeps_top_level_tools_and_directory_stable_across_rounds(monkeypatch, load_all):
    monkeypatch.setattr(global_config.capabilities, "load_all_tools", load_all)
    chat = runtime()
    engine = MaisakaReasoningEngine(chat)
    engine._turn_passive_replyer = False
    before, directory = await engine._build_action_tool_definitions(CycleRuntimeState())
    assert [_tool_definition_name(tool) for tool in before] == (["tool_search", "plugin_query"] if load_all else ["tool_search"])
    assert ("plugin_query" in directory) is not load_all
    assert chat.is_action_tool_currently_available("plugin_query") is load_all
    result = await handle_tool(_tool_context(chat, engine), ToolInvocation(tool_name="tool_search", arguments={"query": "plugin_query"}))
    append_search(chat, result)
    after, next_directory = await engine._build_action_tool_definitions(CycleRuntimeState())
    assert before == after
    assert directory == next_directory
    assert chat.is_action_tool_currently_available("plugin_query")
    payload = json.loads(result.get_history_content())
    assert payload["status"] == "loaded"
    assert payload["instruction"] == TOOL_LOADED_INSTRUCTION
    assert payload["tools"][0]["parameters"]["required"] == ["query"]
    assert "next_action" not in payload
    # 按需加载时，删除加载历史会清除执行状态；全量加载时工具依然可执行。
    chat._chat_history.clear()
    trimmed, trimmed_directory = await engine._build_action_tool_definitions(CycleRuntimeState())
    assert trimmed == before
    assert trimmed_directory == directory
    assert chat.is_action_tool_currently_available("plugin_query") is load_all


@pytest.mark.asyncio
async def test_search_definition_is_frozen_and_restores_in_both_protocols():
    spec = plugin_spec()
    chat = runtime(spec)
    chat.update_deferred_tool_specs([spec])
    result = await handle_tool(_tool_context(chat), ToolInvocation(tool_name="tool_search", arguments={"query": "plugin_query"}))
    call, message = append_search(chat, result)
    saved = serialize_context_items_snapshot([call, message.to_context_item()])
    schema = spec.parameters_schema
    if schema is None:
        raise AssertionError("插件工具缺少参数 schema")
    schema["properties"]["query"]["type"] = "integer"
    restored = deserialize_context_items_snapshot(saved)
    restored_output = _output_item(restored[-1])
    payload = json.loads(restored_output.output)
    assert payload["tools"][0]["parameters"]["properties"]["query"]["type"] == "string"
    assert payload["status"] == "loaded"
    restored_call = _call_item(restored[0])
    history: List[LLMContextMessage] = [
        ModelOutputContextMessage(restored_call),
        ToolResultMessage(
            content=restored_output.output, timestamp=datetime.now(), tool_call_id="search-1",
            logical_turn_id="turn", tool_name="tool_search",
        ),
    ]
    chat._chat_history = history
    chat.sync_discovered_deferred_tools_with_context(chat._chat_history)
    assert chat.discovered_tool_names == {"plugin_query"}
    request = ResponseRequest(model_info=ModelInfo(name="model", model_type="llm", model_identifier="any-model", api_provider="provider"), context_items=restored, tool_options=normalize_tool_options([get_tool_spec().to_llm_definition()]))
    responses = _convert_context_items(restored, request, "provider", "https://example.test")
    assert responses[-1]["type"] == "function_call_output"
    assert json.loads(responses[-1]["output"]) == payload
    messages = _convert_messages(restored)
    assert messages[-1]["role"] == "tool"
    message_content = messages[-1]["content"]
    if not isinstance(message_content, str):
        raise AssertionError("工具消息内容不是字符串")
    assert json.loads(message_content) == payload


@pytest.mark.asyncio
async def test_empty_search_does_not_claim_tools_are_loaded():
    chat = runtime()
    result = await handle_tool(_tool_context(chat), ToolInvocation(tool_name="tool_search", arguments={"query": "missing"}))
    assert result.success
    payload = json.loads(result.get_history_content())
    assert payload["status"] == "not_found"
    assert payload["tools"] == []
    assert payload["instruction"] != TOOL_LOADED_INSTRUCTION


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"query": ""}, {"query": "plugin_query", "limit": True}, {"query": "plugin_query", "limit": 0}, {"query": "plugin_query", "limit": "5"}])
async def test_invalid_search_arguments_fail_explicitly(arguments):
    result = await handle_tool(_tool_context(runtime()), ToolInvocation(tool_name="tool_search", arguments=arguments))
    assert not result.success
    assert result.error_message


@pytest.mark.asyncio
@pytest.mark.parametrize("load_all", [False, True])
async def test_focus_search_routes_target_and_keeps_definitions_stable(monkeypatch, load_all):
    monkeypatch.setattr(global_config.capabilities, "load_all_tools", load_all)
    spec = plugin_spec()
    chat = runtime(spec)
    chat.expand_message_id_aliases = lambda arguments: arguments
    originals = {tool.name: tool for tool in cast(AsyncMock, chat._tool_registry.list_tools).return_value}
    chat._tool_registry.get_tool_spec = AsyncMock(side_effect=lambda name, context: originals[name])

    async def invoke(call, context):
        if call.tool_name == "tool_search":
            return await handle_tool(_tool_context(chat), call, context)
        return ToolExecutionResult(tool_name=call.tool_name, success=True, content="done")

    chat._tool_registry.invoke = AsyncMock(side_effect=invoke)
    group = SimpleNamespace(members={chat.session_id: chat}, is_member_valid=lambda member: member is chat, scope_id="scope")
    router = FocusToolRouter(cast(FocusGroupRuntime, group))
    await router.refresh()
    before = deepcopy(router.definitions())
    assert [_tool_definition_name(tool) for tool in before] == (["tool_search", "plugin_query"] if load_all else ["tool_search"])
    notice = router.deferred_notice()
    assert ("plugin_query" in notice) is not load_all
    if load_all:
        discovered = before[1]
        assert isinstance(discovered, dict)
        assert discovered["parameters_schema"]["properties"]["session_id"]["enum"] == [chat.session_id]
    _, result, _, _ = await router.invoke("tool_search", {"query": "plugin_query", "session_id": chat.session_id}, "search", "")
    schema = json.loads(result.get_history_content())["tools"][0]["parameters"]
    assert schema["properties"]["session_id"]["enum"] == [chat.session_id]
    await router.refresh()
    assert router.definitions() == before
    assert router.deferred_notice() == notice
    invocation, executed, target, _ = await router.invoke("plugin_query", {"query": "games", "session_id": chat.session_id}, "call", "")
    assert executed.success and target is chat
    assert invocation.arguments == {"query": "games"}
    assert chat._tool_registry.invoke.call_args.args[0].arguments == {"query": "games"}
    count = chat._tool_registry.invoke.await_count
    _, rejected, _, _ = await router.invoke("plugin_query", {"query": "games", "session_id": "other-session"}, "bad", "")
    assert not rejected.success
    assert chat._tool_registry.invoke.await_count == count


def test_search_results_are_never_condensed():
    assert not should_condense_tool_result("tool_search", "x" * 100_000, success=True)


@pytest.mark.asyncio
async def test_tool_search_inject_top_level_includes_discovered_tools_in_definitions(monkeypatch):
    monkeypatch.setattr(global_config.capabilities, "load_all_tools", False)
    monkeypatch.setattr(global_config.capabilities, "tool_search_inject_top_level", True)
    chat = runtime()
    engine = MaisakaReasoningEngine(chat)
    engine._turn_passive_replyer = False
    before, _ = await engine._build_action_tool_definitions(CycleRuntimeState())
    assert "plugin_query" not in [_tool_definition_name(tool) for tool in before]

    result = await handle_tool(
        _tool_context(chat, engine),
        ToolInvocation(tool_name="tool_search", arguments={"query": "plugin_query"}),
    )
    payload = json.loads(result.get_history_content())
    assert payload["instruction"] == "已将工具定义加入下一轮可用工具列表，请直接发起调用。"
    assert "无需等待顶层" not in payload["instruction"]
    append_search(chat, result)
    after, _ = await engine._build_action_tool_definitions(CycleRuntimeState())
    assert "plugin_query" in [_tool_definition_name(tool) for tool in after]

    monkeypatch.setattr(global_config.capabilities, "tool_search_inject_top_level", False)
    hidden, _ = await engine._build_action_tool_definitions(CycleRuntimeState())
    assert "plugin_query" not in [_tool_definition_name(tool) for tool in hidden]


@pytest.mark.asyncio
async def test_focus_tool_router_injects_discovered_tools_when_enabled(monkeypatch):
    monkeypatch.setattr(global_config.capabilities, "load_all_tools", False)
    monkeypatch.setattr(global_config.capabilities, "tool_search_inject_top_level", True)
    spec = plugin_spec()
    chat = runtime(spec)
    chat.expand_message_id_aliases = lambda arguments: arguments
    originals = {tool.name: tool for tool in cast(AsyncMock, chat._tool_registry.list_tools).return_value}
    chat._tool_registry.get_tool_spec = AsyncMock(side_effect=lambda name, context: originals[name])

    async def invoke(call, context):
        if call.tool_name == "tool_search":
            return await handle_tool(_tool_context(chat), call, context)
        return ToolExecutionResult(tool_name=call.tool_name, success=True, content="done")

    chat._tool_registry.invoke = AsyncMock(side_effect=invoke)
    group = SimpleNamespace(members={chat.session_id: chat}, is_member_valid=lambda member: member is chat, scope_id="scope")
    router = FocusToolRouter(cast(FocusGroupRuntime, group))
    await router.refresh()
    assert "plugin_query" not in [_tool_definition_name(tool) for tool in router.definitions()]
    _, result, _, _ = await router.invoke(
        "tool_search", {"query": "plugin_query", "session_id": chat.session_id}, "search", "",
    )
    assert result.success
    assert "plugin_query" in [_tool_definition_name(tool) for tool in router.definitions()]
    monkeypatch.setattr(global_config.capabilities, "tool_search_inject_top_level", False)
    assert "plugin_query" not in [_tool_definition_name(tool) for tool in router.definitions()]


def test_old_native_search_history_is_only_replayed_as_plain_function():
    call = FunctionCallItem(meta=ContextItemMeta.create(logical_turn_id="turn"), tool_call=ContextToolCall(call_id="old-search", func_name="tool_search", args_json=b'{"query":"plugin_query"}'))
    scope = ProviderScope(schema_version=PROVIDER_REPLAY_SCHEMA_VERSION, client_type="openai_responses", provider_name="provider", endpoint_fingerprint=build_provider_endpoint_fingerprint("openai_responses", "https://example.test"), model_identifier="model")
    call = replace(call, replay=ProviderReplayFragment.from_payload(scope, {"type": "tool_search_call", "call_id": "old-search", "execution": "client", "arguments": {"query": "plugin_query"}}))
    request = ResponseRequest(model_info=ModelInfo(name="model", model_type="llm", model_identifier="model", api_provider="provider"), context_items=[call])
    wire = _convert_context_items([call], request, "provider", "https://example.test")
    assert wire == [{"type": "function_call", "call_id": "old-search", "name": "tool_search", "arguments": '{"query":"plugin_query"}'}]
