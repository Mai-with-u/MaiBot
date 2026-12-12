from asyncio import CancelledError
from datetime import datetime
from typing import Any, Dict, Tuple
from unittest.mock import AsyncMock, Mock

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.platform_io import DeliveryBatch, DeliveryReceipt, DeliveryStatus, RouteKey
from src.plugin_runtime.capabilities.core import RuntimeCoreCapabilityMixin
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult
from src.services import send_service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler_name", "capability", "args", "send_function"),
    [
        ("_cap_send_text", "send.text", {"text": "你好", "stream_id": "chat-1"}, "text_to_stream_with_message"),
        (
            "_cap_send_emoji",
            "send.emoji",
            {"emoji_base64": "ZW1vamk=", "stream_id": "chat-1"},
            "emoji_to_stream_with_message",
        ),
        (
            "_cap_send_image",
            "send.image",
            {"image_base64": "aW1hZ2U=", "stream_id": "chat-1"},
            "image_to_stream_with_message",
        ),
        (
            "_cap_send_hybrid",
            "send.hybrid",
            {"segments": [{"type": "text", "content": "你好"}], "stream_id": "chat-1"},
            "custom_reply_set_to_stream_with_message",
        ),
        (
            "_cap_send_forward",
            "send.forward",
            {
                "messages": [{"segments": [{"type": "text", "content": "你好"}]}],
                "stream_id": "chat-1",
            },
            "custom_reply_set_to_stream_with_message",
        ),
        (
            "_cap_send_command",
            "send.command",
            {"command": "ping", "stream_id": "chat-1"},
            "custom_to_stream_with_message",
        ),
        (
            "_cap_send_custom",
            "send.custom",
            {"message_type": "notice", "content": {"value": 1}, "stream_id": "chat-1"},
            "custom_to_stream_with_message",
        ),
    ],
)
async def test_send_capability_optionally_returns_final_message_id(
    monkeypatch: pytest.MonkeyPatch,
    handler_name: str,
    capability: str,
    args: Dict[str, object],
    send_function: str,
) -> None:
    sent_message = SessionMessage(message_id="platform-message-1", timestamp=datetime.now(), platform="test")
    sent_message.platform_message_id = "platform-message-1"
    send_mock = AsyncMock(return_value=sent_message)
    monkeypatch.setattr(send_service, send_function, send_mock)
    manager = RuntimeCoreCapabilityMixin()
    handler = getattr(manager, handler_name)

    assert await handler("demo.plugin", capability, dict(args)) == {"success": True}
    assert await handler("demo.plugin", capability, {**args, "return_details": True}) == {
        "success": True,
        "sent": True,
        "message_id": "platform-message-1",
    }


@pytest.mark.asyncio
async def test_send_capability_detailed_failure_has_no_message_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(send_service, "text_to_stream_with_message", AsyncMock(return_value=None))
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_send_text(
        "demo.plugin",
        "send.text",
        {"text": "你好", "stream_id": "chat-1", "return_details": True},
    )

    assert result == {"success": False, "sent": False, "message_id": None}


@pytest.mark.asyncio
async def test_send_capability_does_not_return_internal_temporary_id(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_message = SessionMessage(message_id="host-temporary-id", timestamp=datetime.now(), platform="test")
    monkeypatch.setattr(send_service, "text_to_stream_with_message", AsyncMock(return_value=sent_message))
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_send_text(
        "demo.plugin",
        "send.text",
        {"text": "你好", "stream_id": "chat-1", "return_details": True},
    )

    assert result == {"success": True, "sent": True, "message_id": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["storage", "after_send", "adapter_callbacks", "history", "transport", "cancel"])
async def test_send_reports_post_delivery_failure_without_losing_receipt(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from src.common.message_server import api as message_server_api

    session = BotChatSession(session_id="chat-1", platform="test", group_id="group", account_id="bot")
    monkeypatch.setitem(send_service._chat_manager.sessions, session.session_id, session)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)
    route = RouteKey(platform="test")
    receipt = DeliveryReceipt("host", route, DeliveryStatus.SENT, external_message_id="platform-id")
    payload = {"content": {"type": "echo", "echo": "host", "actual_id": "platform-id"}}
    receipt.metadata["adapter_callbacks"] = [{"name": "message_id_echo", "payload": payload}]
    echo = AsyncMock()
    if failure == "adapter_callbacks":
        echo.side_effect = RuntimeError("callback failed")
    observer = Mock()
    monkeypatch.setattr(
        message_server_api, "global_api", Mock(custom_message_handlers={"message_id_echo": [observer, echo]})
    )
    transport = Mock()
    transport.ensure_send_pipeline_ready = AsyncMock()
    transport.resolve_outbound_route_key.return_value = route
    transport.send_message = AsyncMock(return_value=DeliveryBatch("host", route, [receipt]))
    if failure == "transport":
        transport.send_message.side_effect = OSError("transport failed")
    monkeypatch.setattr(send_service, "get_platform_io_manager", lambda: transport)

    async def hook(name: str, message: SessionMessage, **kwargs: Any) -> Tuple[HookDispatchResult, SessionMessage]:
        if name == "send_service.after_send" and failure == "after_send":
            raise RuntimeError("hook failed")
        return HookDispatchResult(hook_name=name, kwargs=kwargs), message

    store = AsyncMock()
    if failure == "storage":
        store.side_effect = OSError("private database error")
    elif failure == "cancel":
        store.side_effect = CancelledError()
    history = Mock()
    if failure == "history":
        history.side_effect = RuntimeError("history failed")
    log = Mock()
    monkeypatch.setattr(send_service, "_invoke_send_hook", hook)
    monkeypatch.setattr(send_service, "_store_sent_message", store)
    monkeypatch.setattr(send_service, "_notify_memory_automation_on_message_sent", AsyncMock())
    monkeypatch.setattr(send_service, "_sync_sent_message_to_maisaka_history", history)
    monkeypatch.setattr(send_service, "logger", log)
    send = RuntimeCoreCapabilityMixin()._cap_send_text(
        "demo.plugin",
        "send.text",
        {"text": "你好", "stream_id": "chat-1", "return_details": True, "sync_to_maisaka_history": True},
    )
    if failure == "cancel":
        with pytest.raises(CancelledError):
            await send
        return
    result = await send
    transport.send_message.assert_awaited_once()
    if failure == "transport":
        assert result == {"success": False, "sent": False, "message_id": None}
        store.assert_not_awaited()
        echo.assert_not_awaited()
        history.assert_not_called()
        return
    observer.assert_called_once_with(payload)
    echo.assert_awaited_once_with(payload)
    assert result == {
        "success": True,
        "sent": True,
        "message_id": "platform-id",
        "post_delivery_errors": [failure],
    }
    store.assert_awaited_once()
    history.assert_called_once()
    assert history.call_args.args[0].message_id == "platform-id"
    log.exception.assert_called_once()
    assert failure in log.exception.call_args.args[0]
