from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import asyncio
import json
import pytest

from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.config.model_configs import APIProvider, ModelInfo
from src.llm_models.exceptions import RespParseException
from src.llm_models.model_client.base_client import APIResponse, BaseClient, ResponseRequest
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem, ContextItemBuilder, ContextItemMeta, ContextToolCall, FunctionCallItem, RoleType,
)
from src.llm_models.payload_content.tool_option import ToolOption
from src.maisaka import planner_action_judge as module


def _assistant_output(text: str) -> AssistantMessageItem:
    item = ContextItemBuilder().set_role(RoleType.Assistant).add_text_content(text).build()
    if not isinstance(item, AssistantMessageItem):
        raise AssertionError(f"期望助手消息，实际是 {type(item).__name__}")
    return item


@pytest.mark.parametrize("arguments,valid", [
    ({"chat_anlyze": "facts", "reply_style": "长回复", "plugin_options": {"enabled": True}}, True),
    ({"reply_style": "长回复", "text": "正文"}, False),
    ({"chat_anlyze": "facts", "reply_style": "invalid"}, False),
    ({"chat_anlyze": "facts", "text": "正文"}, True),
])
def test_judge_uses_live_schema_and_preserves_arguments(monkeypatch, arguments, valid):
    schema = {
        "type": "object",
        "properties": {
            "chat_anlyze": {"type": "string"},
            "reply_style": {"type": "string", "enum": ["长回复"]},
            "plugin_options": {"type": "object"},
        },
        "required": ["chat_anlyze"],
    }
    tools = [ToolOption(name="reply", description="reply description", parameters_schema_override=schema),
             ToolOption(name="wait", description="wait description", parameters_schema_override={"type": "object"})]
    monkeypatch.setattr(module, "load_prompt", lambda _: "judge instruction")
    result = LLMResponseResult(output_items=(FunctionCallItem(
        meta=ContextItemMeta.create(logical_turn_id="judge-turn"),
        tool_call=ContextToolCall.create(call_id="native_call", func_name="reply", args=arguments),
    ),), model_name="test", prompt_tokens=1, completion_tokens=1)
    generate = AsyncMock(return_value=result)
    monkeypatch.setattr(module, "LLMServiceClient", lambda *a, **kw: SimpleNamespace(generate_response_with_context=generate))
    items = [ContextItemBuilder().set_role(RoleType.Assistant).add_text_content("Planner text").build()]

    async def run():
        call = module.complete_missing_planner_action(items, tools, session_id="session", logical_turn_id="turn")
        if valid:
            judgment = await call
            assert judgment is not None
            expected = {key: value for key, value in arguments.items() if key in schema["properties"]}
            expected["reply_intent"] = "Planner text"
            assert judgment.tool_call.tool_call.materialize_args() == expected
            assert judgment.tool_call.meta.logical_turn_id == "turn"
            assert judgment.metadata["action"] == "reply"
        else:
            with pytest.raises(RespParseException):
                await call
        messages = generate.call_args.kwargs["context_factory"](None)
        payload = json.loads(messages[1].parts[0].text)
        assert generate.call_args.kwargs["options"].tool_options == tools
        assert payload["planner_text"] == "Planner text"
    asyncio.run(run())


@pytest.mark.parametrize("action", ["reply", "wait"])
@pytest.mark.parametrize("invalid_call", [
    '<{action}><session_id>invalid-session</session_id></{action}>',
    '<{action} session_id="real-session"></{action}>',
])
def test_judge_reuses_text_tool_parsing_and_retry(monkeypatch, action, invalid_call):
    """通过真实 LLM 重试入口验证坏调用重试、XML 恢复及 Focus 路由参数。"""
    from src.llm_models import utils_model
    schema = {
        "type": "object",
        "properties": {"session_id": {"type": "string", "enum": ["real-session"]}},
        "required": ["session_id"],
    }
    tools = [ToolOption(name=name, description=name, parameters_schema_override=schema)
             for name in ("reply", "wait")]
    # 首次返回非法参数或格式，重试才返回合法调用。
    texts = [invalid_call.format(action=action),
             f'<{action}><session_id>real-session</session_id></{action}>']
    responses = [APIResponse(output_items=(_assistant_output(text),)) for text in texts]
    provider_client = SimpleNamespace(get_response=AsyncMock(side_effect=responses))
    provider = SimpleNamespace(max_retry=2, retry_interval=0, name="test", client_type="test")
    orchestrator = object.__new__(utils_model.LLMOrchestrator)
    orchestrator.task_name = "fast_model"
    orchestrator.request_type = "maisaka.planner_action_judge"
    monkeypatch.setattr(orchestrator, "_record_success_generation_attempt", lambda **kw: None)
    monkeypatch.setattr(orchestrator, "_schedule_llm_retry_event", lambda **kw: None)
    monkeypatch.setattr(orchestrator, "_get_original_error_info", lambda _: "")
    monkeypatch.setattr(utils_model, "has_request_snapshot", lambda _: True)
    monkeypatch.setattr(utils_model, "update_failed_request_attempt", lambda *a, **kw: None)
    monkeypatch.setattr(utils_model, "mark_request_succeeded", lambda *a, **kw: None)
    monkeypatch.setattr(module, "load_prompt", lambda _: "judge instruction")

    async def generate(context_factory, options):
        messages = context_factory(None)
        payload = json.loads(messages[1].parts[0].text)
        assert payload["reply_sessions"] == ["real-session"]
        request = ResponseRequest(
            model_info=cast(ModelInfo, SimpleNamespace(name="test", model_identifier="test")),
            context_items=messages,
            tool_options=options.tool_options,
        )
        response = await orchestrator._attempt_request_on_model(
            cast(APIProvider, provider), cast(BaseClient, provider_client), request,
        )
        return LLMResponseResult(output_items=response.output_items, model_name="test")

    monkeypatch.setattr(module, "LLMServiceClient", lambda *a, **kw: SimpleNamespace(
        generate_response_with_context=generate,
    ))
    items = [ContextItemBuilder().set_role(RoleType.Assistant).add_text_content("Planner text").build()]
    judgment = asyncio.run(module.complete_missing_planner_action(
        items, tools, session_id="session", logical_turn_id="turn",
    ))
    assert provider_client.get_response.await_count == 2
    assert judgment is not None
    assert judgment.tool_call.tool_call.func_name == action
    expected_args = {"session_id": "real-session"}
    if action == "reply":
        expected_args["reply_intent"] = "Planner text"
    assert judgment.tool_call.tool_call.materialize_args() == expected_args


def test_reply_completion_writes_planner_text_to_reply_intent(monkeypatch):
    """补全 reply 时把 Planner 原文写入 reply_intent，不覆盖或污染 chat_anlyze。"""
    schema = {
        "type": "object",
        "properties": {
            "chat_anlyze": {"type": "string"},
            "reply_intent": {"type": "string"},
        },
    }
    tools = [
        ToolOption(name="reply", description="reply description", parameters_schema_override=schema),
        ToolOption(name="wait", description="wait description", parameters_schema_override={"type": "object"}),
    ]
    planner_text = "Planner 想追问那句没说完的话"
    monkeypatch.setattr(module, "load_prompt", lambda _: "judge instruction")

    def run(arguments):
        result = LLMResponseResult(output_items=(FunctionCallItem(
            meta=ContextItemMeta.create(logical_turn_id="judge-turn"),
            tool_call=ContextToolCall.create(call_id="native_call", func_name="reply", args=arguments),
        ),), model_name="test", prompt_tokens=1, completion_tokens=1)
        generate = AsyncMock(return_value=result)
        monkeypatch.setattr(
            module, "LLMServiceClient", lambda *a, **kw: SimpleNamespace(generate_response_with_context=generate),
        )
        items = [ContextItemBuilder().set_role(RoleType.Assistant).add_text_content(planner_text).build()]
        judgment = asyncio.run(module.complete_missing_planner_action(
            items, tools, session_id="session", logical_turn_id="turn",
        ))
        assert judgment is not None
        return judgment.tool_call.tool_call.materialize_args()

    kept = run({"chat_anlyze": "客观局面"})
    assert kept["reply_intent"] == planner_text
    assert kept["chat_anlyze"] == "客观局面"

    missing_analysis = run({})
    assert missing_analysis["reply_intent"] == planner_text
    assert "chat_anlyze" not in missing_analysis

    preset = run({"chat_anlyze": "客观局面", "reply_intent": "模型自己的意图"})
    assert preset["reply_intent"] == "模型自己的意图"
    assert preset["chat_anlyze"] == "客观局面"

