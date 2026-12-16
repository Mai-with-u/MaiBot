from base64 import b64encode
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.webui.routers.chat import service
from src.webui.routers.chat.service import ChatConnectionManager, create_message_data, normalize_chat_images
from src.webui.routers.websocket import unified as unified_ws


PNG_BASE64 = b64encode(b"\x89PNG\r\n\x1a\nimage-bytes").decode("ascii")


def test_normalize_chat_images_accepts_base64_and_data_url() -> None:
    images = normalize_chat_images(
        [
            {
                "name": "base64.png",
                "mime_type": "image/png",
                "base64": PNG_BASE64,
            },
            {
                "name": "data-url.webp",
                "mimeType": "image/webp",
                "dataUrl": f"data:image/webp;base64,{PNG_BASE64}",
            },
        ]
    )

    assert images == [
        {
            "name": "base64.png",
            "mime_type": "image/png",
            "base64": PNG_BASE64,
        },
        {
            "name": "data-url.webp",
            "mime_type": "image/webp",
            "base64": PNG_BASE64,
        },
    ]


@pytest.mark.parametrize(
    "images",
    [
        [{"base64": PNG_BASE64}, {"mime_type": "text/plain", "base64": PNG_BASE64}],
        [{"base64": "not-base64"}],
        [{"base64": PNG_BASE64}] * 9,
    ],
)
def test_normalize_chat_images_rejects_invalid_payloads_and_limits_count(images) -> None:
    with pytest.raises(ValueError):
        normalize_chat_images(images)


def test_create_message_data_preserves_text_and_image_segments() -> None:
    message_data = create_message_data(
        content="看看这张图",
        user_id="webui_user_alice",
        user_name="Alice",
        images=[
            {
                "name": "cat.png",
                "mime_type": "image/png",
                "base64": PNG_BASE64,
            }
        ],
    )

    assert message_data["processed_plain_text"] == "看看这张图\n[图片]"
    assert message_data["message_segment"] == {
        "type": "seglist",
        "data": [
            {
                "type": "text",
                "data": "看看这张图",
            },
            {
                "type": "image",
                "data": PNG_BASE64,
            },
        ],
    }


@pytest.mark.asyncio
async def test_chat_websocket_send_accepts_image_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = Mock()
    manager.get_chat_session_id.return_value = "internal-session-1"
    manager.send_response = AsyncMock()
    chats = ChatConnectionManager()
    sender = AsyncMock()
    await chats.connect(
        session_id="internal-session-1", connection_id="connection-1", client_session_id="tab-1",
        user_id="owner", user_name="Alice", virtual_config=None, client_info=None, sender=sender,
    )
    monkeypatch.setattr(unified_ws, "chat_manager", chats)
    monkeypatch.setattr(unified_ws, "websocket_manager", manager)
    monkeypatch.setattr(unified_ws, "_background_tasks", set())
    monkeypatch.setattr(service, "chat_manager", chats)
    monkeypatch.setattr(service, "get_internal_chat_user_name", lambda: "Alice")
    process = AsyncMock()
    monkeypatch.setattr(service.chat_bot, "message_process", process)

    for field, bad_media in (("files", [{}]), ("images", [{"base64": "not-base64"}])):
        await unified_ws._handle_chat_message_send(
            "connection-1", {"id": "bad", "session": "tab-1", "data": {"content": "带附件", field: bad_media}}
        )
        manager.send_response.assert_awaited_once()
        assert manager.send_response.await_args.kwargs["request_id"] == "bad"
        assert not manager.send_response.await_args.kwargs["ok"]
        assert manager.send_response.await_args.kwargs["error"]["code"] == "message_rejected"
        assert not unified_ws._background_tasks
        sender.assert_not_awaited()
        manager.send_response.reset_mock()

    image = {"name": "cat.png", "mime_type": "image/png", "base64": PNG_BASE64}
    await unified_ws._handle_chat_message_send(
        "connection-1",
        {"id": "request-1", "session": "tab-1", "data": {"content": "带图消息", "images": [image]}},
    )
    manager.send_response.assert_awaited_once_with(
        "connection-1", request_id="request-1", ok=True, data={"accepted": True, "session": "tab-1"}
    )
    await asyncio.gather(*unified_ws._background_tasks)
    process.assert_awaited_once()
    delivered = process.await_args_list[0].args[0]
    assert delivered["processed_plain_text"] == "带图消息\n[图片]"
    echoes = [call.args[0] for call in sender.await_args_list if call.args[0]["type"] == "user_message"]
    assert len(echoes) == 1
    assert echoes[0]["images"] == [image]
    assert echoes[0]["sender"]["name"] == "Alice"
    assert echoes[0]["message_id"] == delivered["message_info"]["message_id"]
