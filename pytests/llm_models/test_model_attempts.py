"""验证模型调用的重试上限、截断处理与逐次用量统计。"""

from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, Tuple, cast
from unittest.mock import AsyncMock, Mock

from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChoiceDelta
from PIL import Image

import base64
import httpx
import io
import pytest

from src.config.model_configs import APIProvider, ModelInfo, ReasoningParseMode, TaskConfig, ToolArgumentParseMode
from src.llm_models import utils, utils_model
from src.llm_models.exceptions import LLMRequestError, NetworkConnectionError, RespNotOkException, RespParseException
from src.llm_models.model_client import anthropic_client, base_client, gemini_client, openai_responses_client
from src.llm_models.model_client.base_client import (
    APIResponse,
    EmbeddingRequest,
    RequestTraceContext,
    ResponseRequest,
    UsageRecord,
)
from src.llm_models.model_client.openai_client import (
    OpenaiClient,
    _default_normal_response_parser,
    _default_stream_response_handler,
)
from src.llm_models.model_client.plugin_client import PluginLLMClient
from src.llm_models.payload_content.context_item import ContextItemBuilder, build_portable_output_items
from src.llm_models.payload_content.tool_option import ToolOption
from src.llm_models.utils_model import LLMOrchestrator, TempMethodsLLMUtils
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError

ModelCall = Tuple[LLMOrchestrator, APIProvider, AsyncMock, Mock]


def _response(text: str, tokens: int) -> APIResponse:
    return APIResponse(
        output_items=build_portable_output_items(content=text, reasoning=None, tool_calls=[], logical_turn_id="turn"),
        usage=UsageRecord("test-model", "provider", tokens - 10, 10, tokens),
    )


@pytest.fixture
def model_call(monkeypatch: pytest.MonkeyPatch) -> ModelCall:
    task = TaskConfig(model_list=["test-model"])
    provider = APIProvider(name="provider", base_url="https://example.invalid", max_retry=2)
    monkeypatch.setattr(utils_model.asyncio, "sleep", AsyncMock())
    model = ModelInfo(name="test-model", api_provider=provider.name, model_identifier="model", model_type="llm")
    client = AsyncMock()
    record = Mock()
    monkeypatch.setattr(LLMOrchestrator, "_get_task_config_or_raise", lambda self: task)
    monkeypatch.setattr(LLMOrchestrator, "_schedule_llm_retry_event", Mock())
    monkeypatch.setattr(LLMOrchestrator, "_schedule_llm_error_event", Mock())
    monkeypatch.setattr(
        TempMethodsLLMUtils, "get_model_info_by_name", lambda name: model.model_copy(update={"name": name})
    )
    monkeypatch.setattr(TempMethodsLLMUtils, "get_provider_by_name", lambda name: provider)
    monkeypatch.setattr(utils_model.client_registry, "get_client_class_instance_async", AsyncMock(return_value=client))
    monkeypatch.setattr(utils_model.llm_usage_recorder, "record_usage_to_database", record)
    monkeypatch.setattr("src.services.model_task_usage_service.record_model_task_usage", Mock())
    monkeypatch.setattr(utils_model, "has_request_snapshot", lambda error: True)
    return LLMOrchestrator("planner", "test.calls", "session"), provider, client, record


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, message",
    [
        (413, "payload too large"),
        (400, "Exceeded limit on max bytes per data-uri item: 1048576"),
    ],
)
async def test_unchanged_payload_is_not_retried(model_call: ModelCall, status: int, message: str) -> None:
    orchestrator, _, client, _ = model_call
    error = RespNotOkException(status, message)
    client.get_response.side_effect = [error, _response("unexpected", 10)]
    with pytest.raises(RespNotOkException) as raised:
        await orchestrator.generate_response_async("纯文本")
    assert raised.value is error
    assert client.get_response.await_count == 1


def test_reencoding_a_small_png_as_a_larger_jpeg_keeps_original() -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="PNG")
    original = ContextItemBuilder().add_image_content("png", base64.b64encode(buffer.getvalue()).decode()).build()
    assert utils.compress_messages([original], img_target_size=64) == [original]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, expected", [(0, 1), (1, 1), (2, 2), (3, 2)])
async def test_smaller_image_retried_once_within_budget(
    model_call: ModelCall,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    expected: int,
) -> None:
    orchestrator, provider, client, _ = model_call
    provider.max_retry = limit
    first = ContextItemBuilder().add_image_content("png", "YWFhYWFh").build()
    smaller = ContextItemBuilder().add_image_content("jpeg", "YQ==").build()
    monkeypatch.setattr(utils_model, "normalize_context_images", lambda items, **kwargs: items)
    compress = Mock(return_value=[smaller])
    monkeypatch.setattr(utils_model, "compress_messages", compress)
    client.get_response.side_effect = [RespNotOkException(413), RespNotOkException(413), _response("unexpected", 10)]
    with pytest.raises(RespNotOkException):
        await orchestrator.generate_response_with_context_async(lambda client: [first])
    assert client.get_response.await_count == expected
    assert compress.call_count == expected - 1
    if expected == 2:
        assert client.get_response.await_args.args[0].context_items == [smaller]


@pytest.mark.asyncio
async def test_data_uri_retry_target_is_below_small_provider_limit(
    model_call: ModelCall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, _, client, _ = model_call
    first = ContextItemBuilder().add_image_content("png", "YWFhYWFh").build()
    smaller = ContextItemBuilder().add_image_content("jpeg", "YQ==").build()
    monkeypatch.setattr(utils_model, "normalize_context_images", lambda items, **kwargs: items)
    compress = Mock(return_value=[smaller])
    monkeypatch.setattr(utils_model, "compress_messages", compress)
    client.get_response.side_effect = [
        RespNotOkException(400, "Exceeded limit on max bytes per data-uri item: 262144"),
        _response("完成", 110),
    ]
    result = await orchestrator.generate_response_with_context_async(lambda client: [first])
    assert result.response == "完成"
    assert 0 < compress.call_args.args[1] < 262144
    assert client.get_response.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeds", [True, False])
async def test_usage_of_invalid_text_tool_is_kept_on_retry(model_call: ModelCall, succeeds: bool) -> None:
    orchestrator, _, client, record = model_call
    tool = ToolOption(
        name="wait",
        description="等待",
        parameters_schema_override={"type": "object", "properties": {"seconds": {"type": "integer"}}},
    )
    invalid = "<wait><seconds>bad</seconds></wait>"
    client.get_response.side_effect = [
        _response(invalid, 110),
        _response("<wait><seconds>1</seconds></wait>" if succeeds else invalid, 210),
    ]
    call = orchestrator.generate_response_async("等待", tools=[tool], session_id="override")
    if succeeds:
        result = await call
        assert result.total_tokens == 210
    else:
        with pytest.raises(RespParseException):
            await call
    assert [entry.kwargs["model_usage"].total_tokens for entry in record.call_args_list] == [110, 210]
    assert [entry.kwargs["session_id"] for entry in record.call_args_list] == ["override", "override"]
    assert orchestrator.model_usage["test-model"][0] == 320


@pytest.mark.asyncio
async def test_embedding_usage_excludes_wait_on_each_attempt(
    model_call: ModelCall, monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, _, client, record = model_call
    now = 1000.0
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(utils_model, "time", clock)
    monkeypatch.setattr(base_client, "time", clock)
    final_usage = UsageRecord("test-model", "provider", 12, 0, 12)

    async def embed(request: EmbeddingRequest) -> APIResponse:
        nonlocal now
        trace = request.trace_context
        assert trace is not None
        trace.rate_limit_wait_seconds += 3
        now += 5
        if trace.attempt == 1:
            trace.reported_usage = (10, 0, 10)
            raise RespParseException(message="缺少向量")
        trace.reported_usage = (12, 0, 12)
        return APIResponse(embedding=[1.0], usage=final_usage)

    client.get_embedding.side_effect = embed
    await orchestrator.get_embedding("问题")
    rows = [entry.kwargs for entry in record.call_args_list]
    assert [row["model_usage"].total_tokens for row in rows] == [10, 12]
    assert rows[1]["model_usage"] is final_usage
    assert [row["request_started_at"].timestamp() for row in rows] == [1000, 1005]
    assert [row["time_cost"] for row in rows] == [2, 2]


@pytest.mark.asyncio
async def test_voice_and_snapshot_each_record_usage_once(model_call: ModelCall) -> None:
    orchestrator, _, client, record = model_call
    client.get_audio_transcriptions.return_value = _response("转写完成", 135)
    result = await orchestrator.generate_response_for_voice("YQ==")
    assert result.text == "转写完成"
    client.get_response.return_value = _response("完成", 120)
    snapshot = ResponseRequest(
        model_info=TempMethodsLLMUtils.get_model_info_by_name("test-model"),
        context_items=[ContextItemBuilder().add_text_content("问题").build()],
    )
    await orchestrator.generate_response_from_snapshot_async(snapshot)
    assert [entry.kwargs["model_usage"].total_tokens for entry in record.call_args_list] == [135, 120]
    assert all(entry.kwargs["session_id"] == "session" for entry in record.call_args_list)


async def _parse_tool(
    stream: bool,
    finish_reason: str | None,
    arguments: str,
    trace_context: RequestTraceContext | None = None,
) -> APIResponse:
    parser_args: Dict[str, Any] = {
        "reasoning_parse_mode": ReasoningParseMode.AUTO,
        "tool_argument_parse_mode": ToolArgumentParseMode.AUTO,
        "reasoning_key": "reasoning_content",
        "logical_turn_id": "turn",
        "max_tokens": 2048,
        "trace_context": trace_context,
    }
    tool = SimpleNamespace(
        index=0, id="call", type="function", function=SimpleNamespace(name="wait", arguments=arguments)
    )
    usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
    if stream:

        async def events() -> AsyncIterator[SimpleNamespace]:
            delta = ChoiceDelta.model_construct(tool_calls=[tool])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])
            if finish_reason:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=ChoiceDelta(), finish_reason=finish_reason)])
            yield SimpleNamespace(choices=[], usage=usage)

        response, _ = await _default_stream_response_handler(cast(Any, events()), None, **parser_args)
    else:
        message = SimpleNamespace(content=None, tool_calls=[tool])
        choices = [SimpleNamespace(message=message, finish_reason=finish_reason)]
        raw = cast(ChatCompletion, SimpleNamespace(choices=choices, usage=usage))
        response, _ = _default_normal_response_parser(raw, **parser_args)
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("stream, finish_reason", [(True, None), (True, "length"), (False, "length")])
@pytest.mark.parametrize("arguments", ["", '{"seconds":1'])
async def test_truncated_tool_is_rejected_before_argument_repair(
    stream: bool,
    finish_reason: str | None,
    arguments: str,
) -> None:
    with pytest.raises(RespParseException, match="finish_reason"):
        await _parse_tool(stream, finish_reason, arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_completed_tool_is_still_available(stream: bool) -> None:
    response = await _parse_tool(stream, "tool_calls", '{"seconds":10}')
    assert response.tool_calls and response.tool_calls[0].args == {"seconds": 10}


def test_truncation_also_blocks_tool_calls_inside_message_content() -> None:
    message = SimpleNamespace(content=[{"type": "tool_use", "name": "wait", "input": {}}])
    raw = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="length")])
    with pytest.raises(RespParseException, match="finish_reason"):
        _default_normal_response_parser(
            cast(ChatCompletion, raw),
            reasoning_parse_mode=ReasoningParseMode.AUTO,
            tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
            reasoning_key="reasoning_content",
            logical_turn_id="turn",
            max_tokens=2048,
            trace_context=None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_truncated_attempt_usage_is_kept_without_reusing_it_on_next_error(
    model_call: ModelCall, stream: bool
) -> None:
    orchestrator, _, client, record = model_call

    async def respond(request: ResponseRequest) -> APIResponse:
        assert request.trace_context is not None
        if request.trace_context.attempt == 1:
            return await _parse_tool(stream, "length", '{"seconds":1', request.trace_context)
        raise RespNotOkException(400)

    client.get_response.side_effect = respond
    with pytest.raises(RespNotOkException):
        await orchestrator.generate_response_async("等待")
    assert [entry.kwargs["model_usage"].total_tokens for entry in record.call_args_list] == [110]


@pytest.mark.asyncio
async def test_usage_stays_with_the_model_that_reported_it(model_call: ModelCall) -> None:
    orchestrator, provider, client, record = model_call
    orchestrator.model_for_task.model_list.append("backup")
    orchestrator.model_for_task.selection_strategy = "sequential"
    provider.max_retry = 1

    async def respond(request: ResponseRequest) -> APIResponse:
        if request.model_info.name == "test-model":
            return await _parse_tool(True, "length", "", request.trace_context)
        return _response("完成", 90)

    client.get_response.side_effect = respond
    result = await orchestrator.generate_response_async("等待")
    assert result.model_name == "backup"
    assert [
        (entry.kwargs["model_info"].name, entry.kwargs["model_usage"].total_tokens) for entry in record.call_args_list
    ] == [("test-model", 110), ("backup", 90)]


@pytest.mark.asyncio
async def test_usage_write_failure_keeps_response_and_logs_context(
    model_call: ModelCall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, _, client, _ = model_call
    monkeypatch.setattr(utils_model, "llm_usage_recorder", utils.LLMUsageRecorder())
    monkeypatch.setattr(utils, "get_db_session", Mock(side_effect=RuntimeError("数据库不可用")))
    logger = Mock()
    monkeypatch.setattr(utils, "logger", logger)
    client.get_response.return_value = _response("完成", 110)
    assert (await orchestrator.generate_response_async("请求")).total_tokens == 110
    client.get_response.assert_awaited_once()
    logger.exception.assert_called_once()
    assert all(value in logger.exception.call_args.args[0] for value in ("test-model", "test.calls", "session", "110"))


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", [None, "MAX_TOKENS", "SAFETY", "STOP"])
@pytest.mark.parametrize("kind", ["tool", "text_tool", "text"])
async def test_gemini_stream_requires_success_before_using_tools(
    model_call: ModelCall,
    finish_reason: str | None,
    kind: str,
) -> None:
    orchestrator, provider, client, record = model_call
    provider.max_retry = 1

    async def events() -> AsyncIterator[Any]:
        if kind == "tool":
            part = SimpleNamespace(function_call=SimpleNamespace(name="wait", args={}))
        else:
            part = SimpleNamespace(text="<wait></wait>" if kind == "text_tool" else "普通正文")
        candidate = SimpleNamespace(content=SimpleNamespace(parts=[part]), finish_reason=finish_reason)
        yield SimpleNamespace(candidates=[candidate])
        usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=10, total_token_count=110)
        yield SimpleNamespace(candidates=[], usage_metadata=usage)

    async def respond(request: ResponseRequest) -> APIResponse:
        response, _ = await gemini_client._default_stream_response_handler(
            events(),
            None,
            logical_turn_id=request.logical_turn_id,
            trace_context=request.trace_context,
        )
        return response

    client.get_response.side_effect = respond
    call = orchestrator.generate_response_async("等待", tools=[ToolOption(name="wait", description="等待")])
    if kind == "text":
        assert (await call).response == "普通正文"
    elif finish_reason == "STOP":
        assert (await call).tool_calls
    else:
        with pytest.raises(RespParseException, match="finish_reason"):
            await call
    record.assert_called_once()
    assert record.call_args.kwargs["model_usage"].total_tokens == 110


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop, total", [("message_start", 101), ("message_delta", 110), ("max_tokens", 110), ("tool_use", 110)]
)
async def test_anthropic_tool_records_latest_usage(model_call: ModelCall, stop: str, total: int) -> None:
    orchestrator, provider, client, record = model_call
    provider.max_retry = 1

    async def events() -> AsyncIterator[Dict[str, Any]]:
        yield {"type": "message_start", "message": {"usage": {"input_tokens": 100, "output_tokens": 1}}}
        if stop == "message_start":
            return
        block = {"type": "tool_use", "id": "id", "name": "wait", "input": {}}
        yield {"type": "content_block_start", "index": 0, "content_block": block}
        args = '{"seconds":2}' if stop == "tool_use" else "{"
        yield {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": args}}
        yield {"type": "content_block_stop", "index": 0}
        reason = "tool_use" if stop == "tool_use" else "max_tokens"
        yield {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 10}}
        if stop != "message_delta":
            yield {"type": "message_stop"}

    async def respond(request: ResponseRequest) -> APIResponse:
        message = await anthropic_client._collect_stream(events(), request.trace_context)
        response, _ = anthropic_client._parse_response(message, request, Mock())
        return response

    client.get_response.side_effect = respond
    call = orchestrator.generate_response_async("等待")
    if stop == "tool_use":
        calls = (await call).tool_calls
        assert calls and calls[0].args == {"seconds": 2}
    else:
        with pytest.raises(RespParseException, match="max_tokens" if stop == "max_tokens" else "message_stop"):
            await call
    record.assert_called_once()
    assert record.call_args.kwargs["model_usage"].total_tokens == total


@pytest.mark.asyncio
@pytest.mark.parametrize("status, item_status", [("incomplete", "completed"), ("completed", "incomplete")])
async def test_responses_incomplete_tool_is_rejected_and_counted(
    model_call: ModelCall,
    status: str,
    item_status: str,
) -> None:
    orchestrator, provider, client, record = model_call
    provider.max_retry = 1

    async def respond(request: ResponseRequest) -> APIResponse:
        tool = {"type": "function_call", "status": item_status, "call_id": "id", "name": "wait", "arguments": ""}
        raw = {"status": status, "output": [tool], "usage": {"input_tokens": 100, "output_tokens": 10}}
        response, _ = openai_responses_client._parse_completed_response(
            raw,
            request,
            provider.name,
            provider.base_url,
            ToolArgumentParseMode.AUTO,
        )
        return response

    client.get_response.side_effect = respond
    with pytest.raises(RespParseException, match="incomplete"):
        await orchestrator.generate_response_async("等待")
    record.assert_called_once()
    assert record.call_args.kwargs["model_usage"].total_tokens == 110


@pytest.mark.asyncio
async def test_anthropic_timeout_raises_retryable_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = APIProvider(name="anthropic-test", base_url="https://example.invalid/v1", api_key="sk-test")
    client = anthropic_client.AnthropicClient(provider)
    model = ModelInfo(
        model_identifier="claude-test",
        name="claude-test",
        api_provider=provider.name,
        model_type="llm",
    )
    request = ResponseRequest(
        model_info=model,
        context_items=[ContextItemBuilder().add_text_content("hi").build()],
        logical_turn_id="turn",
    )
    def _failing_stream(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(client._http_client, "stream", _failing_stream)

    try:
        with pytest.raises(NetworkConnectionError, match="超时"):
            await client.get_response(request)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_gemini_narrows_transport_errors_without_masking_local_exceptions() -> None:
    provider = APIProvider(name="gemini-test", base_url="https://example.invalid", api_key="key", client_type="gemini")
    client = gemini_client.GeminiClient.__new__(gemini_client.GeminiClient)
    client.api_provider = provider
    model = ModelInfo(
        model_identifier="gemini-test",
        name="gemini-test",
        api_provider=provider.name,
        model_type="llm",
    )
    request = ResponseRequest(
        model_info=model,
        context_items=[ContextItemBuilder().add_text_content("hi").build()],
        logical_turn_id="turn",
    )

    client.client = cast(
        Any,
        SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=AsyncMock(side_effect=RuntimeError("bug"))))),
    )
    with pytest.raises(RuntimeError, match="bug"):
        await client.get_response(request)

    client.client = cast(
        Any,
        SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=AsyncMock(side_effect=httpx.ConnectError("down")))
            )
        ),
    )
    with pytest.raises(NetworkConnectionError, match="down"):
        await client.get_response(request)


@pytest.mark.asyncio
async def test_plugin_client_maps_rpc_timeout_and_non_retryable_errors() -> None:
    provider = APIProvider(name="plugin-test", base_url="https://example.invalid", client_type="custom")
    supervisor = Mock()
    client = PluginLLMClient(provider, supervisor=supervisor, plugin_id="demo", client_type="custom")

    supervisor.invoke_llm_provider = AsyncMock(side_effect=RPCError(ErrorCode.E_TIMEOUT, "rpc timeout"))
    with pytest.raises(NetworkConnectionError, match="超时"):
        await client._invoke_provider("response", {})

    supervisor.invoke_llm_provider = AsyncMock(side_effect=RPCError(ErrorCode.E_BAD_PAYLOAD, "bad request"))
    with pytest.raises(LLMRequestError) as rpc_exc:
        await client._invoke_provider("response", {})
    assert not isinstance(rpc_exc.value, RespParseException)

    supervisor.invoke_llm_provider = AsyncMock(
        return_value=SimpleNamespace(error=None, payload={"success": False, "result": "upstream failed"})
    )
    with pytest.raises(LLMRequestError, match="upstream failed") as fail_exc:
        await client._invoke_provider("response", {})
    assert not isinstance(fail_exc.value, RespParseException)


def test_openai_client_rejects_invalid_parse_mode() -> None:
    provider = APIProvider(name="openai-test", base_url="https://example.invalid/v1", api_key="sk-test")
    provider.reasoning_parse_mode = cast(Any, "invalid_mode")
    with pytest.raises(ValueError):
        OpenaiClient(provider)

    provider2 = APIProvider(name="openai-test-2", base_url="https://example.invalid/v1", api_key="sk-test")
    provider2.tool_argument_parse_mode = cast(Any, "invalid_mode")
    with pytest.raises(ValueError):
        OpenaiClient(provider2)
