"""出站链路剥离模型自编的整段表情包标签文本（#2186）。"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any, List, Tuple
from unittest.mock import AsyncMock, Mock

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import (
    AtComponent,
    EmojiComponent,
    MessageSequence,
    StandardMessageComponents,
    TextComponent,
)
from src.platform_io import DeliveryBatch, DeliveryReceipt, DeliveryStatus, RouteKey
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult
from src.services import send_service


def _build_message(components: List[StandardMessageComponents], processed_plain_text: str = "") -> SessionMessage:
    message = SessionMessage(message_id="msg-strip", timestamp=datetime(2026, 1, 1), platform="test")
    message.raw_message = MessageSequence(components)
    message.processed_plain_text = processed_plain_text
    return message


@pytest.mark.parametrize(
    "label_text",
    [
        "[表情包: 傲娇,捂耳]",
        "[表情包]",
        "[表情包:]",
        "[表情包: 开心]",
        "  [表情包: 开心]  ",
    ],
)
def test_full_label_text_segment_is_stripped_and_message_dropped(label_text: str) -> None:
    """整段文本恰好是表情包标签时剥离该段，且整条消息不再发送。"""
    message = _build_message([TextComponent(label_text)], processed_plain_text=label_text.strip())

    assert send_service._strip_model_emoji_label_text(message) is False
    assert message.raw_message.components == []
    assert message.processed_plain_text == ""


@pytest.mark.parametrize(
    "text",
    [
        "好呀[表情包: 开心]",
        "[表情包: 开心]好呀",
        "[表情包3: 带编号的描述]",
        "[图片: 猫]",
        "今天天气不错",
        "(≧▽≦)",
    ],
)
def test_partial_or_normal_text_is_kept_untouched(text: str) -> None:
    """部分包含标签的长文本、普通文本与颜文字都原样保留。"""
    message = _build_message([TextComponent(text)], processed_plain_text=text)

    assert send_service._strip_model_emoji_label_text(message) is True
    assert [component.text for component in message.raw_message.components if isinstance(component, TextComponent)] == [
        text
    ]
    assert message.processed_plain_text == text


def test_only_full_label_segments_are_dropped_in_mixed_sequence() -> None:
    """文本段与其它组件并存时，只剥离整段为标签的文本段。"""
    message = _build_message(
        [
            TextComponent("好呀"),
            TextComponent("[表情包: 开心]"),
            AtComponent(target_user_id="user-1"),
        ],
        processed_plain_text="好呀 [表情包: 开心] @user-1",
    )

    assert send_service._strip_model_emoji_label_text(message) is True
    assert [component.text for component in message.raw_message.components if isinstance(component, TextComponent)] == [
        "好呀"
    ]
    assert any(isinstance(component, AtComponent) for component in message.raw_message.components)
    assert message.processed_plain_text == "好呀 @user-1"


def test_flags_are_recomputed_after_label_text_stripping() -> None:
    """剥离改变组件构成后，出站标记按剩余组件重算。"""
    emoji_component = EmojiComponent(binary_hash="emoji-hash", content="[表情包: 开心]", binary_data=b"emoji-bytes")
    message = _build_message(
        [TextComponent("[表情包: 假标签]"), emoji_component],
        processed_plain_text="[表情包: 假标签] [表情包: 开心]",
    )
    assert message.is_emoji is False

    assert send_service._strip_model_emoji_label_text(message) is True
    assert message.raw_message.components == [emoji_component]
    assert message.is_emoji is True
    # 表情组件自身的 content 是真实表情的渲染格式，不能被误伤。
    assert message.processed_plain_text == "[表情包: 开心]"


def _prepare_send_environment(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """搭建可完整走通出站链的测试环境，返回各观察点 mock。"""
    session = BotChatSession(session_id="chat-strip", platform="test", group_id="group", account_id="bot")
    monkeypatch.setitem(send_service._chat_manager.sessions, session.session_id, session)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)

    async def hook(name: str, message: SessionMessage, **kwargs: Any) -> Tuple[HookDispatchResult, SessionMessage]:
        return HookDispatchResult(hook_name=name, kwargs=kwargs), message

    route = RouteKey(platform="test")
    receipt = DeliveryReceipt("host", route, DeliveryStatus.SENT, external_message_id="platform-id")
    transport = Mock()
    transport.ensure_send_pipeline_ready = AsyncMock()
    transport.resolve_outbound_route_key.return_value = route
    transport.send_message = AsyncMock(return_value=DeliveryBatch("host", route, [receipt]))
    store = AsyncMock()
    history = Mock()
    log = Mock()
    monkeypatch.setattr(send_service, "get_platform_io_manager", lambda: transport)
    monkeypatch.setattr(send_service, "_invoke_send_hook", hook)
    monkeypatch.setattr(send_service, "_store_sent_message", store)
    monkeypatch.setattr(send_service, "_notify_memory_automation_on_message_sent", AsyncMock())
    monkeypatch.setattr(send_service, "_dispatch_adapter_callbacks", AsyncMock())
    monkeypatch.setattr(send_service, "_sync_sent_message_to_maisaka_history", history)
    monkeypatch.setattr(send_service, "logger", log)
    return SimpleNamespace(transport=transport, store=store, history=history, log=log)


@pytest.mark.asyncio
@pytest.mark.parametrize("label_text", ["[表情包: 傲娇,捂耳]", "[表情包]"])
async def test_pure_label_reply_text_is_not_delivered(monkeypatch: pytest.MonkeyPatch, label_text: str) -> None:
    """整条回复正文只是自编标签时不产生该文本消息，也不入库、不写历史。"""
    env = _prepare_send_environment(monkeypatch)

    sent = await send_service.text_to_stream_with_message(label_text, "chat-strip")

    assert sent is None
    env.transport.send_message.assert_not_awaited()
    env.store.assert_not_awaited()
    env.history.assert_not_called()
    info_messages = [str(call.args[0]) for call in env.log.info.call_args_list if call.args]
    assert any("剥离模型自编的表情包标签" in text for text in info_messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["好呀[表情包: 开心]", "[表情包: 开心]好呀", "今天天气不错", "(≧▽≦)"],
)
async def test_partial_label_text_is_delivered_untouched(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """部分包含标签的文本按原文送达。"""
    env = _prepare_send_environment(monkeypatch)

    sent = await send_service.text_to_stream_with_message(text, "chat-strip")

    assert sent is not None
    env.transport.send_message.assert_awaited_once()
    delivered = env.transport.send_message.await_args.args[0]
    assert [
        component.text for component in delivered.raw_message.components if isinstance(component, TextComponent)
    ] == [text]
    assert delivered.processed_plain_text == text
    env.store.assert_awaited_once()


@pytest.mark.asyncio
async def test_mixed_sequence_delivery_and_history_share_stripped_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """混合序列只剥标签段，且入库与历史写入的是与实际发送一致的剥离后内容。"""
    env = _prepare_send_environment(monkeypatch)

    sent = await send_service.custom_reply_set_to_stream_with_message(
        MessageSequence([TextComponent("好呀"), TextComponent("[表情包: 开心]")]),
        "chat-strip",
        sync_to_maisaka_history=True,
    )

    assert sent is not None
    delivered = env.transport.send_message.await_args.args[0]
    assert [
        component.text for component in delivered.raw_message.components if isinstance(component, TextComponent)
    ] == ["好呀"]
    assert delivered.processed_plain_text == "好呀"
    env.store.assert_awaited_once()
    assert env.store.await_args.args[0] is delivered
    env.history.assert_called_once()
    assert env.history.call_args.args[0] is delivered
