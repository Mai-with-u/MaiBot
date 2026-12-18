"""验证 tool_search 发现的工具在不注入顶层 tools 时也可通过文本形式调用。"""

from typing import Any, Dict, List

import json
import pytest

from src.config.model_configs import ModelInfo
from src.llm_models.exceptions import RespParseException
from src.llm_models.model_client.base_client import APIResponse, ResponseRequest
from src.llm_models.payload_content.context_item import (
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    FunctionCallOutputItem,
    RoleType,
)
from src.llm_models.payload_content.tool_option import ToolOption
from src.llm_models.text_tool_call import normalize_text_tool_response


def _tool_search_option() -> ToolOption:
    return ToolOption(
        name="tool_search",
        description="搜索工具",
        parameters_schema_override={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )


def _model_info() -> ModelInfo:
    return ModelInfo(
        name="planner",
        api_provider="test",
        model_type="llm",
        model_identifier="test-model",
    )


def _loaded_output(
    *,
    call_id: str = "search-1",
    tool_name: str = "tool_search",
    success: bool = True,
    status: str = "loaded",
    tools: List[Dict[str, Any]] | None = None,
    raw_output: str | None = None,
) -> FunctionCallOutputItem:
    if raw_output is None:
        payload: Dict[str, Any] = {
            "status": status,
            "tools": tools if tools is not None else [
                {
                    "name": "web_search",
                    "description": "联网搜索信息",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                }
            ],
        }
        raw_output = json.dumps(payload, ensure_ascii=False)
    return FunctionCallOutputItem(
        meta=ContextItemMeta.create(item_id=f"out-{call_id}", logical_turn_id="turn-0"),
        call_id=call_id,
        output=raw_output,
        tool_name=tool_name,
        success=success,
    )


def _search_call(call_id: str = "search-1", func_name: str = "tool_search") -> FunctionCallItem:
    return FunctionCallItem(
        meta=ContextItemMeta.create(item_id=f"call-{call_id}", logical_turn_id="turn-0"),
        tool_call=ContextToolCall.create(call_id=call_id, func_name=func_name, args={"query": "web_search"}),
    )


def _user_anchor(text: str = "帮我查一下天气") -> ContextItem:
    return ContextItemBuilder().set_role(RoleType.User).add_text_content(text).build()


def _assistant_text_response(text: str) -> APIResponse:
    item = ContextItemBuilder().set_role(RoleType.Assistant).add_text_content(text).build()
    assert item is not None
    return APIResponse(output_items=(item,))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    [
        '<tool_call>{"name":"web_search","arguments":{"query":"北京天气"}}</tool_call>',
        "<web_search><query>北京天气</query></web_search>",
        '<invoke name="web_search"><parameter name="query">北京天气</parameter></invoke>',
    ],
)
def test_normalize_text_tool_response_supports_discovered_tools_without_mutating_request(text: str) -> None:
    top_tools = [_tool_search_option()]
    request = ResponseRequest(
        model_info=_model_info(),
        context_items=[_user_anchor(), _search_call(), _loaded_output()],
        tool_options=top_tools,
        logical_turn_id="turn-1",
    )
    response = _assistant_text_response(text)

    normalize_text_tool_response(response, request)

    assert len(top_tools) == 1
    calls = [item for item in response.output_items if isinstance(item, FunctionCallItem)]
    assert len(calls) == 1
    assert calls[0].tool_call.func_name == "web_search"
    assert calls[0].tool_call.materialize_args() == {"query": "北京天气"}
    assert calls[0].meta.logical_turn_id == "turn-1"


def test_top_level_tool_definition_takes_precedence_over_discovered_tool() -> None:
    top_web_search = ToolOption(
        name="web_search",
        description="顶层定义",
        parameters_schema_override={
            "type": "object",
            "properties": {"q": {"type": "string"}},
            "required": ["q"],
        },
    )
    request = ResponseRequest(
        model_info=_model_info(),
        context_items=[_user_anchor(), _search_call(), _loaded_output()],
        tool_options=[_tool_search_option(), top_web_search],
        logical_turn_id="turn-1",
    )

    ok_response = _assistant_text_response('<tool_call>{"name":"web_search","arguments":{"q":"top"}}</tool_call>')
    normalize_text_tool_response(ok_response, request)
    ok_calls = [item for item in ok_response.output_items if isinstance(item, FunctionCallItem)]
    assert [c.tool_call.materialize_args() for c in ok_calls] == [{"q": "top"}]

    bad_response = _assistant_text_response('<tool_call>{"name":"web_search","arguments":{"query":"old"}}</tool_call>')
    with pytest.raises(RespParseException):
        normalize_text_tool_response(bad_response, request)


def test_discovered_tools_rejected_when_tool_search_not_in_top_level_tools() -> None:
    reply_only = ToolOption(
        name="reply",
        description="回复",
        parameters_schema_override={"type": "object", "properties": {"text": {"type": "string"}}},
    )
    request = ResponseRequest(
        model_info=_model_info(),
        context_items=[_user_anchor(), _search_call(), _loaded_output()],
        tool_options=[reply_only],
        logical_turn_id="turn-1",
    )
    response = _assistant_text_response('<tool_call>{"name":"web_search","arguments":{"query":"天气"}}</tool_call>')

    with pytest.raises(RespParseException, match="本次请求未提供工具: web_search"):
        normalize_text_tool_response(response, request)


@pytest.mark.parametrize(
    "context_items_factory",
    [
        lambda: [_user_anchor(), _search_call(), _loaded_output(success=False)],
        lambda: [_user_anchor(), _search_call(), _loaded_output(status="not_found")],
        lambda: [_user_anchor(), _loaded_output(call_id="orphan-1")],
        lambda: [_user_anchor(), _search_call(func_name="other_tool"), _loaded_output(tool_name="other_tool")],
        lambda: [_user_anchor(), _search_call(), _loaded_output(raw_output="{not-valid-json")],
    ],
)
def test_ignores_untrusted_or_failed_tool_search_outputs(context_items_factory: Any) -> None:
    request = ResponseRequest(
        model_info=_model_info(),
        context_items=context_items_factory(),
        tool_options=[_tool_search_option()],
        logical_turn_id="turn-1",
    )
    response = _assistant_text_response('<tool_call>{"name":"web_search","arguments":{"query":"天气"}}</tool_call>')

    with pytest.raises(RespParseException, match="本次请求未提供工具: web_search"):
        normalize_text_tool_response(response, request)


def test_discovered_tool_still_enforces_schema_and_tool_choice_none() -> None:
    request = ResponseRequest(
        model_info=_model_info(),
        context_items=[_user_anchor(), _search_call(), _loaded_output()],
        tool_options=[_tool_search_option()],
        logical_turn_id="turn-1",
    )
    bad_args_response = _assistant_text_response('<tool_call>{"name":"web_search","arguments":{}}</tool_call>')
    with pytest.raises(RespParseException):
        normalize_text_tool_response(bad_args_response, request)

    restricted_request = request.copy_with(tool_choice="none")
    valid_response = _assistant_text_response(
        '<tool_call>{"name":"web_search","arguments":{"query":"北京天气"}}</tool_call>'
    )
    with pytest.raises(RespParseException, match="禁止调用工具"):
        normalize_text_tool_response(valid_response, restricted_request)
