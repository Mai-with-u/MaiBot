from datetime import datetime, timedelta

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import MessageSequence
from src.maisaka.context.messages import ContentContextMessage, SessionBackedMessage
from src.maisaka.reasoning_engine import MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting


def test_late_messages_are_ordered_without_crossing_internal_context() -> None:
    now = datetime(2026, 1, 1)
    engine = object.__new__(MaisakaReasoningEngine)
    engine._runtime = object.__new__(MaisakaHeartFlowChatting)
    engine._runtime._chat_history = []

    def message(name: str, offset: int) -> SessionBackedMessage:
        return SessionBackedMessage(
            raw_message=MessageSequence(components=[]),
            visible_text=name,
            timestamp=now + timedelta(seconds=offset),
            message_id=name,
            original_message=SessionMessage(name, now + timedelta(seconds=offset), "test"),
        )

    first, late, equal, newest = message("first", 1), message("late", 2), message("equal", 2), message("newest", 3)
    boundary = ContentContextMessage(raw_message=MessageSequence(components=[]), visible_text="boundary", timestamp=now)
    engine._runtime._chat_history.extend([first, boundary, newest])
    assert engine._insert_chat_history_message(late) == 2
    assert engine._insert_chat_history_message(equal) == 3
    assert engine._runtime._chat_history == [first, boundary, late, equal, newest]
