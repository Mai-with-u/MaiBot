from typing import Any, Dict, List, cast

import pytest

from src.chat.message_receive import bot as bot_module


def _build_bot_stub(monkeypatch: pytest.MonkeyPatch) -> tuple[bot_module.ChatBot, List[Any], List[str]]:
    bot = bot_module.ChatBot.__new__(bot_module.ChatBot)
    received: List[Any] = []
    errors: List[str] = []

    async def fake_ensure_started() -> None:
        return None

    async def fake_receive_message(message: Any) -> None:
        received.append(message)

    monkeypatch.setattr(bot, "_ensure_started", fake_ensure_started)
    monkeypatch.setattr(bot, "receive_message", fake_receive_message)
    monkeypatch.setattr(bot_module.logger, "error", lambda msg, *args, **kwargs: errors.append(str(msg)))
    return bot, received, errors


@pytest.mark.asyncio
async def test_message_process_logs_error_when_message_info_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    bot, received, errors = _build_bot_stub(monkeypatch)

    await bot.message_process({"type": "heartbeat", "payload": {"ok": True}})

    assert received == []
    assert len(errors) == 1
    assert "message_info" in errors[0]
    assert "heartbeat" in errors[0] or "payload" in errors[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_payload",
    [
        {"message_info": "invalid", "extra": 1},
        ["not-a-dict"],
    ],
)
async def test_message_process_rejects_non_dict_payload_or_message_info(
    monkeypatch: pytest.MonkeyPatch,
    bad_payload: Any,
) -> None:
    bot, received, errors = _build_bot_stub(monkeypatch)

    await bot.message_process(cast(Dict[str, Any], bad_payload))

    assert received == []
    assert len(errors) == 1
    assert "预处理消息失败" in errors[0]


@pytest.mark.asyncio
async def test_message_process_normalizes_numeric_ids_and_forwards_valid_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, received, errors = _build_bot_stub(monkeypatch)
    payload: Dict[str, Any] = {
        "message_info": {
            "platform": "qq",
            "message_id": "msg-1",
            "time": 1700000000.0,
            "user_info": {
                "platform": "qq",
                "user_id": 12345,
                "user_nickname": "Tester",
            },
            "group_info": {
                "platform": "qq",
                "group_id": 67890,
                "group_name": "Test Group",
            },
        },
        "message_segment": {"type": "text", "data": "hello"},
    }

    await bot.message_process(payload)

    assert errors == []
    assert len(received) == 1
    assert payload["message_info"]["user_info"]["user_id"] == "12345"
    assert payload["message_info"]["group_info"]["group_id"] == "67890"
    assert received[0].message_info.user_info.user_id == "12345"
    assert received[0].message_info.group_info.group_id == "67890"
