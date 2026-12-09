"""Gemini 工具结果的角色映射回归测试。"""

from typing import List, Tuple

from google.genai.types import Content, ContentListUnion

from src.llm_models.model_client.gemini_client import _convert_messages
from src.llm_models.payload_content.context_item import (
    ContextItemMeta,
    ContextTextPart,
    ContextToolCall,
    FunctionCallItem,
    FunctionCallOutputItem,
    RoleType,
    SystemMessageItem,
    UserMessageItem,
)


def _text_user(text: str) -> UserMessageItem:
    return UserMessageItem(meta=ContextItemMeta.create(), parts=(ContextTextPart(text),))


def _tool_round(call_id: str, func_name: str) -> Tuple[FunctionCallItem, FunctionCallOutputItem]:
    logical_turn_id = f"turn-{call_id}"
    return (
        FunctionCallItem(
            meta=ContextItemMeta.create(logical_turn_id=logical_turn_id),
            tool_call=ContextToolCall.create(call_id=call_id, func_name=func_name),
        ),
        FunctionCallOutputItem(
            meta=ContextItemMeta.create(logical_turn_id=logical_turn_id),
            call_id=call_id,
            output='{"ok": true}',
            tool_name=func_name,
        ),
    )


def _as_contents(value: ContentListUnion) -> List[Content]:
    assert isinstance(value, list)
    contents: List[Content] = []
    for item in value:
        assert isinstance(item, Content)
        contents.append(item)
    return contents


def _function_response_id(content: Content) -> str:
    parts = content.parts
    assert parts
    response = parts[0].function_response
    assert response is not None and response.id is not None
    return response.id


def test_tool_result_uses_user_role_for_gemini() -> None:
    call, output = _tool_round("call-1", "get_time")

    raw_contents, system_instruction = _convert_messages(
        [
            SystemMessageItem(meta=ContextItemMeta.create(), parts=(ContextTextPart("system"),)),
            _text_user("现在几点？"),
            call,
            output,
        ]
    )
    contents = _as_contents(raw_contents)

    assert system_instruction == "system"
    assert [content.role for content in contents] == ["user", "model", "user"]
    parts = contents[-1].parts
    assert parts
    function_response = parts[0].function_response
    assert function_response is not None
    assert function_response.id == "call-1"
    assert function_response.name == "get_time"
    assert function_response.response == {"ok": True}
    assert output.role == RoleType.Tool


def test_multiple_tool_rounds_use_user_role_for_results() -> None:
    first_call, first_output = _tool_round("call-1", "get_time")
    second_call, second_output = _tool_round("call-2", "get_date")

    contents = _as_contents(_convert_messages(
        [
            _text_user("先看时间再看日期"),
            first_call,
            first_output,
            second_call,
            second_output,
        ]
    )[0])

    assert [content.role for content in contents] == ["user", "model", "user", "model", "user"]
    assert _function_response_id(contents[2]) == "call-1"
    assert _function_response_id(contents[4]) == "call-2"
