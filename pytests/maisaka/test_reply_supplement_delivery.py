from datetime import datetime
from functools import partial
from maibot_sdk.context import PluginContext
from types import SimpleNamespace
from typing import Any, Callable, Dict, Optional, cast
from unittest.mock import AsyncMock, Mock

import json

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    AtComponent,
    ImageComponent,
    MessageSequence,
    TextComponent,
)
from src.common.data_models.reply_generation_data_models import LLMCompletionResult, ReplyGenerationResult
from src.llm_models.payload_content.context_item import FunctionCallOutputItem
from src.llm_models.payload_content.tool_option import ToolCall
from src.maisaka import reasoning_engine, reply_supplement
from src.maisaka.builtin_tool import reply
from src.maisaka.builtin_tool.context import (
    BuiltinToolRuntimeContext,
    PostProcessedReplyMessage,
    ResolvedReplyAttachments,
)
from src.maisaka.context.messages import ReferenceMessage, SessionBackedMessage
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.platform_io import DeliveryBatch, DeliveryReceipt, DeliveryStatus, RouteKey
from src.platform_io.drivers.plugin_driver import PluginPlatformDriver
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult
from src.plugins.built_in.qq_official_adapter.plugin import QQOfficialAdapterPlugin
from src.plugins.built_in.qq_official_adapter.settings import AdapterSettings
from src.services import send_service
from src.services.send_service import _send_to_target_with_message


def _sent_message(message_id: str) -> SessionMessage:
    return SessionMessage(message_id=message_id, timestamp=datetime.now(), platform="qq")


@pytest.fixture
def delivery(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    target = SessionMessage(message_id="incoming", timestamp=datetime.now(), platform="qq")
    target.message_info = MessageInfo(user_info=UserInfo(user_id="user", user_nickname="User"))
    runtime = SimpleNamespace(
        chat_stream=SimpleNamespace(platform="qq", account_id="bot", group_id="", user_id="user",
                                    is_group_session=False),
        session_id="session",
        log_prefix="[test]",
        _chat_history=[],
        _update_stage_status=Mock(),
        build_reply_history=AsyncMock(return_value=[]),
        record_planner_reply=Mock(),
    )
    generation = ReplyGenerationResult(success=True, completion=LLMCompletionResult(response_text="正文"))
    generate = AsyncMock(return_value=(True, generation))
    send = AsyncMock(return_value=_sent_message("sent"))
    monkeypatch.setattr(reply, "get_bot_account", lambda *_: "bot")
    monkeypatch.setattr(reply, "is_bot_self", lambda *_: False)
    monkeypatch.setattr(reply, "get_reply_extensions", lambda _: {})
    monkeypatch.setattr(reply, "_invoke_before_post_process_hook", AsyncMock(return_value=("正文", {
        "skip_post_process": True,
        "enable_splitter": False,
        "enable_chinese_typo": False,
    })))
    monkeypatch.setattr(reply, "_resolve_reply_quote", AsyncMock(return_value=(False, 0.0)))
    monkeypatch.setattr(reply.replyer_manager, "get_replyer", lambda **_: SimpleNamespace(
        generate_reply_with_context=generate,
    ))
    monkeypatch.setattr(reply.send_service, "_send_to_target_with_message", send)
    return SimpleNamespace(runtime=runtime, target=target, generate=generate, send=send, generation=generation)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for_target", [False, True])
async def test_retry_failure_sends_body_and_reports_it_to_next_planner(monkeypatch, delivery, wait_for_target):
    generate_once = AsyncMock(side_effect=ValueError("invalid plan"))
    monkeypatch.setattr(reply_supplement, "_generate_reply_supplement_once", generate_once)

    async def generate_body(**kwargs):
        if wait_for_target:
            assert await kwargs["resolve_reply_target"]() is delivery.target
        await kwargs["reply_history_builder"]()
        return True, delivery.generation

    delivery.generate.side_effect = generate_body
    runtime = delivery.runtime
    older = _sent_message("older")
    older.session_id = runtime.session_id
    older.raw_message = MessageSequence([TextComponent("上一条")])
    entry = SessionBackedMessage.from_session_message(older, raw_message=older.raw_message, visible_text="上一条")
    runtime._chat_loop_service = SimpleNamespace(planner_request_snapshot=SimpleNamespace(history=(entry,)))
    runtime._message_turn_scheduler = Mock()
    runtime._max_internal_rounds = 2
    runtime._monitor_run_id = "run"
    runtime._agent_state = "active"
    runtime._prepare_tool_prompt_records = Mock(return_value=[])
    runtime._render_context_usage_panel = Mock()
    engine = reasoning_engine.MaisakaReasoningEngine(runtime)
    record = AsyncMock()
    monkeypatch.setattr(engine, "_record_tool_execution_effects", record)
    cycle = CycleDetail(cycle_id=1)
    monkeypatch.setattr(engine, "_end_cycle", AsyncMock(return_value=cycle))
    monkeypatch.setattr(reasoning_engine, "emit_planner_snapshot", AsyncMock())
    state = reasoning_engine.CycleRuntimeState(reply_target_message=delivery.target)

    await engine._reply_from_planner_content("发言指导", cycle, state)
    expected = {"incoming"} if wait_for_target else {"incoming", "older"}
    runtime.build_reply_history.assert_awaited_once_with(target_message_ids=expected)
    assert generate_once.await_count == 2
    assert generate_once.await_args_list[-1].kwargs["retry_error"] == "ValueError: invalid plan"
    delivery.send.assert_awaited_once()
    assert delivery.send.await_args.kwargs["reply_message"] is delivery.target
    record.assert_awaited_once()
    result = record.await_args_list[0].args[1]
    assert result.success and result.structured_content["reply_text"] == "正文"
    assert result.metadata["reply_supplement"]["status"] == "failed"
    assert result.metadata["reply_schedule"]["mode"] == ("serial" if wait_for_target else "parallel")

    assert not runtime._chat_history
    await engine._finalize_cycle(cycle_detail=cycle, round_index=0, state=state)
    notice, = runtime._chat_history
    assert isinstance(notice, ReferenceMessage)
    assert notice.content == "上一轮回复正文已发送，未发送的补充内容：补充编排。"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wait_for_target", "candidates", "expected"),
    [(False, {"2", "3"}, {"2", "3", "30"}), (False, None, None), (True, {"2", "3"}, {"2"})],
)
async def test_supplement_can_retarget_after_body_history_is_built(delivery, wait_for_target, candidates, expected):
    delivery.target.message_id = "30"
    selected = _sent_message("2")
    selected.message_info = delivery.target.message_info

    async def supplement_runner():
        plan = reply_supplement.ReplySupplementPlan.model_validate({"msg_id": "2", "parts": [{"type": "reply"}]})
        resources = reply_supplement.SupplementResources(
            messages={"2": selected}, pictures={}, allow_at=False, allow_quote=True,
            context_emojis={}, session_id="session",
        )
        return reply_supplement.resolve_supplement(plan, resources, {})

    async def generate_body(**kwargs):
        if wait_for_target:
            assert await kwargs["resolve_reply_target"]() is selected
        await kwargs["reply_history_builder"]()
        return True, delivery.generation

    delivery.generate.side_effect = generate_body
    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime), {"chat_anlyze": "发言指导", "msg_id": "30"},
        call_id="reply", target_message=delivery.target, supplement_runner=supplement_runner,
        supplement_target_ids=candidates,
    )
    assert result.success
    delivery.runtime.build_reply_history.assert_awaited_once_with(target_message_ids=expected)
    assert delivery.send.await_args.kwargs["reply_message"] is selected
    assert result.metadata["reply_schedule"]["mode"] == ("serial" if wait_for_target else "parallel")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["load", "send_before", "send_after", "body"])
async def test_supplemental_image_failure_is_independent_of_body_delivery(monkeypatch, delivery, failure_stage):
    image = ImageComponent(binary_hash="image", binary_data=b"image")
    if failure_stage == "load":
        monkeypatch.setattr(image, "load_image_binary", AsyncMock(side_effect=OSError("missing image")))

    async def supplement_runner():
        image_node = {"type": "pic", "source": "incoming", "index": 0}
        reply_node = {"type": "reply"}
        parts = [reply_node, image_node] if failure_stage == "send_after" else [image_node, reply_node]
        plan = reply_supplement.ReplySupplementPlan.model_validate({"parts": parts})
        resources = reply_supplement.SupplementResources(
            messages={}, pictures={"incoming": [image]}, allow_at=False, allow_quote=False,
            context_emojis={}, session_id="session",
        )
        return reply_supplement.resolve_supplement(plan, resources, {})

    if failure_stage == "send_before":
        delivery.send.side_effect = [None, _sent_message("body")]
    elif failure_stage in {"send_after", "body"}:
        delivery.send.side_effect = [_sent_message("first"), None]

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime), {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply", target_message=delivery.target, supplement_runner=supplement_runner,
    )
    assert delivery.send.await_count == (1 if failure_stage == "load" else 2)
    body_call = delivery.send.await_args_list[0 if failure_stage == "send_after" else -1]
    assert body_call.kwargs["processed_plain_text"] == "正文"
    if failure_stage == "body":
        assert not result.success
        assert result.metadata["sent_message_ids"] == ["first"]
        assert result.metadata["send_results"] == [
            {
                "index": 0,
                "segment": "[图片，识别中.....]",
                "set_quote": False,
                "success": True,
                "message_id": "first",
            },
            {
                "index": 1,
                "segment": "正文",
                "set_quote": False,
                "success": False,
                "message_id": "",
            },
        ]
        return
    assert result.success and result.structured_content["reply_text"] == "正文"
    assert result.metadata["reply_supplement"] == {"status": "partial", "failed_items": ["图片"]}


@pytest.mark.asyncio
async def test_failed_reply_preserves_error_and_receipts_in_planner_history(delivery: SimpleNamespace) -> None:
    delivery.send.return_value = None
    engine = reasoning_engine.MaisakaReasoningEngine(delivery.runtime)
    engine._active_logical_turn_id = "turn"
    arguments = {"chat_anlyze": "发言指导", "msg_id": "incoming"}
    call = ToolCall(call_id="reply-1", func_name="reply", args=arguments)
    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(engine, delivery.runtime),
        arguments,
        call_id=call.call_id,
        target_message=delivery.target,
    )
    engine._append_tool_execution_result(call, result)

    (entry,) = delivery.runtime._chat_history
    item = entry.to_context_item()
    assert isinstance(item, FunctionCallOutputItem) and not item.success
    payload = json.loads(item.output)
    assert payload["message"] == result.error_message == "可见回复生成成功，但发送失败。"
    assert payload["msg_id"] == "incoming"
    assert payload["reply_segments"] == ["正文"]
    assert payload["send_results"][0]["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "scenario", "reason"),
    [
        (40054002, "rejected", "bot_muted"),
        (40034105, "rejected", "proactive_send_not_allowed"),
        (40000000, "unknown", None),
        (40054002, "no_routes", None),
        (40054002, "mixed_routes", "bot_muted"),
        (40054002, "conflicting_rejections", "bot_muted"),
        (40054002, "another_route_sent", None),
        (40054002, "after_send_error", "bot_muted"),
        (40054002, "partial", "bot_muted"),
        (40054002, "partial_mixed_routes", "bot_muted"),
        (40054002, "partial_conflicting_rejections", "proactive_send_not_allowed"),
        (40054002, "later_segment", "bot_muted"),
        (40034105, "later_segment", "proactive_send_not_allowed"),
    ],
)
async def test_qq_delivery_rejection_ends_only_the_current_reply_turn(
    monkeypatch: pytest.MonkeyPatch,
    delivery: SimpleNamespace,
    code: int,
    scenario: str,
    reason: Optional[str],
) -> None:
    # 模拟 QQ HTTP 响应和跨进程调用，保留从适配器到工具历史的实际回执转换。
    adapter = QQOfficialAdapterPlugin()
    adapter._plugin_config_instance = AdapterSettings()
    adapter._set_context(cast(PluginContext, SimpleNamespace(logger=Mock())))
    adapter._ready = True
    api = AsyncMock(return_value=(400, {"code": code, "message": "raw platform detail"}, ""))
    monkeypatch.setattr(adapter, "_api_request", api)
    adapter_partial = scenario in {"partial", "partial_mixed_routes", "partial_conflicting_rejections"}
    partial_delivery = adapter_partial or scenario == "later_segment"
    if partial_delivery:
        api.side_effect = [(200, {"id": "sent"}, ""), api.return_value]
    if adapter_partial:
        # 单个工具分段在 QQ 内部还会按文字、图片拆为多次投递。
        monkeypatch.setattr(adapter, "_upload_media", AsyncMock(return_value="uploaded"))
    elif scenario == "later_segment":
        # 第一段正文已送达，第二段被拒绝，第三段和同批下一个 reply 都不应发送。
        segments = [
            PostProcessedReplyMessage(sequence=MessageSequence([TextComponent(text)]))
            for text in ("第一段", "第二段", "第三段")
        ]
        monkeypatch.setattr(
            BuiltinToolRuntimeContext, "post_process_reply_message_items_async", AsyncMock(return_value=segments)
        )
    if scenario in {"later_segment", "another_route_sent"}:
        monkeypatch.setattr(send_service, "_store_sent_message", AsyncMock())
        monkeypatch.setattr(send_service, "_notify_memory_automation_on_message_sent", AsyncMock())
        monkeypatch.setattr(send_service, "_sync_sent_message_to_maisaka_history", Mock())

    async def invoke_gateway(*, args: Dict[str, Any], **kwargs: object) -> SimpleNamespace:
        if adapter_partial:
            args["message"]["raw_message"].append({"type": "image", "binary_data_base64": "iVBORw0KGgo="})
        response = await adapter.handle_qq_official_gateway(**args)
        return SimpleNamespace(error=None, payload={"success": True, "result": response})

    supervisor = Mock(invoke_message_gateway=invoke_gateway)
    driver = PluginPlatformDriver("qq-test", "qq", supervisor, "qq", supports_send=True, plugin_id="test")
    route = RouteKey(platform="qq", account_id="bot")

    async def send(message: SessionMessage, route_key: RouteKey, **kwargs: object) -> DeliveryBatch:
        if scenario == "no_routes":
            return DeliveryBatch(message.message_id, route_key)
        receipts = [await driver.send_message(message, route_key)]
        if scenario in {"mixed_routes", "partial_mixed_routes"}:
            # 超时路由排在前面时，也要识别后一条路由的部分送达。
            receipts.insert(0, DeliveryReceipt(message.message_id, route_key, DeliveryStatus.FAILED, error="timeout"))
        elif scenario == "another_route_sent":
            receipts.append(
                DeliveryReceipt(message.message_id, route_key, DeliveryStatus.SENT, external_message_id="other")
            )
        elif scenario in {"conflicting_rejections", "partial_conflicting_rejections"}:
            receipts.append(
                DeliveryReceipt(
                    message.message_id,
                    route_key,
                    DeliveryStatus.FAILED,
                    metadata={"failure_reason": "proactive_send_not_allowed"},
                )
            )
            if adapter_partial:
                # 第一条已经明确拒绝，后一条仍要检查是否部分送达。
                receipts.reverse()
        return DeliveryBatch(message.message_id, route_key, receipts)

    runtime = delivery.runtime
    runtime.chat_stream = BotChatSession(session_id="session", platform="qq", group_id="group", account_id="bot")
    monkeypatch.setitem(send_service._chat_manager.sessions, "session", runtime.chat_stream)
    monkeypatch.setattr(send_service, "get_bot_account", lambda *_: "bot")
    transport = Mock(ensure_send_pipeline_ready=AsyncMock(), send_message=send)
    transport.resolve_outbound_route_key.return_value = route
    monkeypatch.setattr(send_service, "get_platform_io_manager", lambda: transport)

    async def hook(name: str, msg: SessionMessage, **kw: Any):
        if name == "send_service.after_send" and scenario == "after_send_error":
            raise RuntimeError("hook failed")
        if name == "send_service.before_send":
            kw["typing"] = False
        return HookDispatchResult(hook_name=name, kwargs=kw), msg

    monkeypatch.setattr(send_service, "_invoke_send_hook", hook)
    delivery.send.side_effect = _send_to_target_with_message
    runtime.expand_message_id_aliases = dict
    runtime.find_source_message_by_id = Mock(return_value=delivery.target)
    runtime.is_action_tool_currently_available = lambda _: True
    runtime._consecutive_wait_count = 3
    runtime._STATE_STOP = "stop"
    runtime._reset_consecutive_wait_count = partial(MaisakaHeartFlowChatting._reset_consecutive_wait_count, runtime)
    runtime._enter_stop_state = partial(MaisakaHeartFlowChatting._enter_stop_state, runtime)
    runtime._end_logical_turn = Mock()
    runtime._end_planner_continuation = Mock()
    runtime._message_turn_scheduler = Mock()
    engine = reasoning_engine.MaisakaReasoningEngine(runtime)
    engine._turn_passive_replyer = False
    engine._active_logical_turn_id = "turn"
    engine._record_tool_execution_effects = AsyncMock()
    engine._emit_planner_progress = AsyncMock()
    runtime._tool_registry = SimpleNamespace(
        invoke=partial(reply.handle_tool, BuiltinToolRuntimeContext(engine, runtime))
    )
    args = {"chat_anlyze": "发言指导"}
    if scenario in {"later_segment", "another_route_sent"}:
        args["after_reply"] = "continue"
    if code == 40054002:
        args["msg_id"] = delivery.target.message_id
    calls = [ToolCall(call_id="first", func_name="reply", args=args)]
    if reason:
        calls.append(ToolCall(call_id="second", func_name="reply", args={"chat_anlyze": "再次发言"}))
    paused, pause, _, _ = await engine._handle_tool_calls(
        calls, "", CycleDetail(cycle_id=1), reasoning_engine.CycleRuntimeState()
    )
    if scenario == "no_routes":
        api.assert_not_awaited()
    else:
        assert api.await_count == (2 if partial_delivery else 1)
    first = runtime._chat_history[0].to_context_item()
    assert isinstance(first, FunctionCallOutputItem)
    if scenario == "another_route_sent":
        assert first.success and not paused
        assert runtime._consecutive_wait_count == 0
        assert runtime._chat_history[0].metadata["sent_message_ids"] == ["other"]
        runtime._message_turn_scheduler.suppress_current_silence_check.assert_not_called()
        return
    assert not first.success
    assert "raw platform detail" not in first.output
    payload = json.loads(first.output)
    assert payload.get("error_code") == reason
    if scenario == "later_segment":
        delivery.generate.assert_awaited_once()
        assert [(r["segment"], r["success"]) for r in payload["send_results"]] == [
            ("第一段", True),
            ("第二段", False),
        ]
        assert runtime._chat_history[0].metadata["sent_message_ids"] == ["sent"]
        assert runtime._chat_history[0].metadata["monitor_detail"]["output_text"] == "第一段"
        assert delivery.generation.text_fragments == payload["reply_segments"] == ["第一段"]
    else:
        assert payload["send_results"][0]["success"] is False
    expected_target = args.get("msg_id") if reason and not partial_delivery else None
    assert runtime._chat_history[0].metadata.get("blocked_reply_target_id") == expected_target
    if partial_delivery:
        assert payload["partial_delivery"] is True
        assert runtime._chat_history[0].metadata["partial_delivery"] is True
        assert "部分内容送达" in payload["guidance"]
    else:
        assert "partial_delivery" not in payload
        assert "partial_delivery" not in runtime._chat_history[0].metadata
    assert runtime._consecutive_wait_count == 3
    if reason:
        assert paused and engine._cycle_end_for_pause_tool(pause).reason == "reply_delivery_blocked"
        runtime._message_turn_scheduler.suppress_current_silence_check.assert_called_once()
        runtime._end_planner_continuation.assert_called_once()
        assert ("禁言" if reason == "bot_muted" else "主动发言") in payload["message"]
        if not partial_delivery:
            assert "本轮不再重试" in payload["guidance"] and "新消息" in payload["guidance"]
        assert [entry.tool_call_id for entry in runtime._chat_history] == ["first", "second"]
        assert "未执行" in runtime._chat_history[1].content
        assert runtime._agent_state == runtime._STATE_STOP
        runtime._end_logical_turn.assert_called_once()
    else:
        assert not paused
        assert "pause_execution" not in runtime._chat_history[0].metadata
        assert "error_code" not in payload
        runtime._message_turn_scheduler.suppress_current_silence_check.assert_not_called()
        runtime._end_logical_turn.assert_not_called()


@pytest.mark.asyncio
async def test_reply_keeps_delivered_segment_when_storage_fails(delivery: SimpleNamespace) -> None:
    delivery.send.return_value.post_delivery_errors = ("storage",)
    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime),
        {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply",
        target_message=delivery.target,
    )
    assert result.success
    assert result.metadata["sent_message_ids"] == ["sent"]
    (receipt,) = result.metadata["send_results"]
    assert receipt["success"] and receipt["post_delivery_errors"] == ["storage"]


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_post_process", [False, True])
async def test_pure_label_reply_text_is_stripped_not_sent(monkeypatch, delivery, skip_post_process):
    """整条回复正文只是自编标签时在源头剥离：不发送、不进断句清理，也不报失败。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包: 傲娇,捂耳]", {
            "skip_post_process": skip_post_process,
            "enable_splitter": True,
            "enable_chinese_typo": False,
        })),
    )

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime),
        {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply",
        target_message=delivery.target,
    )

    delivery.send.assert_not_awaited()
    assert result.success
    assert result.structured_content["reply_text"] == ""
    assert result.structured_content["reply_segments"] == []
    assert result.metadata["send_results"] == []
    assert "表情包标签" in result.content


@pytest.mark.asyncio
async def test_label_line_stripped_before_post_processing(monkeypatch, delivery):
    """多行回复只剥离整行标签，正文行照常走原有后处理与发送流程。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("好呀\n[表情包: 开心]\n哈哈", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime),
        {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply",
        target_message=delivery.target,
    )

    delivery.send.assert_awaited_once()
    assert delivery.send.await_args.kwargs["processed_plain_text"] == "好呀\n哈哈"
    assert result.success
    assert result.structured_content["reply_text"] == "好呀\n哈哈"
    (receipt,) = result.metadata["send_results"]
    assert receipt["success"] and receipt["segment"] == "好呀\n哈哈"


@pytest.mark.asyncio
async def test_pure_label_reply_with_supplement_sends_attachments_only(monkeypatch, delivery):
    """正文全部为标签但带补充附件时，仅发送附件并按成功回执如实说明。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包: 开心]", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )
    image = ImageComponent(binary_hash="image", binary_data=b"image")

    async def supplement_runner():
        plan = reply_supplement.ReplySupplementPlan.model_validate(
            {"parts": [{"type": "pic", "source": "incoming", "index": 0}, {"type": "reply"}]}
        )
        resources = reply_supplement.SupplementResources(
            messages={}, pictures={"incoming": [image]}, allow_at=False, allow_quote=False,
            context_emojis={}, session_id="session",
        )
        return reply_supplement.resolve_supplement(plan, resources, {})

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime), {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply", target_message=delivery.target, supplement_runner=supplement_runner,
    )

    delivery.send.assert_awaited_once()
    sent_sequence = delivery.send.await_args.kwargs["message_sequence"]
    assert [type(component) for component in sent_sequence.components] == [ImageComponent]
    assert result.success
    assert result.structured_content["reply_text"] == "[图片，识别中.....]"


@pytest.mark.asyncio
async def test_label_only_residual_whitespace_is_treated_as_empty(monkeypatch, delivery):
    """剥离标签后只剩空白行时同样按无正文处理，不误报发送失败。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包]\n\n\n[表情包]", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime),
        {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply",
        target_message=delivery.target,
    )

    delivery.send.assert_not_awaited()
    assert result.success
    assert result.structured_content["reply_text"] == ""
    assert "表情包标签" in result.content


@pytest.mark.asyncio
async def test_label_only_reply_with_attachment_free_supplement_returns_strip_receipt(monkeypatch, delivery):
    """纯标签正文搭配只有 reply 占位（无实际附件）的补充器时，仍返回剥离说明的成功回执。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包: 开心]", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )

    async def supplement_runner():
        plan = reply_supplement.ReplySupplementPlan.model_validate({"parts": [{"type": "reply"}]})
        resources = reply_supplement.SupplementResources(
            messages={}, pictures={}, allow_at=False, allow_quote=False,
            context_emojis={}, session_id="session",
        )
        return reply_supplement.resolve_supplement(plan, resources, {})

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime), {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply", target_message=delivery.target, supplement_runner=supplement_runner,
    )

    delivery.send.assert_not_awaited()
    assert result.success
    assert result.structured_content["reply_text"] == ""
    assert "表情包标签" in result.content


@pytest.mark.asyncio
async def test_label_only_mentions_merge_into_first_attachment(monkeypatch, delivery):
    """纯标签正文的 @ 前缀并入首个附件消息；无媒体附件时不单独发送 @ 消息。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包: 开心]", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )
    image = ImageComponent(binary_hash="image", binary_data=b"image")

    async def fake_resolve(self, attachments):
        del attachments
        return ResolvedReplyAttachments(
            mentions=[AtComponent(target_user_id="user-1")],
            images=[image],
            emoji=None,
        )

    monkeypatch.setattr(BuiltinToolRuntimeContext, "resolve_reply_attachments", fake_resolve)

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime),
        {"chat_anlyze": "发言指导", "msg_id": "incoming", "attach_at": {"user_id": "user-1"}, "attach_pic": {}},
        call_id="reply",
        target_message=delivery.target,
    )

    delivery.send.assert_awaited_once()
    sent_components = delivery.send.await_args.kwargs["message_sequence"].components
    assert [type(component) for component in sent_components] == [AtComponent, TextComponent, ImageComponent]
    assert result.success


@pytest.mark.asyncio
async def test_label_only_mentions_without_media_returns_strip_receipt(monkeypatch, delivery):
    """纯标签正文仅含 @（无媒体附件）时，不发送空 @ 且返回剥离说明的成功回执。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包: 开心]", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )

    async def fake_resolve(self, attachments):
        del attachments
        return ResolvedReplyAttachments(
            mentions=[AtComponent(target_user_id="user-1")],
            images=[],
            emoji=None,
        )

    monkeypatch.setattr(BuiltinToolRuntimeContext, "resolve_reply_attachments", fake_resolve)

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime),
        {"chat_anlyze": "发言指导", "msg_id": "incoming", "attach_at": {"user_id": "user-1"}},
        call_id="reply",
        target_message=delivery.target,
    )

    delivery.send.assert_not_awaited()
    assert result.success
    assert result.structured_content["reply_text"] == ""
    assert "表情包标签" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_at", [None, 1, 2])
async def test_label_only_attachment_delivery_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch, delivery: SimpleNamespace, blocked_at: Optional[int]
) -> None:
    """纯附件被明确拒绝时停止后续发送，普通附件失败只报告投递结果。"""
    monkeypatch.setattr(
        reply, "_invoke_before_post_process_hook",
        AsyncMock(return_value=("[表情包: 开心]", {
            "skip_post_process": True,
            "enable_splitter": False,
            "enable_chinese_typo": False,
        })),
    )
    first_image = ImageComponent(binary_hash="image-1", binary_data=b"image-1")
    second_image = ImageComponent(binary_hash="image-2", binary_data=b"image-2")

    async def supplement_runner():
        plan = reply_supplement.ReplySupplementPlan.model_validate(
            {"parts": [
                {"type": "pic", "source": "incoming", "index": 0},
                {"type": "pic", "source": "incoming", "index": 1},
                {"type": "reply"},
            ]}
        )
        resources = reply_supplement.SupplementResources(
            messages={}, pictures={"incoming": [first_image, second_image]}, allow_at=False, allow_quote=False,
            context_emojis={}, session_id="session",
        )
        return reply_supplement.resolve_supplement(plan, resources, {})

    async def send_attachment(
        *, on_delivery_failure: Optional[Callable[[DeliveryBatch], None]], **kwargs: object
    ) -> Optional[SessionMessage]:
        if delivery.send.await_count == blocked_at:
            route = RouteKey(platform="qq", account_id="bot")
            receipt = DeliveryReceipt("image", route, DeliveryStatus.FAILED, metadata={"failure_reason": "bot_muted"})
            if on_delivery_failure is not None:
                on_delivery_failure(DeliveryBatch("image", route, [receipt]))
            return None
        return _sent_message("first") if delivery.send.await_count == 1 else None

    delivery.send.side_effect = send_attachment

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime), {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply", target_message=delivery.target, supplement_runner=supplement_runner,
    )

    assert delivery.send.await_count == (blocked_at or 2)
    assert not result.success
    assert result.metadata.get("partial_delivery", False) is (blocked_at != 1)
    assert result.metadata.get("pause_execution", False) is (blocked_at is not None)
    if blocked_at is not None:
        assert result.structured_content["error_code"] == "bot_muted"


@pytest.mark.asyncio
async def test_supplemental_voice_synthesis_failure_sends_text(monkeypatch, delivery):
    monkeypatch.setattr(reply, "voice_attachment_schema", lambda _: {"enum": ["voice_only"]})
    monkeypatch.setattr(reply, "attach_reply_voice", AsyncMock(side_effect=OSError("TTS failed")))

    async def supplement_runner():
        plan = reply_supplement.ReplySupplementPlan.model_validate({
            "attach_voice": "voice_only", "parts": [{"type": "reply"}],
        })
        resources = reply_supplement.SupplementResources(
            messages={}, pictures={}, allow_at=False, allow_quote=False, context_emojis={}, session_id="session",
        )
        return reply_supplement.resolve_supplement(plan, resources, {})

    result = await reply.execute_reply(
        BuiltinToolRuntimeContext(Mock(), delivery.runtime), {"chat_anlyze": "发言指导", "msg_id": "incoming"},
        call_id="reply", target_message=delivery.target, supplement_runner=supplement_runner,
    )
    delivery.send.assert_awaited_once()
    assert delivery.send.await_args.kwargs["processed_plain_text"] == "正文"
    assert result.success and result.metadata["reply_supplement"]["failed_items"] == ["语音附件"]
