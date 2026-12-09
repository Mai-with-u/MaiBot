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
