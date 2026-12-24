"""上下文条数与实际输入 Token 阈值的模式切换。"""

from datetime import datetime
from typing import List

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.config.config import global_config
from src.llm_models.payload_content.context_item import ContextItemMeta, ContextToolCall, FunctionCallItem
from src.maisaka.chat_loop_service import MaisakaChatLoopService
from src.maisaka.context.messages import (
    LLMContextMessage,
    ModelOutputContextMessage,
    SessionBackedMessage,
    ToolResultMessage,
)
from src.maisaka.context.post_processor import process_chat_history_after_cycle


def history(size: int = 80) -> List[LLMContextMessage]:
    timestamp = datetime(2026, 11, 16, 12)
    return [
        SessionBackedMessage(
            raw_message=MessageSequence([TextComponent(str(index))]),
            visible_text=str(index),
            timestamp=timestamp,
            message_id=str(index),
            original_message=SessionMessage(message_id=str(index), timestamp=timestamp, platform="test"),
            source_kind="user",
        )
        for index in range(size)
    ]


@pytest.mark.parametrize("is_group", [True, False])
def test_token_mode_selects_history_beyond_count_limit(monkeypatch, is_group):
    field = "use_token_limit" if is_group else "private_use_token_limit"
    monkeypatch.setattr(global_config.chat, field, True)
    messages = history()
    selected, _ = MaisakaChatLoopService.select_llm_context_messages(
        messages, max_context_size=30, is_group_chat=is_group, enable_visual_message=False,
    )
    assert selected == messages

    monkeypatch.setattr(global_config.chat, field, False)
    selected, _ = MaisakaChatLoopService.select_llm_context_messages(
        messages, max_context_size=30, is_group_chat=is_group, enable_visual_message=False,
    )
    assert len(selected) < len(messages)
    assert selected[-1] is messages[-1]


@pytest.mark.parametrize("prompt_tokens", [0, 15999])
def test_token_mode_ignores_count_before_token_threshold(prompt_tokens):
    messages = history()
    result = process_chat_history_after_cycle(
        messages, max_context_size=30, max_context_tokens=16000, prompt_tokens=prompt_tokens,
    )
    assert result.history == messages
    assert result.removed_messages == []


def test_actual_input_token_threshold_trims_even_below_count_limit():
    messages = history(20)
    result = process_chat_history_after_cycle(
        messages, max_context_size=300, max_context_tokens=16000, prompt_tokens=16000,
    )
    assert result.history == messages[-5:]
    assert result.removed_messages == messages[:-5]


def test_count_mode_does_not_trim_on_token_usage():
    messages = history(20)
    result = process_chat_history_after_cycle(messages, max_context_size=300, prompt_tokens=1000000)
    assert result.history == messages
    assert result.removed_messages == []


def test_token_limit_breaks_five_message_floor_down_to_last_real_message():
    base = history(2)
    ts = datetime(2026, 11, 16, 12)
    call_1 = ModelOutputContextMessage(
        output_item=FunctionCallItem(
            meta=ContextItemMeta.create(logical_turn_id="turn-1", timestamp=ts),
            tool_call=ContextToolCall(call_id="call-1", func_name="search", args_json=b"{}"),
        )
    )
    res_1 = ToolResultMessage(
        content="large result " * 100,
        timestamp=ts,
        tool_call_id="call-1",
        logical_turn_id="turn-1",
        tool_name="search",
    )
    call_2 = ModelOutputContextMessage(
        output_item=FunctionCallItem(
            meta=ContextItemMeta.create(logical_turn_id="turn-2", timestamp=ts),
            tool_call=ContextToolCall(call_id="call-2", func_name="wait", args_json=b"{}"),
        )
    )
    res_2 = ToolResultMessage(
        content="done",
        timestamp=ts,
        tool_call_id="call-2",
        logical_turn_id="turn-2",
        tool_name="wait",
    )
    messages: List[LLMContextMessage] = [base[0], call_1, res_1, base[1], call_2, res_2]

    result = process_chat_history_after_cycle(
        messages,
        max_context_size=300,
        max_context_tokens=16000,
        prompt_tokens=16000,
    )
    assert result.removed_messages == [base[0], call_1, res_1]
    assert result.history == [base[1], call_2, res_2]
    assert result.remaining_context_count == 1


def test_token_limit_still_respects_pending_tool_pairs_when_breaking_floor():
    base = history(2)
    ts = datetime(2026, 11, 16, 12)
    pending_call = ModelOutputContextMessage(
        output_item=FunctionCallItem(
            meta=ContextItemMeta.create(logical_turn_id="turn-1", timestamp=ts),
            tool_call=ContextToolCall(call_id="pending-call", func_name="wait", args_json=b"{}"),
        )
    )
    messages: List[LLMContextMessage] = [base[0], pending_call, base[1]]
    result = process_chat_history_after_cycle(
        messages,
        max_context_size=300,
        max_context_tokens=16000,
        prompt_tokens=16000,
        pending_call_ids={"pending-call"},
    )
    assert result.removed_messages == []
    assert result.history == messages
