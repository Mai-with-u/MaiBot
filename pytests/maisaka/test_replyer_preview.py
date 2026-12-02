from types import SimpleNamespace
from unittest.mock import Mock

from src.chat.replyer import maisaka_generator_base as generator_module
from src.common.data_models.reply_generation_data_models import ReplyGenerationResult
from src.common.prompt_i18n import load_prompt
from src.llm_models.payload_content.context_item import ContextItemBuilder, RoleType


def test_normal_replyer_persistence_returns_generation_link(monkeypatch):
    generator = object.__new__(generator_module.BaseMaisakaReplyGenerator)
    generator.request_type = "maisaka.replyer"
    monkeypatch.setattr(generator, "_resolve_session_id", lambda stream_id: stream_id)
    monkeypatch.setattr(generator_module.global_config.debug, "save_maisaka_reasoning", True)
    uri = "/api/webui/config/maisaka-prompt-preview?path=replyer%2Fsession%2F123.json"
    preview = SimpleNamespace(
        preview_web_uri=uri,
        payload={"request_items": [{"saved": "request"}], "output_items": [{"saved": "output"}]},
    )
    save = Mock(return_value=preview)
    monkeypatch.setattr(generator_module.PromptCLIVisualizer, "build_prompt_preview_access", save)
    result = ReplyGenerationResult(success=True)
    result.request_messages = [ContextItemBuilder().set_role(RoleType.User).add_text_content("你好").build()]
    generator._persist_reply_preview(result, stream_id="session", reply_reason="")
    assert result.prompt_html_uri == uri
    assert result.request_messages == preview.payload["request_items"]
    assert result.output_items == preview.payload["output_items"]
    save.assert_called_once()
    assert save.call_args.kwargs["category"] == "replyer"
    assert save.call_args.kwargs["request_kind"] == "maisaka.replyer"


def test_reply_prompt_renders_analysis_and_planner_intent_separately(monkeypatch):
    builder = object.__new__(generator_module.BaseMaisakaReplyGenerator)
    monkeypatch.setattr(builder, "_build_chat_anlyze_message", lambda _reason, analysis: f"对话分析：{analysis}")
    monkeypatch.setattr(
        builder, "_load_prompt", lambda name, **kwargs: load_prompt(name, locale="zh-CN", **kwargs),
    )
    monkeypatch.setattr(builder, "_build_reply_target_block", lambda *_: "")
    monkeypatch.setattr(builder, "_select_temporary_reply_style", lambda: "")
    monkeypatch.setattr(builder, "_select_reply_style", lambda: "正常回复")
    monkeypatch.setattr(builder, "_build_reply_sender_name", lambda *_: "")
    monkeypatch.setattr(builder, "_build_reply_extra_info_block", lambda _: "")
    monkeypatch.setattr(builder, "_build_reply_dialogue_block", lambda _: "聊天记录")

    context = builder._build_reply_template_context(
        chat_history=[],
        reply_message=None,
        reply_reason="Planner reasoning",
        reply_tool_args={"chat_anlyze": "已确认事实", "reply_intent": "请澄清用户没说完的问题"},
        expression_habits="",
        reply_requirements="",
    )
    context["reply_guidance"] = "正常回复"
    rendered = load_prompt("reply_private", locale="zh-CN", **context)

    assert context["planner_reasoning"] == "对话分析：已确认事实"
    assert "对话分析：已确认事实" in rendered
    assert "本轮回复意图与 Planner 拟表达内容" in rendered
    assert "请澄清用户没说完的问题" in rendered
    assert rendered.index("对话分析：已确认事实") < rendered.index("本轮回复意图与 Planner 拟表达内容")

