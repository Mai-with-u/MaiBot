from datetime import datetime
from io import BytesIO
from unittest.mock import Mock

from PIL import Image

import json

import pytest

from src.common.data_models.message_component_data_model import ImageComponent, MessageSequence, TextComponent
from src.llm_models.payload_content.context_item import get_item_text
from src.maisaka.context.image_attachment import resolve_context_image
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import InternalContextMessage, LLMContextMessage, ToolResultMediaMessage
from src.maisaka.context.post_processor import process_chat_history_after_cycle
from src.maisaka.runtime import MaisakaHeartFlowChatting


def runtime():
    chat = object.__new__(MaisakaHeartFlowChatting)
    chat._running = True
    chat._chat_history = []
    chat._ensure_background_tasks_running = Mock()
    chat._arm_forced_turn_state = Mock()
    chat._queue_proactive_turn = Mock()
    chat._build_proactive_trigger_message = Mock()
    return chat


def _history_message(chat: MaisakaHeartFlowChatting) -> InternalContextMessage:
    message = chat._chat_history[0]
    if not isinstance(message, InternalContextMessage):
        raise AssertionError(f"期望内部上下文，实际是 {type(message).__name__}")
    return message


def _item_text(message: LLMContextMessage, enable_visual_message: bool = True) -> str:
    if not isinstance(message, InternalContextMessage):
        raise AssertionError(f"期望内部上下文，实际是 {type(message).__name__}")
    item = message.to_context_item(enable_visual_message=enable_visual_message)
    if item is None:
        raise AssertionError("上下文条目不存在")
    return get_item_text(item)


def picture(color):
    output = BytesIO()
    Image.new("RGB", (2, 2), color).save(output, format="PNG")
    return ImageComponent(binary_hash="", binary_data=output.getvalue())


@pytest.mark.parametrize("source_kind", ["desktop_pet_proactive_wake", "desktop_pet_todo", "agent_relay"])
def test_only_periodic_wake_prompt_expires_after_current_cycle(source_kind: str) -> None:
    chat = runtime()
    chat.enqueue_internal_task(source_kind=source_kind, text="你被唤醒了。", reason="内部任务")
    message = _history_message(chat)

    # 模型请求前的整理不能提前移除本轮提示。
    prepared = process_chat_history_after_cycle(
        chat._chat_history, max_context_size=100, consume_references=False,
    )
    assert prepared.history == [message]
    assert _item_text(message) == "你被唤醒了。"

    finished = process_chat_history_after_cycle(prepared.history, max_context_size=100)
    assert finished.history == ([] if source_kind == "desktop_pet_proactive_wake" else [message])
    assert finished.removed_messages == []  # 唤醒提示不进入长期摘要。


@pytest.mark.asyncio
@pytest.mark.parametrize("visual", [True, False])
async def test_relay_image_references_resolve_the_exact_original_images(visual):
    chat = runtime()
    images = [picture("red"), picture("blue")]
    receipt = MaisakaHeartFlowChatting.enqueue_internal_task(
        chat, source_kind="agent_relay", text="画好了", reason="Agent 传话", images=images,
    )
    message = _history_message(chat)
    text = _item_text(message, enable_visual_message=visual)
    # 从模型实际收到的文本中读取附件参数，再通过正常附件解析入口取图。
    references = json.JSONDecoder().raw_decode(text.split("attach_pic=", 1)[1])[0]
    assert len(references) == 2
    assert references[0]["msg_id"] == to_display_message_id(receipt["task_id"])
    for reference, expected in zip(references, images, strict=True):
        actual = await resolve_context_image(chat, reference["msg_id"], reference["index"])
        assert actual.binary_data == expected.binary_data
    with pytest.raises(ValueError, match="图片序号超出范围"):
        await resolve_context_image(chat, references[0]["msg_id"], 2)


@pytest.mark.asyncio
async def test_svg_relay_is_text_and_fabricated_media_index_is_reported_verbatim():
    chat = runtime()
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"></svg>'
    receipt = MaisakaHeartFlowChatting.enqueue_internal_task(
        chat, source_kind="agent_relay", text=svg, reason="Agent 传话",
    )
    message = _history_message(chat)
    assert _item_text(message) == svg
    assert not any(isinstance(component, ImageComponent) for component in message.raw_message.components)
    source = "tool_result:bba463584adb453aac2ed7898a1564ae:1"
    with pytest.raises(ValueError) as error:
        await resolve_context_image(chat, source)
    assert source in str(error.value)
    assert "没有找到工具媒体" in str(error.value)
    assert "mhglskb" not in str(error.value)
    with pytest.raises(ValueError, match="该消息共有 0 张图片"):
        await resolve_context_image(chat, to_display_message_id(receipt["task_id"]))


@pytest.mark.asyncio
async def test_actual_tool_media_index_still_resolves():
    chat = runtime()
    image = picture("green")
    source = "tool_result:call_test:1"
    chat._chat_history.append(ToolResultMediaMessage(
        raw_message=MessageSequence([TextComponent("工具图片"), image]),
        visible_text="工具图片", timestamp=datetime.now(), message_id=source, tool_call_id="call_test",
    ))
    resolved = await resolve_context_image(chat, source)
    assert resolved.binary_data == image.binary_data


@pytest.mark.asyncio
async def test_failed_and_cancelled_vlm_cleanup_wakes_waiters_and_avoids_stale_wait(monkeypatch):
    import asyncio
    import time
    from src.chat.image_system import image_manager as image_manager_module
    from src.maisaka.visual import chat_history_refresher as refresher

    manager = image_manager_module.ImageManager()
    monkeypatch.setattr(image_manager_module, "image_manager", manager)
    monkeypatch.setattr(refresher.config_manager, "is_vlm_task_configured", lambda: True)

    image_hash = "failed-vlm-hash"
    refresher._PLANNER_PENDING_IMAGE_HASHES.discard(image_hash)

    # 无活跃识图任务时，即使 DB 标记未处理也必须直接判定非 pending，避免每轮空等 32s。
    component = ImageComponent(binary_hash=image_hash, binary_data=b"abc")
    view = refresher._ImageRecordView(description="", vlm_processed=False, no_file_flag=False)
    assert refresher._image_is_pending(component, view) is False

    # 有活跃后台任务时判定为 pending，任务异常失败与取消后都必须在 finally 清理并唤醒等待者。
    async def fail_job() -> str:
        raise RuntimeError("vlm failed")

    failed_task = asyncio.create_task(fail_job())
    manager._pending_description_tasks[image_hash] = failed_task
    refresher._PLANNER_PENDING_IMAGE_HASHES.add(image_hash)
    wake_event = asyncio.Event()
    refresher.subscribe_image_recognition_wake(wake_event)
    try:
        assert refresher._image_is_pending(component, view) is True
        try:
            await failed_task
        except RuntimeError:
            pass
        manager._finalize_description_build(image_hash, failed_task)
        assert manager.is_description_task_active(image_hash) is False
        assert image_hash not in refresher._PLANNER_PENDING_IMAGE_HASHES
        assert wake_event.is_set() is True
    finally:
        refresher.unsubscribe_image_recognition_wake(wake_event)

    # 取消同样应在 finally 中唤醒并清除。
    async def hang_job() -> str:
        await asyncio.sleep(10)
        return ""

    cancelled_task = asyncio.create_task(hang_job())
    cancelled_hash = "cancelled-vlm-hash"
    manager._pending_description_tasks[cancelled_hash] = cancelled_task
    refresher._PLANNER_PENDING_IMAGE_HASHES.add(cancelled_hash)
    wake_event_2 = asyncio.Event()
    refresher.subscribe_image_recognition_wake(wake_event_2)
    try:
        cancelled_task.cancel()
        try:
            await cancelled_task
        except asyncio.CancelledError:
            pass
        manager._finalize_description_build(cancelled_hash, cancelled_task)
        assert manager.is_description_task_active(cancelled_hash) is False
        assert cancelled_hash not in refresher._PLANNER_PENDING_IMAGE_HASHES
        assert wake_event_2.is_set() is True
    finally:
        refresher.unsubscribe_image_recognition_wake(wake_event_2)

    # 失败后刷新器不会空等超时预算。
    monkeypatch.setattr(refresher, "_load_image_record_views", lambda hashes, _t: {image_hash: view})
    started = time.monotonic()
    await refresher.refresh_and_wait_visual_placeholders(
        get_history=lambda: [
            InternalContextMessage(
                raw_message=MessageSequence([component]),
                visible_text="",
                timestamp=datetime.now(),
            )
        ],
        refresh_once=lambda: asyncio.sleep(0, result=0),
        wait_seconds=5.0,
    )
    assert time.monotonic() - started < 1.0
