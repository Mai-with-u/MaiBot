"""按条数读取的回复历史应在相邻轮次复用开头，同时以数据库为准。"""

from datetime import datetime
from typing import List
from unittest.mock import Mock

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.chat.replyer.maisaka_generator import MaisakaReplyGenerator
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.config.config import global_config
from src.llm_models.payload_content.context_item import get_item_text
from src.maisaka.context.clear_context import mark_clear_context_command
from src.maisaka.context.messages import LLMContextMessage, ReferenceMessage, SessionBackedMessage
from src.maisaka.reasoning_engine import MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting


def _message(index: int) -> SessionMessage:
    message = SessionMessage(message_id=str(index), timestamp=datetime(2026, 1, 1), platform="test")
    message.session_id = "chat"
    message.message_info = MessageInfo(UserInfo("u", "小明"))
    message.raw_message = MessageSequence([TextComponent(f"消息#{index}。")])
    return message


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> List[SessionMessage]:
    messages: List[SessionMessage] = []

    def find(*, session_id: str, limit: int, limit_mode: str) -> List[SessionMessage]:
        assert session_id == "chat" and limit_mode == "latest"
        return messages[-limit:]

    monkeypatch.setattr("src.maisaka.runtime.find_messages", find)
    monkeypatch.setattr("src.maisaka.runtime.is_bot_self", lambda *_: False)
    monkeypatch.setattr(global_config.chat, "use_token_limit", False)
    monkeypatch.setattr(global_config.chat, "private_use_token_limit", False)
    monkeypatch.setattr(global_config.chat, "max_context_size", 50)
    monkeypatch.setattr(global_config.chat, "max_private_context_size", 75)
    return messages


def _runtime(group: bool = True) -> MaisakaHeartFlowChatting:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = "chat"
    runtime.chat_stream = BotChatSession(
        "chat", "test", group_id="g" if group else None, user_id=None if group else "u"
    )
    runtime._reasoning_engine = MaisakaReasoningEngine(runtime)
    runtime._reply_history_bounds = None
    return runtime


def _originals(history: List[LLMContextMessage]) -> List[SessionMessage]:
    assert all(isinstance(m, SessionBackedMessage) for m in history)
    return [m.original_message for m in history if isinstance(m, SessionBackedMessage)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("group", "limit", "retained"), [(True, 30, 25), (False, 45, 38)])
async def test_full_reply_window_grows_by_appending(rows: List[SessionMessage], group: bool, limit: int, retained: int):
    runtime = _runtime(group)
    generator = MaisakaReplyGenerator(chat_stream=runtime.chat_stream, llm_client_cls=Mock)
    rows.extend(_message(i) for i in range(limit))
    assert len(await runtime.build_reply_history()) == limit
    previous = ""
    for expected in [*range(retained, limit + 1), retained]:
        i = len(rows)
        rows.append(_message(i))
        history = await runtime.build_reply_history(target_message_ids={str(i - 1), str(i)})
        assert _originals(history) == rows[-expected:]
        items = generator._build_request_messages(
            history, rows[-1], "", reply_requirements=f"本轮要求#{i}", prompt_profile="reply"
        )
        prompt = get_item_text(items[-1])
        if expected > retained:
            assert prompt.startswith(previous)
        previous = prompt[: prompt.index(f"消息#{i}。") + len(f"消息#{i}。")]
        assert f"本轮要求#{i}" in prompt[len(previous) :]


@pytest.mark.asyncio
async def test_reply_window_keeps_target_and_rereads_edits_and_clear(rows: List[SessionMessage]):
    runtime = _runtime()
    rows.extend(_message(i) for i in range(30))
    await runtime.build_reply_history()
    rows.append(_message(30))
    history = await runtime.build_reply_history(target_message_ids={"30", "2"})
    assert _originals(history) == rows[2:]
    rows[2].raw_message = MessageSequence([TextComponent("修订后的内容")])
    assert "修订后的内容" in (await runtime.build_reply_history())[0].processed_plain_text
    mark_clear_context_command(rows[-1])
    assert await runtime.build_reply_history(target_message_ids={"2"}) == []
    rows.extend([_message(31), _message(32), _message(33)])
    rows[-3].is_notify = True
    rows[-2].is_command = True
    assert _originals(await runtime.build_reply_history(target_message_ids={"2"})) == [rows[-1]]


@pytest.mark.asyncio
async def test_pending_reply_without_known_candidates_keeps_full_window(rows: List[SessionMessage]):
    runtime = _runtime()
    rows.extend(_message(i) for i in range(30))
    await runtime.build_reply_history()
    rows.append(_message(30))
    assert _originals(await runtime.build_reply_history(target_message_ids=None)) == rows[1:]


@pytest.mark.asyncio
async def test_reply_window_skips_batch_trim_after_burst(rows: List[SessionMessage]):
    runtime = _runtime()
    rows.extend(_message(i) for i in range(30))
    await runtime.build_reply_history()
    rows.extend(_message(i) for i in range(30, 36))
    assert _originals(await runtime.build_reply_history()) == rows[-30:]


@pytest.mark.asyncio
async def test_reply_window_respects_limit_changes_and_token_mode(
    rows: List[SessionMessage], monkeypatch: pytest.MonkeyPatch
):
    runtime = _runtime()
    rows.extend(_message(i) for i in range(30))
    history = await runtime.build_reply_history()
    monkeypatch.setattr(global_config.chat, "max_context_size", 1)
    assert _originals(await runtime.build_reply_history()) == [rows[-1]]
    monkeypatch.setattr(global_config.chat, "use_token_limit", True)
    runtime._chat_history = [*history, ReferenceMessage(content="内部参考", timestamp=rows[-1].timestamp)]
    rows.clear()
    assert await runtime.build_reply_history() == history
