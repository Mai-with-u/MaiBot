"""验证模型调用的重试上限、截断处理与逐次用量统计。"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, Tuple, cast
from unittest.mock import AsyncMock, Mock

from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChoiceDelta
from PIL import Image

import asyncio
import base64
import httpx
import io
import json
import os
import pytest
import threading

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


@pytest.mark.asyncio
async def test_execute_request_always_releases_usage_penalty_on_non_attempt_exception(
    model_call: ModelCall,
) -> None:
    orchestrator, _, _, _ = model_call

    def failing_factory(_client: Any) -> Any:
        raise ValueError("不受支持的图片格式")

    with pytest.raises(ValueError, match="不受支持的图片格式"):
        await orchestrator.generate_response_with_context_async(failing_factory)

    assert orchestrator.model_usage["test-model"] == (0, 0, 0)


@pytest.mark.asyncio
async def test_snapshot_serialization_runs_inside_to_thread_and_uses_injected_hooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llm_models import request_snapshot
    from src.llm_models.model_client.base_client import AudioTranscriptionRequest

    main_thread = threading.get_ident()
    serialize_threads: list[int] = []
    real_serialize = request_snapshot.serialize_client_request_snapshot

    def tracking_serialize(req: Any) -> Dict[str, Any]:
        serialize_threads.append(threading.get_ident())
        return real_serialize(req)

    monkeypatch.setattr(request_snapshot, "serialize_client_request_snapshot", tracking_serialize)

    log_dir = tmp_path / "llm_error"
    audio_dir = tmp_path / "prompt_audio"
    monkeypatch.setattr(request_snapshot, "LLM_REQUEST_LOG_DIR", log_dir)
    monkeypatch.setattr(request_snapshot, "LLM_REQUEST_AUDIO_DIR", audio_dir)

    written_files: list[Path] = []
    appended_lines: list[str] = []
    deleted_batches: list[list[Path]] = []
    sanitize_lock_states: list[bool] = []

    @contextmanager
    def fake_collect():
        yield {}

    def fake_sanitize(item: Dict[str, Any], *, keep_base64: bool = False) -> Dict[str, Any]:
        del keep_base64
        # 脱敏必须在存储锁外执行
        sanitize_lock_states.append(request_snapshot._storage_operation != "")
        return dict(item)

    def fake_write(file_path: Path, content: str, _assets: Dict[Path, bytes]) -> None:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        written_files.append(file_path)

    def fake_append(file_path: Path, line: str, _assets: Dict[Path, bytes]) -> None:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with file_path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
        appended_lines.append(line)

    def fake_delete(paths: Any) -> None:
        batch = list(paths)
        deleted_batches.append(batch)
        for path in batch:
            path.unlink(missing_ok=True)

    hooks = request_snapshot.SnapshotHooks(
        resolve_session_dir_name=lambda sid: sid,
        collect_image_assets=fake_collect,
        sanitize_context_items=lambda items, keep_base64=False: [
            fake_sanitize({"item_type": type(i).__name__}, keep_base64=keep_base64) for i in items
        ],
        sanitize_context_item_snapshot=fake_sanitize,
        write_record_file=fake_write,
        append_record_event=fake_append,
        delete_record_files=fake_delete,
    )

    provider = APIProvider(name="p", base_url="https://example.invalid/v1", api_key="k", max_retry=2)
    model = ModelInfo(name="m", api_provider="p", model_identifier="m", model_type="llm")
    trace_ctx = RequestTraceContext(request_id="req1", session_id="s1", task_name="replyer")

    with request_snapshot.use_snapshot_hooks(hooks):
        # 1) 验证 save_failed_request_snapshot 在线程内执行 serialize_client_request_snapshot，且脱敏在锁外
        req = ResponseRequest(
            model_info=model,
            context_items=[ContextItemBuilder().add_text_content("hello").build()],
            trace_context=trace_ctx,
        )
        path1 = await asyncio.to_thread(
            request_snapshot.save_failed_request_snapshot,
            api_provider=provider,
            client_type="openai",
            error=RespNotOkException(500, "err1"),
            request=req,
            model_info=model,
            operation="response",
            trace_context=trace_ctx,
        )
        assert path1 is not None and path1.is_file()
        assert serialize_threads and all(tid != main_thread for tid in serialize_threads)
        assert sanitize_lock_states == [False]

        # 2) 重试同输入失败应追加轻量事件，不重读主 JSON 也不复写 request_items/tool_definitions
        read_spy = Mock(side_effect=AssertionError("不应重读原始快照 JSON"))
        monkeypatch.setattr(request_snapshot, "_read_snapshot", read_spy)
        trace_ctx.attempt = 2
        await asyncio.to_thread(
            request_snapshot.save_failed_request_snapshot,
            api_provider=provider,
            client_type="openai",
            error=RespNotOkException(500, "err2"),
            request=req,
            model_info=model,
            operation="response",
            trace_context=trace_ctx,
        )
        read_spy.assert_not_called()
        assert len(appended_lines) == 1
        delta_event = json.loads(appended_lines[0])
        assert delta_event["type"] == "failed_attempt"
        assert "request_items" not in delta_event["snapshot"]
        assert "tool_definitions" not in delta_event["snapshot"]

        # 3) 音频快照淘汰时应批量删除并清理不再被引用的 prompt_audio 文件
        old_trace = RequestTraceContext(request_id="req-audio-old", session_id="s1", started_at=100.0)
        old_audio_req = AudioTranscriptionRequest(
            model_info=model,
            audio_base64=base64.b64encode(b"old-audio-bytes").decode("ascii"),
            trace_context=old_trace,
        )
        old_path = await asyncio.to_thread(
            request_snapshot.save_failed_request_snapshot,
            api_provider=provider,
            client_type="openai",
            error=RespNotOkException(500, "audio-err"),
            request=old_audio_req,
            model_info=model,
            operation="audio_transcription",
            trace_context=old_trace,
        )
        assert old_path is not None and old_path.exists()
        assert len(list(audio_dir.glob("*"))) == 1
        os.utime(old_path, (100.0, 100.0))

        monkeypatch.setattr(request_snapshot, "_get_llm_request_snapshot_limit", lambda: 1)
        new_trace = RequestTraceContext(request_id="req-newest", session_id="s1")
        new_req = ResponseRequest(
            model_info=model,
            context_items=[ContextItemBuilder().add_text_content("newest").build()],
            trace_context=new_trace,
        )
        new_path = await asyncio.to_thread(
            request_snapshot.save_failed_request_snapshot,
            api_provider=provider,
            client_type="openai",
            error=RespNotOkException(500, "new-err"),
            request=new_req,
            model_info=model,
            operation="response",
            trace_context=new_trace,
        )
        assert new_path is not None and new_path.exists()
        assert not old_path.exists()
        assert any(old_path in batch for batch in deleted_batches)
        assert not list(audio_dir.glob("*"))


@pytest.mark.asyncio
async def test_orchestrator_supports_injected_event_hooks_and_snapshot_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retry_events: list[Dict[str, Any]] = []
    error_events: list[Dict[str, Any]] = []

    async def on_retry(**kwargs: Any) -> None:
        retry_events.append(kwargs)

    async def on_error(**kwargs: Any) -> None:
        error_events.append(kwargs)

    task = TaskConfig(model_list=["test-model"])
    provider = APIProvider(name="provider", base_url="https://example.invalid", max_retry=2, retry_interval=1)
    model = ModelInfo(name="test-model", api_provider=provider.name, model_identifier="model", model_type="llm")
    client = AsyncMock()
    client.get_response.side_effect = [
        RespNotOkException(500, "boom-1"),
        _response("ok", 50),
    ]

    monkeypatch.setattr(utils_model.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(LLMOrchestrator, "_get_task_config_or_raise", lambda self: task)
    monkeypatch.setattr(TempMethodsLLMUtils, "get_model_info_by_name", lambda name: model)
    monkeypatch.setattr(TempMethodsLLMUtils, "get_provider_by_name", lambda name: provider)
    monkeypatch.setattr(utils_model.client_registry, "get_client_class_instance_async", AsyncMock(return_value=client))
    monkeypatch.setattr(utils_model.llm_usage_recorder, "record_usage_to_database", Mock())
    monkeypatch.setattr("src.services.model_task_usage_service.record_model_task_usage", Mock())
    monkeypatch.setattr(utils_model, "has_request_snapshot", lambda error: True)
    monkeypatch.setattr(utils_model, "update_failed_request_attempt", Mock())
    monkeypatch.setattr(utils_model, "mark_request_succeeded", Mock())

    orchestrator = LLMOrchestrator(
        "planner",
        request_type="custom.non_maisaka",
        session_id="chat-1",
        event_hooks=utils_model.LLMEventHooks(on_retry=on_retry, on_error=on_error),
        capture_request_snapshot=True,
        verbose_request_logging=False,
    )
    result = await orchestrator.generate_response_async("hi")
    await asyncio.sleep(0)
    assert result.request_snapshot is not None
    assert len(retry_events) == 1
    assert retry_events[0]["request_type"] == "custom.non_maisaka"
    assert error_events == []
