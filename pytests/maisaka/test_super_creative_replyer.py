"""超级创意模式的两阶段生成、最终 Hook 输入和请求语言隔离。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import json
import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.replyer import maisaka_generator
from src.chat.replyer.creative_language import load_reply_prompt
from src.chat.replyer.document_generator import DocumentReplyGenerator
from src.chat.replyer.maisaka_generator import MaisakaReplyGenerator, MaisakaReplyContext
from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.common.i18n import get_locale, use_locale
from src.common.prompt_i18n import (
    clear_prompt_cache,
    extract_prompt_placeholders,
    get_prompt_template_info,
    load_prompt,
    load_prompt_template,
)
from src.config.config import global_config
from src.config.model_configs import ModelInfo
from src.desktop_pet.service import desktop_pet_service
from src.llm_models.payload_content.context_item import SystemMessageItem, UserMessageItem, get_item_text
from src.llm_models.payload_content.tool_option import ToolCall
from src.maisaka.display.prompt_preview_logger import PromptPreviewLogger
from src.maisaka.display.reasoning_steps import reasoning_trace_id
from src.maisaka.display.runtime_mixin import MaisakaRuntimeDisplayMixin
from src.maisaka.scenes.private_scene import PrivatePromptProfile
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult
from src.webui.routers import reasoning_process


def _response(text: str, **kwargs: Any) -> LLMResponseResult:
    return LLMResponseResult.from_portable_output(
        response=text, model_name="actual-replyer", prompt_tokens=10, completion_tokens=5, total_tokens=15, **kwargs,
    )


@pytest.fixture
def replyer(monkeypatch):
    monkeypatch.setattr(global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(global_config.experimental, "super_creative_mode", True)
    monkeypatch.setattr(global_config.experimental, "super_creative_language", "ja-JP")
    monkeypatch.setattr(global_config.debug, "gemini_reply_compatibility", False)
    monkeypatch.setattr(global_config.personality, "multiple_probability", 0)
    monkeypatch.setattr(maisaka_generator, "resolve_enable_visual_planner", lambda: False)
    monkeypatch.setattr(desktop_pet_service, "notify_thinking", AsyncMock())
    calls: List[Dict[str, Any]] = []
    responses = [_response("月が笑っています。"), _response("月亮正在微笑。")]
    after_responses: List[str] = []
    state = SimpleNamespace(retry_once=False)
    model_info = ModelInfo(
        model_type="llm", name="actual-replyer", model_identifier="provider-model", api_provider="test-provider",
    )

    state.model_info = model_info

    async def generate_response_with_context(context_factory, options):
        client = SimpleNamespace(supports_reasoning_continuation=False)
        items = await context_factory(client, state.model_info)
        calls.append({"items": items, "options": options})
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    model = SimpleNamespace(task_name="replyer", generate_response_with_context=generate_response_with_context)
    generator = MaisakaReplyGenerator(
        chat_stream=cast(BotChatSession, SimpleNamespace(session_id="test-session", is_group_session=True)),
        llm_client_cls=lambda **kwargs: model,
        load_prompt_func=load_prompt,
    )
    monkeypatch.setattr(generator, "_persist_reply_preview", Mock())
    monkeypatch.setattr(generator, "_build_chat_attention_block", lambda session_id: "")
    monkeypatch.setattr(generator, "_build_reply_context", AsyncMock(return_value=MaisakaReplyContext()))

    async def invoke_hook(name: str, **kwargs: Any) -> HookDispatchResult:
        if name == "maisaka.replyer.after_response":
            after_responses.append(kwargs["response"])
            if state.retry_once and len(after_responses) == 1:
                kwargs.update(retry=True, retry_reason="换个比喻")
        return HookDispatchResult(hook_name=name, kwargs=kwargs)

    runtime = SimpleNamespace(has_hook_handlers=lambda _name: True, invoke_hook=invoke_hook)
    monkeypatch.setattr(generator, "_get_runtime_manager", lambda: runtime)
    return SimpleNamespace(
        generator=generator, calls=calls, responses=responses, after_responses=after_responses, state=state,
    )


@pytest.mark.parametrize("mai_replier", [False, True])
def test_expression_intent_follows_conversation_analysis(replyer, mai_replier: bool) -> None:
    with use_locale("zh-CN"):
        items = replyer.generator._build_reply_request_messages(
            chat_history=[], reply_message=None, reply_reason="", mai_replier=mai_replier,
            reply_tool_args={
                "chat_anlyze": "对方提出交换条件。",
                "expression_intent": {
                    "avoid": ["暧昧接受交换", "承诺照片"],
                    "reply_act": "拒绝并反将一军",
                    "focus": "用显卡换照片",
                    "tone": "嫌弃、带点调侃",
                },
            },
        )
    user_text = get_item_text(items[1])
    expected = (
        "你的回复目的是拒绝并反将一军。"
        "表达重点是用显卡换照片，可以用嫌弃、带点调侃的语气表达。"
    )
    assert expected in user_text
    assert "暧昧接受交换" not in user_text
    assert "承诺照片" not in user_text
    assert user_text.index("对方提出交换条件。") < user_text.index(expected)


@pytest.mark.parametrize("voice_mode", ["voice_only", "with_text"])
def test_mai_replier_attachment_hints_follow_analysis(replyer, voice_mode: str) -> None:
    with use_locale("zh-CN"):
        items = replyer.generator._build_reply_request_messages(
            chat_history=[], reply_message=None, reply_reason="", mai_replier=True,
            reply_tool_args={
                "chat_anlyze": "对方想看猫图。",
                "attach_pic": [{"msg_id": "42", "index": 0}, {"msg_id": "42", "index": 1}],
                "attach_emoji": {"emotion": "开心"},
                "attach_voice": voice_mode,
                "expression_intent": {"focus": "第二张图"},
            },
        )
    assert (
        "“对方想看猫图。”\n这条回复会和2张图一起发送\n这条回复会和表情包一起发送\n"
        "这条回复会以语音形式发送\n\n表达重点是第二张图。"
    ) in get_item_text(items[1])


def test_emoji_attachment_prompt_does_not_use_collage_index(replyer):
    with use_locale("zh-CN"):
        prompt = replyer.generator._build_reply_attachment_prompt(
            chat_history=[], reply_message=None, reply_tool_args={"attach_emoji": {"emotion": "开心"}},
        )
    assert "第 {" not in prompt
    assert "号表情包" not in prompt
    assert "当前文字回复后还会单独发送一张配套表情包，无需在正文中描写表情包或输出编号。" in prompt


def test_reply_intent_is_separate_from_conversation_analysis(replyer):
    intent = "追问对方那句没说完的话是什么意思"
    with use_locale("zh-CN"):
        both = replyer.generator._build_reply_template_context(
            chat_history=[], reply_message=None, reply_reason="",
            reply_tool_args={"reply_intent": intent, "chat_anlyze": "用户句子中断"},
            expression_habits="", reply_requirements="",
        )
        intent_only = replyer.generator._build_reply_template_context(
            chat_history=[], reply_message=None, reply_reason="",
            reply_tool_args={"reply_intent": intent},
            expression_habits="", reply_requirements="",
        )
    reasoning = both["planner_reasoning"]
    assert "对话局面与关键事实" in reasoning
    assert "本轮回复意图与核心方向" in reasoning
    assert reasoning.index("对话局面与关键事实") < reasoning.index("本轮回复意图与核心方向")
    intent_reasoning = intent_only["planner_reasoning"]
    assert "本轮回复意图与核心方向" in intent_reasoning
    assert intent in intent_reasoning
    assert "对话局面与关键事实" not in intent_reasoning


@pytest.mark.parametrize(
    ("locale", "expected_header", "expected_footer", "left_quote", "right_quote", "guidance_prefix"),
    [
        (
            "zh-CN",
            "以下仅代表你自己本轮要表达的意图或草稿，不是对方说过的话，切勿将其当作他人发言来回应",
            "以上为你本轮自身的回复意图参考，并非对话记录。",
            "“",
            "”",
            "你正在和对方私聊",
        ),
        (
            "en-US",
            "this is your own planned intent or draft for this turn, NOT something the other party said",
            "End of your own reply intent reference (not part of the chat log).",
            '"',
            '"',
            "You are chatting privately with someone.",
        ),
        (
            "ja-JP",
            "以下はあなた自身がこのターンで伝えたい意図または下書きであり、相手の発言ではありません",
            "以上はあなた自身の返信意図の参考であり、会話履歴ではありません。",
            "「",
            "」",
            "あなたは相手と個別チャットしています。",
        ),
    ],
)
def test_reply_intent_guidance_declares_self_attribution_without_outer_quotes(
    replyer: Any,
    locale: str,
    expected_header: str,
    expected_footer: str,
    left_quote: str,
    right_quote: str,
    guidance_prefix: str,
) -> None:
    clear_prompt_cache()
    intent = "（愣了一下，脸慢慢热起来……）\n那回之后……嗯，是有点。\n\n那……你问这个，是嫌我这样不好吗？"
    with use_locale(locale):
        assert extract_prompt_placeholders(load_prompt_template("reply_intent_guidance").template) == {"reply_intent"}
        rendered_block = replyer.generator._build_reply_intent_message(intent)
        assert expected_header in rendered_block
        assert expected_footer in rendered_block
        assert intent in rendered_block
        assert f"{left_quote}{intent}{right_quote}" not in rendered_block

        replyer.generator.chat_stream = cast(
            BotChatSession,
            SimpleNamespace(session_id="private-session", is_group_session=False),
        )
        items = replyer.generator._build_reply_request_messages(
            chat_history=[],
            reply_message=None,
            reply_reason="",
            reply_tool_args={"reply_intent": intent},
        )
        user_text = get_item_text(items[1])
        assert expected_header in user_text
        assert intent in user_text
        assert expected_footer in user_text
        assert guidance_prefix in user_text
        assert user_text.index(intent) < user_text.index(expected_footer) < user_text.index(guidance_prefix)
        assert f"{left_quote}{intent}{right_quote}" not in user_text


def test_reply_intent_guidance_metadata_registered_for_all_locales() -> None:
    for locale in ("zh-CN", "en-US", "ja-JP"):
        clear_prompt_cache()
        info = get_prompt_template_info("reply_intent_guidance", locale=locale)
        assert info is not None
        assert info.metadata.advanced is True
        assert bool(info.metadata.display_name)
        assert bool(info.metadata.description)


@pytest.mark.parametrize("locale, expected", [
    ("zh-CN", "表达重点是拒绝交换。"),
    ("en-US", "Focus on 拒绝交换."),
    ("ja-JP", "伝える重点は拒绝交换です。"),
])
def test_expression_intent_omits_empty_fields(locale: str, expected: str) -> None:
    with use_locale(locale):
        assert MaisakaReplyGenerator._build_expression_intent_guidance({
            "focus": "拒绝交换", "avoid": [], "tone": " ",
        }) == expected
        assert MaisakaReplyGenerator._build_expression_intent_guidance(None) == ""


@pytest.mark.parametrize(
    "raw_intent",
    [
        '\n{\n  "tone": "调皮反击",\n  "reply_act": "反过来"冤枉"对方"\n}\n',
        '<parameter name="tone">调皮搞笑',
        ["调皮"],
        123,
    ],
)
def test_expression_intent_ignores_non_dict_inputs(raw_intent: object) -> None:
    with use_locale("zh-CN"):
        assert MaisakaReplyGenerator._build_expression_intent_guidance(raw_intent) == ""


def test_expression_intent_handles_list_and_non_string_field_values() -> None:
    with use_locale("zh-CN"):
        assert (
            MaisakaReplyGenerator._build_expression_intent_guidance(
                {"tone": ["轻松", " ", "调皮"], "reply_act": 42, "focus": {"bad": 1}}
            )
            == "可以用轻松、调皮的语气表达。"
        )
    with use_locale("en-US"):
        assert (
            MaisakaReplyGenerator._build_expression_intent_guidance(
                {"tone": ["calm", " ", "playful"], "reply_act": None}
            )
            == "You may use a calm, playful tone."
        )


@pytest.mark.asyncio
async def test_enabled_translates_with_actual_replyer_and_hooks_receive_chinese(replyer) -> None:
    with use_locale("en-US"):
        success, result = await replyer.generator.generate_reply_with_context(chat_history=[], reply_reason="看看月亮")
        assert get_locale() == "en-US"

    assert success
    assert len(replyer.calls) == 2
    language_instruction = "今回の返信は日本語で"
    system = next(item for item in replyer.calls[0]["items"] if isinstance(item, SystemMessageItem))
    assert language_instruction in get_item_text(system)
    assert replyer.calls[0]["options"].model_name is None
    assert replyer.calls[1]["options"].model_name == "actual-replyer"
    assert get_item_text(replyer.calls[1]["items"][-1]).endswith("待翻译内容：月が笑っています。")
    assert len(replyer.calls[1]["items"]) == 1
    assert isinstance(replyer.calls[1]["items"][0], UserMessageItem)
    assert "请将以下内容翻译成中文" in get_item_text(replyer.calls[1]["items"][0])
    assert replyer.after_responses == ["月亮正在微笑。"]
    assert result.completion.response_text == "月亮正在微笑。"
    assert result.text_fragments == ["月亮正在微笑。"]
    assert "请将以下内容翻译成中文" in result.completion.request_prompt
    assert "月が笑っています。" in result.completion.request_prompt
    assert result.metrics.extra["replyer_translation_count"] == 1
    assert result.metrics.extra["replyer_attempt_count"] == 2
    assert result.metrics.extra["replyer_aggregate_total_tokens"] == 30


@pytest.mark.asyncio
async def test_creative_reply_and_translation_are_separate_reasoning_records(replyer, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(global_config.debug, "save_maisaka_reasoning", True)
    monkeypatch.setattr(PromptPreviewLogger, "_BASE_DIR", tmp_path)
    monkeypatch.setattr(PromptPreviewLogger, "_submit", PromptPreviewLogger._write_task)
    monkeypatch.setattr(reasoning_process, "PROMPT_LOG_ROOT", tmp_path)
    monkeypatch.setattr(
        "src.maisaka.display.prompt_cli_renderer._build_webui_local_base_url", lambda: "http://127.0.0.1:7999",
    )
    monkeypatch.setattr(
        "src.maisaka.display.runtime_mixin.runtime_context",
        lambda: SimpleNamespace(public_base_url="http://127.0.0.1:7999"),
    )
    replyer.responses[:] = [
        _response("月が笑っています。", reasoning="构思月亮的比喻"),
        _response("月亮正在微笑。", reasoning="保留拟人语气"),
    ]

    trace_token = reasoning_trace_id.set("c" * 32)
    try:
        success, result = await replyer.generator.generate_reply_with_context(chat_history=[], tool_call_id="reply-1")
    finally:
        reasoning_trace_id.reset(trace_token)

    assert success
    assert "replyer_translation" in result.monitor_detail["prompt_html_uri"]
    replyer.generator._persist_reply_preview.assert_not_called()
    MaisakaRuntimeDisplayMixin()._save_tool_prompt_panels(
        tool_name="reply", tool_call_id="reply-1", detail=result.monitor_detail,
    )
    expected = [
        ("replyer_creative", "月が笑っています。", "构思月亮的比喻"),
        ("replyer_translation", "月亮正在微笑。", "保留拟人语气"),
    ]
    expected_stages = {stage for stage, _, _ in expected}
    for stage, response, reasoning in expected:
        history = reasoning_process.list_reasoning_prompt_files(
            stage=stage, session="test-session", action="", search="", target_stem="", page=1, page_size=50,
        )
        assert set(history.stages) == expected_stages
        assert len(history.items) == 1
        record = history.items[0]
        assert record.output_preview == response
        payload = json.loads((tmp_path / record.json_path).read_text(encoding="utf-8"))
        assert payload["request"]["kind"] == stage
        assert payload["request"]["selection_reason"] == "调用ID: reply-1"
        reasoning_parts = [
            item["text_parts"] for item in payload["output_items"] if item["item_type"] == "ReasoningItem"
        ]
        assert reasoning_parts == [[reasoning]]
        assert record.json_path is not None
        related = reasoning_process.get_reasoning_prompt_file(record.json_path, include_related=True).related_records
        assert {item.stage for item in related} == expected_stages


@pytest.mark.asyncio
async def test_gemini_analysis_is_removed_before_translation(replyer, monkeypatch) -> None:
    monkeypatch.setattr(global_config.debug, "gemini_reply_compatibility", True)
    replyer.responses[0] = _response("<think>不应翻译</think>月が笑っています。")
    success, result = await replyer.generator.generate_reply_with_context(chat_history=[])

    assert success and result.text_fragments == ["月亮正在微笑。"]
    assert get_item_text(replyer.calls[1]["items"][-1]).endswith("待翻译内容：月が笑っています。")
    assert len(replyer.calls[1]["items"]) == 1
    assert isinstance(replyer.calls[1]["items"][0], UserMessageItem)
    assert "不应翻译" not in result.completion.request_prompt


@pytest.mark.asyncio
async def test_disabled_keeps_single_request_and_current_locale(replyer, monkeypatch) -> None:
    monkeypatch.setattr(global_config.experimental, "super_creative_mode", False)
    replyer.responses[:] = [_response("直接回复")]
    with use_locale("en-US"):
        original_items = replyer.generator._build_request_messages(
            chat_history=[], reply_message=None, reply_reason="",
        )
        success, result = await replyer.generator.generate_reply_with_context(chat_history=[])

    assert success and result.text_fragments == ["直接回复"]
    assert len(replyer.calls) == 1
    prompt = "\n".join(get_item_text(item) for item in replyer.calls[0]["items"])
    assert "今回の返信は日本語で" not in prompt
    original_system = next(item for item in original_items if isinstance(item, SystemMessageItem))
    actual_system = next(item for item in replyer.calls[0]["items"] if isinstance(item, SystemMessageItem))
    assert actual_system.parts == original_system.parts
    assert "You are" in prompt
    assert result.metrics.extra["replyer_translation_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "empty", "tool"])
async def test_failed_translation_never_exposes_japanese_as_reply(replyer, failure: str) -> None:
    translated = {
        "exception": RuntimeError("translation unavailable"),
        "empty": _response(""),
        "tool": _response("", tool_calls=[ToolCall(call_id="tool-1", func_name="unexpected", args={})]),
    }[failure]
    replyer.responses[1] = translated
    success, result = await replyer.generator.generate_reply_with_context(chat_history=[])

    assert not success
    assert result.error_code == "replyer_translation_failed"
    assert result.error_message
    assert result.completion.response_text == ""
    assert result.text_fragments == []
    assert replyer.after_responses == []
    assert len(replyer.calls) == 2


@pytest.mark.asyncio
async def test_hook_retry_regenerates_and_translates_each_reply(replyer) -> None:
    replyer.state.retry_once = True
    replyer.responses.extend([_response("星が踊っています。"), _response("星星正在跳舞。")])
    success, result = await replyer.generator.generate_reply_with_context(chat_history=[])

    assert success and result.text_fragments == ["星星正在跳舞。"]
    assert replyer.after_responses == ["月亮正在微笑。", "星星正在跳舞。"]
    assert len(replyer.calls) == 4
    assert [replyer.calls[index]["options"].model_name for index in (1, 3)] == ["actual-replyer"] * 2
    assert "月亮正在微笑。" in "\n".join(get_item_text(item) for item in replyer.calls[2]["items"])
    assert result.metrics.extra["replyer_translation_count"] == 2
    assert result.metrics.extra["replyer_attempt_count"] == 4
    assert result.metrics.extra["replyer_aggregate_total_tokens"] == 60




@pytest.mark.parametrize("profile", ["reply", "document"])
def test_each_prompt_profile_loads_japanese_templates(replyer, monkeypatch, profile: str) -> None:
    personality = "喜欢观察月亮的中文人设"
    monkeypatch.setattr(global_config.personality, "personality", personality)
    generator = replyer.generator
    if profile == "document":
        generator = object.__new__(DocumentReplyGenerator)
        generator.chat_stream = replyer.generator.chat_stream
    loaded: List[Tuple[str, str]] = []

    def record_load(name: str, **kwargs: Any) -> str:
        loaded.append((name, get_locale()))
        return load_prompt(name, **kwargs)

    monkeypatch.setattr(generator, "_load_prompt", record_load, raising=False)
    with use_locale("en-US"):
        items = generator._build_generation_messages(
            super_creative_mode=True, chat_history=[], reply_message=None, reply_reason="测试材料",
            reply_requirements="保留段落", prompt_profile=profile,
        )
        assert get_locale() == "en-US"

    expected = {"reply": "reply_group", "document": "maisaka_replyer_document"}
    assert (expected[profile], "ja-JP") in loaded
    system = next(item for item in items if isinstance(item, SystemMessageItem))
    assert personality in get_item_text(system)
    assert "今回の返信は日本語で" in get_item_text(system)
    # 除 system 的一句语言要求外，结构及正文应与对应日文原模板一致。
    with use_locale("ja-JP"):
        original = generator._build_request_messages(
            chat_history=[], reply_message=None, reply_reason="测试材料", reply_requirements="保留段落", prompt_profile=profile,
        )
    assert len(items) == len(original)
    assert [get_item_text(item) for item in items[1:]] == [get_item_text(item) for item in original[1:]]
    assert get_item_text(system).startswith(get_item_text(original[0]))


@pytest.mark.asyncio
async def test_parallel_prompt_builders_keep_separate_locales(replyer, monkeypatch) -> None:
    kwargs = dict(chat_history=[], reply_message=None, reply_reason="中文参考")
    with use_locale("en-US"):
        japanese, normal = await asyncio.gather(
            asyncio.to_thread(replyer.generator._build_generation_messages, super_creative_mode=True, **kwargs),
            asyncio.to_thread(replyer.generator._build_generation_messages, super_creative_mode=False, **kwargs),
        )
        assert get_locale() == "en-US"
    assert "今回の返信は日本語で" in get_item_text(japanese[0])
    assert "中文参考" in get_item_text(japanese[-1])
    assert "今回の返信は日本語で" not in get_item_text(normal[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("language,word", [("ru-RU", "по-русски"), ("fr-FR", "en français")])
async def test_language_uses_same_replyer_for_translation(replyer, monkeypatch, language, word):
    monkeypatch.setattr(global_config.experimental, "super_creative_language", language)
    success, result = await replyer.generator.generate_reply_with_context(chat_history=[])
    assert success and result.text_fragments == ["月亮正在微笑。"]
    assert len(replyer.calls) == 2
    assert word in get_item_text(replyer.calls[0]["items"][0])
    assert "如果已经是中文，不用翻译。" in get_item_text(replyer.calls[1]["items"][0])
    assert replyer.calls[1]["options"].model_name == "actual-replyer"
    assert result.metrics.extra["replyer_attempt_count"] == 2
    assert result.metrics.extra["replyer_aggregate_total_tokens"] == 30


@pytest.mark.parametrize("locale", ["ru-RU", "fr-FR"])
def test_translated_templates_keep_chinese_structure(locale, tmp_path):
    names = ("reply_group", "reply_group_mai_replier", "reply_private", "reply_private_followup",
             "maisaka_replyer_document", "reply_attachments")
    with use_locale(locale):
        for name in names:
            original = load_prompt_template(name, locale="zh-CN", include_custom=False).template
            translated = load_reply_prompt(load_prompt, name)
            assert extract_prompt_placeholders(original) == extract_prompt_placeholders(translated)
            assert len(original.splitlines()) == len(translated.splitlines())
            assert translated != original
        # 与模板固定句相同的用户材料也必须原样保留，不能在填充后整体替换。
        material = "请注意把握聊天内容。"
        rendered = load_reply_prompt(load_prompt, "reply_attachments", attachments=material)
        assert rendered.startswith(material + "\n")
        custom_path = tmp_path / "zh-CN" / "reply_attachments.prompt"
        custom_path.parent.mkdir()
        original = load_prompt_template("reply_attachments", locale="zh-CN", include_custom=False).template
        custom_path.write_text("自定义首行\n" + original, encoding="utf-8")
        custom = load_reply_prompt(
            load_prompt, "reply_attachments", custom_prompts_root=tmp_path, attachments=material,
        )
        assert custom == "自定义首行\n" + rendered
        outdated_template = "旧自定义模板 {removed_name}"
        custom_path.write_text(outdated_template, encoding="utf-8")
        clear_prompt_cache()
        fallback = load_reply_prompt(
            load_prompt, "reply_attachments", custom_prompts_root=tmp_path, attachments=material,
        )
        assert fallback == rendered
        assert custom_path.read_text(encoding="utf-8") == outdated_template


@pytest.mark.parametrize("self_reply, shared_name, dedicated_name", [
    (False, "reply_private", "reply_private_mai_replier"),
    (True, "reply_private_followup", "reply_private_followup_mai_replier"),
])
def test_mai_replier_uses_dedicated_private_template(self_reply: bool, shared_name: str, dedicated_name: str) -> None:
    profile = PrivatePromptProfile()
    assert profile.select_chat_reply_template(self_reply=self_reply, mai_replier=False) == shared_name
    assert profile.select_chat_reply_template(self_reply=self_reply, mai_replier=True) == dedicated_name
    for locale in ("zh-CN", "en-US", "ja-JP"):
        shared = load_prompt_template(shared_name, locale=locale, include_custom=False)
        dedicated = load_prompt_template(dedicated_name, locale=locale, include_custom=False)
        assert dedicated.locale == locale
        assert extract_prompt_placeholders(dedicated.template) == extract_prompt_placeholders(shared.template) | {"reply_guidance"}



@pytest.mark.parametrize("profile", ["reply", "mai_replier"])
@pytest.mark.parametrize("is_group", [True, False])
@pytest.mark.parametrize("locale, style, expected, excluded", [
    ("zh-CN", "简短表达", "1-2句短句即可", "最好一次对一个话题"),
    ("zh-CN", "正常回复", "最好一次对一个话题", "1-2句短句即可"),
    ("zh-CN", "长回复", "可以针对问题做出较为详细的评论和说明。", "日常且口语化的回复"),
    ("en-US", "简短表达", "one or two short, conversational sentences", "one topic at a time"),
    ("en-US", "正常回复", "one topic at a time", "one or two short, conversational sentences"),
    ("en-US", "长回复", "You may comment on and explain the question in detail.", "conversational tone"),
    ("ja-JP", "简短表达", "短い一文か二文", "一度にひとつの話題"),
    ("ja-JP", "正常回复", "一度にひとつの話題", "短い一文か二文"),
    ("ja-JP", "长回复", "質問について詳しく意見を述べたり説明したりして構いません。", "日常的な話し言葉"),
])
def test_guidance_switches_in_each_message_structure(
    replyer, monkeypatch: pytest.MonkeyPatch, profile: str, is_group: bool,
    locale: str, style: str, expected: str, excluded: str,
) -> None:
    monkeypatch.setattr(global_config.personality, "reply_style", "configured-style")
    replyer.generator.chat_stream.is_group_session = is_group
    with use_locale(locale):
        items = replyer.generator._build_request_messages(
            chat_history=[], reply_message=None, reply_reason="", prompt_profile=profile,
            reply_tool_args={"reply_style": style},
        )
    # Mai Replier 的群聊与私聊在 User 模板中切换引导语，不向人设风格追加篇幅要求。
    assert len(items) == 2
    guidance_message = get_item_text(items[1])
    assert expected in guidance_message
    assert excluded not in guidance_message
    assert "configured-style" in guidance_message
    assert "configured-style\n本次篇幅" not in guidance_message


def test_mai_replier_private_followup_uses_guidance_without_fixed_short_reply(replyer, monkeypatch):
    generator = replyer.generator
    generator.chat_stream.is_group_session = False
    monkeypatch.setattr(generator, "_select_reply_prompt_name", lambda **kwargs: "reply_private_followup_mai_replier")
    monkeypatch.setattr(global_config.personality, "reply_style", "configured-style")
    with use_locale("zh-CN"):
        items = generator._build_request_messages(
            chat_history=[], reply_message=None, reply_reason="", prompt_profile="mai_replier",
            reply_tool_args={"reply_style": "长回复"},
        )
    user = get_item_text(items[1])
    assert "注意保持上下文的连贯性" in user
    assert "可以针对问题做出较为详细的评论和说明。" in user
    assert "尽量简短" not in user
    assert "不要回复的太有条理" not in user
    assert user.count("可以针对问题做出较为详细的评论和说明。") == 1






@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
@pytest.mark.parametrize("is_group, scene", [(True, "group"), (False, "private")])
def test_mai_replier_applies_custom_system_template(
    replyer, monkeypatch, tmp_path: Path, locale: str, is_group: bool, scene: str,
) -> None:
    name = f"reply_mai_replier_{scene}_system"
    builtin = load_prompt_template(name, locale=locale, include_custom=False).template
    assert builtin.strip() == "{identity}"
    custom_dir = tmp_path / locale
    custom_dir.mkdir()
    (custom_dir / f"{name}.prompt").write_text(builtin + "\ncustom-system-instruction", encoding="utf-8")

    def custom_load(prompt_name: str, **kwargs: Any) -> str:
        return load_prompt(prompt_name, custom_prompts_root=tmp_path, **kwargs)

    generator = replyer.generator
    generator.chat_stream.is_group_session = is_group
    monkeypatch.setattr(generator, "_load_prompt_func", custom_load)
    with use_locale(locale):
        items = generator._build_request_messages(
            chat_history=[], reply_message=None, reply_reason="", prompt_profile="mai_replier",
        )
    assert len(items) == 2
    assert isinstance(items[0], SystemMessageItem)
    assert "custom-system-instruction" in get_item_text(items[0])
    assert global_config.bot.nickname in get_item_text(items[0])
    assert isinstance(items[1], UserMessageItem)
    assert "custom-system-instruction" not in get_item_text(items[1])


@pytest.mark.parametrize("is_group, template", [(True, "reply_group"), (False, "reply_private")])
@pytest.mark.parametrize("style, think_level, instruction", [
    ("简短表达", 1, "1-2句短句即可"),
    ("正常回复", 1, "最好一次对一个话题"),
    ("长回复", 1, "可以针对问题做出较为详细的评论和说明。"),
    ("", 0, "1-2句短句即可"),
])
def test_chat_uses_one_user_template_for_all_lengths(
    replyer, monkeypatch: pytest.MonkeyPatch, is_group: bool, template: str,
    style: str, think_level: int, instruction: str,
) -> None:
    generator = replyer.generator
    generator.chat_stream.is_group_session = is_group
    load = Mock(wraps=generator._load_prompt)
    monkeypatch.setattr(generator, "_load_prompt", load)

    with use_locale("zh-CN"):
        items = generator._build_request_messages(
            chat_history=[], reply_message=None, reply_reason="", prompt_profile="reply",
            reply_tool_args={"reply_style": style}, think_level=think_level,
        )

    assert [call.args[0] for call in load.call_args_list if call.args[0] == template] == [
        template,
    ]
    assert get_item_text(items[-1]).count(instruction) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("super_creative", [False, True])
async def test_mai_replier_ignores_super_creative_mode(replyer, monkeypatch, super_creative):
    monkeypatch.setattr(global_config.experimental, "super_creative_mode", super_creative)
    replyer.state.model_info = ModelInfo(
        model_type="llm", name="mai-replier", model_identifier="mai_replier", api_provider="test-provider",
    )
    load = Mock(wraps=replyer.generator._load_prompt)
    monkeypatch.setattr(replyer.generator, "_load_prompt", load)
    replyer.responses[:] = [_response("直接输出中文")]
    with use_locale("zh-CN"):
        success, result = await replyer.generator.generate_reply_with_context(
            chat_history=[], reply_tool_args={"reply_style": "简短表达"},
        )
    assert success and result.text_fragments == ["直接输出中文"]
    assert [call.args[0] for call in load.call_args_list if call.args[0] == "reply_group_mai_replier"] == [
        "reply_group_mai_replier",
    ]
    assert len(replyer.calls) == 1
    assert "今回の返信" not in get_item_text(replyer.calls[0]["items"][0])
    assert "你正在群里聊天" in get_item_text(replyer.calls[0]["items"][1])
    assert result.selected_expression_ids == []
    assert result.metrics.extra["replyer_translation_count"] == 0
    assert result.metrics.extra["replyer_super_creative_mode"] is False


@pytest.mark.asyncio
async def test_classical_chinese_generates_then_translates_to_modern_chinese(replyer, monkeypatch):
    monkeypatch.setattr(global_config.experimental, "super_creative_language", "zh-classical")
    replyer.responses[:] = [_response("月色甚美，何不共赏？"), _response("月色真美，一起欣赏吧？")]
    with use_locale("en-US"):
        success, result = await replyer.generator.generate_reply_with_context(chat_history=[])
        assert get_locale() == "en-US"
    assert success and result.text_fragments == ["月色真美，一起欣赏吧？"]
    assert len(replyer.calls) == 2
    assert "中文文言文" in get_item_text(replyer.calls[0]["items"][0])
    assert "你正在群里聊天" in get_item_text(replyer.calls[0]["items"][1])
    translation = replyer.calls[1]["items"]
    assert len(translation) == 1 and isinstance(translation[0], UserMessageItem)
    assert "翻译成现代白话中文" in get_item_text(translation[0])
    assert "如果已经是中文，不用翻译。" not in get_item_text(translation[0])
    assert get_item_text(translation[0]).endswith("待翻译内容：月色甚美，何不共赏？")
    assert replyer.calls[1]["options"].model_name == "actual-replyer"


@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
@pytest.mark.parametrize(
    "template_name",
    ["reply_group", "reply_private", "reply_private_followup"],
)
def test_generic_reply_prompts_place_dynamic_blocks_after_dialogue_history(
    locale: str,
    template_name: str,
) -> None:
    clear_prompt_cache()
    with use_locale(locale):
        template = load_prompt_template(template_name).template

    assert template.count("{dialogue_prompt}") == 1
    dialogue_pos = template.index("{dialogue_prompt}")
    for dynamic_placeholder in ("{time_block}", "{extra_info_block}", "{expression_habits_block}"):
        assert dynamic_placeholder in template
        assert template.index(dynamic_placeholder) > dialogue_pos
