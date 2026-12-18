"""验证 Anthropic thinking 前缀一致性校验与 RespNotOkException 上游错误诊断详情。"""

from copy import deepcopy
from typing import Any, AsyncIterator, List

import json
import pytest

from src.config.model_configs import APIProvider, ModelInfo, TaskConfig
from src.llm_models.exceptions import RespNotOkException
from src.llm_models.model_client.anthropic_client import AnthropicClient, _build_payload, _parse_response
from src.llm_models.model_client.base_client import RequestTraceContext, ResponseRequest
from src.llm_models.payload_content.context_item import (
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    FunctionCallOutputItem,
    ProviderReplayFragment,
    ProviderScope,
    ReasoningItem,
    ReasoningRepresentation,
    RoleType,
    build_provider_endpoint_fingerprint,
)
from src.llm_models.payload_content.tool_option import ToolOption
from src.llm_models.request_snapshot import record_failed_generation_attempt
from src.llm_models.utils_model import LLMOrchestrator


def _make_scope_and_request_basics() -> tuple[APIProvider, ModelInfo, ProviderScope, List[ToolOption]]:
    provider = APIProvider(
        name="anthropic-test",
        client_type="anthropic",
        base_url="https://api.anthropic.com/v1",
        api_key="sk-ant-secret",
    )
    model = ModelInfo(
        name="claude-haiku-5-5-planner",
        model_identifier="claude-haiku-5-5",
        api_provider=provider.name,
        model_type="llm",
    )
    scope = ProviderScope(
        schema_version=1,
        client_type="anthropic",
        provider_name=provider.name,
        endpoint_fingerprint=build_provider_endpoint_fingerprint("anthropic", provider.base_url),
        model_identifier=model.model_identifier,
    )
    tools = [
        ToolOption(
            name="reply",
            description="发送回复",
            parameters_schema_override={"type": "object", "properties": {"text": {"type": "string"}}},
        )
    ]
    return provider, model, scope, tools


def _user_text(text: str, *, logical_turn_id: str = "turn-1") -> ContextItem:
    return (
        ContextItemBuilder()
        .set_role(RoleType.User)
        .set_meta(ContextItemMeta.create(logical_turn_id=logical_turn_id))
        .add_text_content(text)
        .build()
    )


def _system_text(text: str) -> ContextItem:
    return ContextItemBuilder().set_role(RoleType.System).add_text_content(text).build()


def _parse_anthropic_turn(
    request: ResponseRequest,
    scope: ProviderScope,
    payload: dict[str, Any],
    content_blocks: List[dict[str, Any]],
) -> List[Any]:
    raw_response = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "stop_reason": "tool_use" if any(b.get("type") == "tool_use" for b in content_blocks) else "end_turn",
        "usage": {"input_tokens": 100, "output_tokens": 30},
        "content": content_blocks,
    }
    api_response, _usage = _parse_response(raw_response, request, scope, request_payload=payload)
    return list(api_response.output_items)


def test_anthropic_thinking_replays_when_prefix_is_append_only() -> None:
    _provider, model, scope, tools = _make_scope_and_request_basics()
    turn1_items: List[ContextItem] = [
        _system_text("你是麦麦"),
        _user_text("第一句消息"),
    ]
    turn1_request = ResponseRequest(
        model_info=model,
        context_items=turn1_items,
        tool_options=tools,
        logical_turn_id="turn-1",
    )
    payload1 = _build_payload(turn1_request, scope)
    payload1_before_parse = deepcopy(payload1)

    outputs = _parse_anthropic_turn(
        turn1_request,
        scope,
        payload1,
        [
            {"type": "thinking", "thinking": "先分析第一句", "signature": "sig-1"},
            {"type": "redacted_thinking", "data": "enc-2"},
            {"type": "tool_use", "id": "call-1", "name": "reply", "input": {"text": "你好"}},
        ],
    )
    # _parse_response 不得原地修改调用方的 request_payload
    assert payload1 == payload1_before_parse
    assert isinstance(outputs[0], ReasoningItem)
    assert isinstance(outputs[1], ReasoningItem)
    assert outputs[0].replay is not None and outputs[0].replay.prefix_sha256 is not None
    assert outputs[1].replay is not None and outputs[1].replay.prefix_sha256 is not None
    assert outputs[0].replay.prefix_sha256 != outputs[1].replay.prefix_sha256

    turn2_items: List[ContextItem] = [
        *turn1_items,
        *outputs,
        FunctionCallOutputItem(
            meta=ContextItemMeta.create(logical_turn_id="turn-1"),
            call_id="call-1",
            output="已发送",
            tool_name="reply",
        ),
        _user_text("第二句消息", logical_turn_id="turn-2"),
    ]
    turn2_request = ResponseRequest(
        model_info=model,
        context_items=turn2_items,
        tool_options=tools,
        logical_turn_id="turn-2",
    )
    payload2 = _build_payload(turn2_request, scope)

    assistant_blocks = payload2["messages"][1]["content"]
    assert [block["type"] for block in assistant_blocks] == ["thinking", "redacted_thinking", "tool_use"]
    assert assistant_blocks[0]["signature"] == "sig-1"
    assert assistant_blocks[1]["data"] == "enc-2"


def test_anthropic_drops_stale_thinking_when_ephemeral_planner_tail_prompt_changes() -> None:
    """复现 #2661：上一轮末尾的临时提示在下一轮被移除后，不应回传失效的 thinking block。"""
    _provider, model, scope, tools = _make_scope_and_request_basics()
    history_base: List[ContextItem] = [
        _system_text("你是麦麦"),
        _user_text("群友：你好呀"),
    ]
    turn1_items: List[ContextItem] = [
        *history_base,
        _user_text("时间：2026-12-18 00:44:20"),
        _user_text("请分析后决定下一步：..."),
    ]
    turn1_request = ResponseRequest(
        model_info=model,
        context_items=turn1_items,
        tool_options=tools,
        logical_turn_id="turn-1",
    )
    payload1 = _build_payload(turn1_request, scope)
    outputs = _parse_anthropic_turn(
        turn1_request,
        scope,
        payload1,
        [
            {"type": "thinking", "thinking": "这一轮先回复一下", "signature": "sig-ephemeral"},
            {"type": "tool_use", "id": "call-1", "name": "reply", "input": {"text": "你好呀"}},
        ],
    )

    # 第 2 轮把当轮临时提示去掉，上一轮 reasoning + tool_use 直接接在真实历史后面
    turn2_items: List[ContextItem] = [
        *history_base,
        *outputs,
        FunctionCallOutputItem(
            meta=ContextItemMeta.create(logical_turn_id="turn-1"),
            call_id="call-1",
            output="已发送",
            tool_name="reply",
        ),
        _user_text("群友：再聊一句", logical_turn_id="turn-2"),
        _user_text("时间：2026-12-18 00:44:26", logical_turn_id="turn-2"),
        _user_text("请分析后决定下一步：...", logical_turn_id="turn-2"),
    ]
    turn2_request = ResponseRequest(
        model_info=model,
        context_items=turn2_items,
        tool_options=tools,
        logical_turn_id="turn-2",
    )
    payload2 = _build_payload(turn2_request, scope)

    assert payload2["messages"][1]["role"] == "assistant"
    assert [block["type"] for block in payload2["messages"][1]["content"]] == ["tool_use"]


@pytest.mark.parametrize("mutation_kind", ["system", "tools", "history_text"])
def test_anthropic_drops_stale_thinking_when_prefix_mutates(mutation_kind: str) -> None:
    _provider, model, scope, tools = _make_scope_and_request_basics()
    system_item = _system_text("你是麦麦")
    user_item = _user_text("原始消息")
    turn1_request = ResponseRequest(
        model_info=model,
        context_items=[system_item, user_item],
        tool_options=tools,
        logical_turn_id="turn-1",
    )
    payload1 = _build_payload(turn1_request, scope)
    outputs = _parse_anthropic_turn(
        turn1_request,
        scope,
        payload1,
        [
            {"type": "thinking", "thinking": "思考内容", "signature": "sig-mut"},
            {"type": "tool_use", "id": "call-1", "name": "reply", "input": {"text": "好的"}},
        ],
    )

    next_system = _system_text("你是麦麦（已更新）") if mutation_kind == "system" else system_item
    next_user = _user_text("篡改后消息") if mutation_kind == "history_text" else user_item
    next_tools = (
        [
            *tools,
            ToolOption(
                name="wait",
                description="等待",
                parameters_schema_override={"type": "object", "properties": {}},
            ),
        ]
        if mutation_kind == "tools"
        else tools
    )
    turn2_request = ResponseRequest(
        model_info=model,
        context_items=[
            next_system,
            next_user,
            *outputs,
            FunctionCallOutputItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-1"),
                call_id="call-1",
                output="已发送",
                tool_name="reply",
            ),
            _user_text("继续", logical_turn_id="turn-2"),
        ],
        tool_options=next_tools,
        logical_turn_id="turn-2",
    )
    payload2 = _build_payload(turn2_request, scope)
    assert [block["type"] for block in payload2["messages"][1]["content"]] == ["tool_use"]


def test_anthropic_replays_when_only_cache_control_or_runtime_params_change() -> None:
    _provider, model, scope, tools = _make_scope_and_request_basics()
    turn1_items: List[ContextItem] = [_system_text("你是麦麦"), _user_text("第一句")]
    turn1_request = ResponseRequest(
        model_info=model,
        context_items=turn1_items,
        tool_options=tools,
        max_tokens=1024,
        extra_params={"thinking": {"type": "adaptive"}, "cache_control": {"type": "ephemeral"}},
        logical_turn_id="turn-1",
    )
    payload1 = _build_payload(turn1_request, scope)
    outputs = _parse_anthropic_turn(
        turn1_request,
        scope,
        payload1,
        [
            {"type": "thinking", "thinking": "保留推理", "signature": "sig-keep"},
            {"type": "tool_use", "id": "call-1", "name": "reply", "input": {"text": "收到"}},
        ],
    )

    turn2_request = ResponseRequest(
        model_info=model,
        context_items=[
            *turn1_items,
            *outputs,
            FunctionCallOutputItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-1"),
                call_id="call-1",
                output="已发送",
                tool_name="reply",
            ),
            _user_text("第二句", logical_turn_id="turn-2"),
        ],
        tool_options=tools,
        max_tokens=2048,
        extra_params={"thinking": {"type": "enabled", "budget_tokens": 1024}},
        logical_turn_id="turn-2",
    )
    payload2 = _build_payload(turn2_request, scope)
    assert [block["type"] for block in payload2["messages"][1]["content"]] == ["thinking", "tool_use"]


def test_anthropic_replays_legacy_fragment_without_prefix_sha256() -> None:
    _provider, model, scope, _tools = _make_scope_and_request_basics()
    legacy_reasoning = ReasoningItem(
        meta=ContextItemMeta.create(logical_turn_id="turn-1"),
        summary_parts=("旧推理",),
        representation=ReasoningRepresentation.SUMMARY,
        replay=ProviderReplayFragment.from_payload(
            scope, {"type": "thinking", "thinking": "旧推理", "signature": "sig-legacy"}
        ),
    )
    request = ResponseRequest(
        model_info=model,
        context_items=[_user_text("hello"), legacy_reasoning, _user_text("next", logical_turn_id="turn-2")],
        logical_turn_id="turn-2",
    )
    payload = _build_payload(request, scope)
    assert [block["type"] for block in payload["messages"][1]["content"]] == ["thinking"]


def test_resp_not_ok_preserves_summary_and_logs_sanitized_upstream_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, model, _scope, _tools = _make_scope_and_request_basics()
    raw_error = json.dumps(
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Invalid `signature` in `thinking` block",
            },
            "api_key": "sk-ant-should-redact",
        },
        ensure_ascii=False,
    )
    error = RespNotOkException(400, raw_error)
    assert str(error) == "参数不正确"

    monkeypatch.setattr(LLMOrchestrator, "_get_task_config_or_raise", lambda self: TaskConfig(model_list=[model.name]))
    orchestrator = LLMOrchestrator("planner", "maisaka.planner", "session-1")
    info = orchestrator._get_original_error_info(error)
    assert "上游响应:" in info
    assert "Invalid `signature` in `thinking` block" in info
    assert "sk-ant-should-redact" not in info
    assert "[REDACTED]" in info

    # cause 已包含相同上游正文时不重复追加上游响应
    wrapped = RespNotOkException(400, "exact cause body")
    wrapped.__cause__ = RuntimeError("HTTP 400 exact cause body")
    wrapped_info = orchestrator._get_original_error_info(wrapped)
    assert "底层异常:" in wrapped_info
    assert "上游响应:" not in wrapped_info

    long_raw = "x" * 4500
    long_error = RespNotOkException(400, long_raw)
    attempt = record_failed_generation_attempt(
        api_provider=provider,
        client_type="anthropic",
        error=long_error,
        model_info=model,
        operation="response",
        trace_context=RequestTraceContext(session_id="session-1", request_type="maisaka.planner", task_name="planner"),
    )
    assert attempt.error is not None
    assert attempt.error["message"] == "参数不正确"
    assert attempt.error["status_code"] == 400
    assert str(attempt.error["upstream_message"]).endswith("... (已截断)")

    json_attempt = record_failed_generation_attempt(
        api_provider=provider,
        client_type="anthropic",
        error=error,
        model_info=model,
        operation="response",
        trace_context=RequestTraceContext(session_id="session-1", request_type="maisaka.planner", task_name="planner"),
    )
    assert json_attempt.error is not None
    assert "Invalid `signature` in `thinking` block" in str(json_attempt.error["upstream_message"])
    assert "sk-ant-should-redact" not in str(json_attempt.error["upstream_message"])


class _FakeStreamContext:
    def __init__(self, response: "_FakeHttpResponse") -> None:
        self._response = response

    async def __aenter__(self) -> "_FakeHttpResponse":
        return self._response

    async def __aexit__(self, *_args: Any) -> bool:
        return False


class _FakeHttpResponse:
    def __init__(self, *, json_body: dict[str, Any] | None = None, sse_lines: List[str] | None = None) -> None:
        self.status_code = 200
        self.is_success = True
        self._json_body = json_body
        self._sse_lines = sse_lines or []
        self.text = ""

    async def aread(self) -> bytes:
        return b""

    def json(self) -> dict[str, Any]:
        assert self._json_body is not None
        return self._json_body

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._sse_lines:
            yield line


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_anthropic_client_uses_prefix_bound_replay_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    streaming: bool,
) -> None:
    provider, model, scope, tools = _make_scope_and_request_basics()
    with pytest.raises(ValueError, match="不能为空字符串"):
        ProviderReplayFragment.from_payload(scope, {"type": "thinking"}, prefix_sha256="   ")

    model = model.model_copy(update={"force_stream_mode": streaming})
    client = AnthropicClient(provider)
    captured_payloads: List[dict[str, Any]] = []
    call_index = 0

    def fake_stream(_method: str, _url: Any, *, json: dict[str, Any], **_kwargs: Any) -> _FakeStreamContext:
        nonlocal call_index
        call_index += 1
        captured_payloads.append(deepcopy(json))
        if streaming:
            sse_lines = [
                'data: {"type":"message_start","message":{"usage":{"input_tokens":50,"output_tokens":1}}}',
                "",
                'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":"","signature":""}}',
                "",
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking","thinking":"思考中"}}',
                "",
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature","signature":"sig-sse"}}',
                "",
                'data: {"type":"content_block_stop","index":0}',
                "",
                'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"call-sse","name":"reply","input":{}}}',
                "",
                'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"text\\":\\"hi\\"}"}}',
                "",
                'data: {"type":"content_block_stop","index":1}',
                "",
                'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":12}}',
                "",
                'data: {"type":"message_stop"}',
                "",
            ]
            return _FakeStreamContext(_FakeHttpResponse(sse_lines=sse_lines))

        body = {
            "id": f"msg_{call_index}",
            "type": "message",
            "role": "assistant",
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 50, "output_tokens": 12},
            "content": [
                {"type": "thinking", "thinking": "思考中", "signature": "sig-json"},
                {"type": "tool_use", "id": "call-json", "name": "reply", "input": {"text": "hi"}},
            ],
        }
        return _FakeStreamContext(_FakeHttpResponse(json_body=body))

    monkeypatch.setattr(client._http_client, "stream", fake_stream)
    try:
        base_history: List[ContextItem] = [_system_text("你是麦麦"), _user_text("你好")]
        turn1_req = ResponseRequest(
            model_info=model,
            context_items=[*base_history, _user_text("请分析后决定下一步：...")],
            tool_options=tools,
            logical_turn_id="turn-1",
        )
        turn1_resp, _ = await client._execute_response_request(turn1_req)
        turn1_reasoning = turn1_resp.output_items[0]
        assert isinstance(turn1_reasoning, ReasoningItem)
        assert turn1_reasoning.replay is not None
        assert turn1_reasoning.replay.prefix_sha256 is not None

        # 第 2 轮去掉第 1 轮末尾临时提示后，_execute_response_request 应自动省略失效 thinking block
        turn2_req = ResponseRequest(
            model_info=model,
            context_items=[
                *base_history,
                *turn1_resp.output_items,
                FunctionCallOutputItem(
                    meta=ContextItemMeta.create(logical_turn_id="turn-1"),
                    call_id="call-sse" if streaming else "call-json",
                    output="已发送",
                    tool_name="reply",
                ),
                _user_text("第二句", logical_turn_id="turn-2"),
            ],
            tool_options=tools,
            logical_turn_id="turn-2",
        )
        await client._execute_response_request(turn2_req)
        assert [block["type"] for block in captured_payloads[1]["messages"][1]["content"]] == ["tool_use"]
    finally:
        await client.aclose()
