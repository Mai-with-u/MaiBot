from collections import deque
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, Optional, cast
from unittest.mock import AsyncMock

import asyncio
import json
import pytest
from pydantic import ValidationError

from src.chat.message_receive.message import SessionMessage
from src.cli.maisaka_cli_sender import CLI_PLATFORM_NAME
from src.common.data_models.image_data_model import MaiEmoji
from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.common.data_models.message_component_data_model import EmojiComponent, MessageSequence, TextComponent
from src.common.data_models.reply_generation_data_models import LLMCompletionResult, ReplyGenerationResult
from src.common.prompt_i18n import extract_prompt_placeholders, load_prompt_template
from src.config.model_configs import ModelInfo
from src.core.tooling import ToolSpec
from src.emoji_system import semantic_match
from src.emoji_system.emoji_manager import emoji_manager
from src.llm_models.model_client.base_client import ResponseRequest
from src.llm_models.payload_content.tool_option import ToolCall, ToolOption
from src.maisaka.builtin_tool import reply as reply_module
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext, PostProcessedReplyMessage
from src.maisaka.builtin_tool.reply import get_tool_spec
from src.maisaka.context.compaction import PlannerRequestSnapshot
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import SessionBackedMessage, ToolResultMediaMessage
from src.maisaka.reasoning_engine import MaisakaReasoningEngine
from src.maisaka.reply_supplement import (
    ReplySupplementPlan, SupplementResources, generate_reply_supplement, resolve_supplement,
)
from src.maisaka.runtime import MaisakaHeartFlowChatting


def _runtime_context(runtime: object, engine: Optional[MaisakaReasoningEngine] = None) -> BuiltinToolRuntimeContext:
    return BuiltinToolRuntimeContext(cast(MaisakaReasoningEngine, engine), cast(MaisakaHeartFlowChatting, runtime))


def _schema(spec: ToolSpec) -> Dict[str, Any]:
    schema = spec.parameters_schema
    if schema is None:
        raise AssertionError("工具声明缺少参数 schema")
    return schema


def _text(component: object) -> str:
    if not isinstance(component, TextComponent):
        raise AssertionError(f"期望文本组件，实际是 {type(component).__name__}")
    return component.text


def _emoji_bytes(component: object) -> bytes:
    if not isinstance(component, EmojiComponent):
        raise AssertionError(f"期望表情组件，实际是 {type(component).__name__}")
    return component.binary_data


@pytest.mark.parametrize("elapsed, recent_hashes, expected_weight", [
    (0, [], 0.2),
    (300, [], 0.6),
    (600, [], 1.0),
    (1200, [], 1.0),
    (-60, [], 0.2),
    (1200, ["recent"], 0.2),
    (1200, ["recent", "other"], 0.6),
    (60, ["recent", "other"], 0.28),
    (1200, ["other", "recent"], 0.2),
    (1200, ["other"] * 2, 1.0),
])
def test_semantic_selection_cooldown_recovers_and_excludes_poor_matches(
    monkeypatch, elapsed, recent_hashes, expected_weight,
):
    now = datetime(2026, 1, 1, 12)
    emojis = {
        "recent": SimpleNamespace(last_used_time=now - timedelta(seconds=elapsed)),
        "unused": SimpleNamespace(last_used_time=None),
        "irrelevant": SimpleNamespace(last_used_time=None),
    }

    def choose(candidates, *, weights, k):
        assert candidates == ["recent", "unused"]
        assert weights == pytest.approx([expected_weight, 1.0])
        assert k == 1
        return ["unused"]

    monkeypatch.setattr(semantic_match.random, "choices", choose)
    assert semantic_match._select_match(
        {"recent": 0.9, "unused": 0.9, "irrelevant": 0.5}, cast(Dict[str, MaiEmoji], emojis), now, recent_hashes,
    ) == "unused"


@pytest.mark.asyncio
async def test_context_emoji_uses_sticker_index_and_keeps_body_on_invalid_reference(monkeypatch):
    source = "tool_result:call_emoji:1"
    original = EmojiComponent(binary_hash="example", binary_data=b"emoji")
    message = ToolResultMediaMessage(
        raw_message=MessageSequence([TextComponent("caption"), original]),
        visible_text="caption", timestamp=datetime.now(), message_id=source, tool_call_id="call_emoji",
    )
    context = _runtime_context(SimpleNamespace(_chat_history=[message]))
    for index, expected_size in [(0, 2), (1, 1)]:
        items = await context.post_process_reply_message_items_async(
            "正文", {"attach_emoji": {"msg_id": to_display_message_id(source), "index": index}},
            skip_post_process=True,
        )
        assert len(items) == expected_size
        assert _text(items[0].sequence.components[0]) == "正文"
        if index == 0:
            assert _emoji_bytes(items[1].sequence.components[0]) == b"emoji"


@pytest.mark.asyncio
@pytest.mark.parametrize("reference, emotion, content", [
    ({"content": "猫在捂脸"}, "", "猫在捂脸"),
    (' {"emotion":"害羞","content":"猫在捂脸"} ', "害羞", "猫在捂脸"),
    ('{"emotion":"轻松认可","content":""}', "轻松认可", ""),
])
async def test_attach_emoji_routes_semantic_fields_to_their_indexes(monkeypatch, reference, emotion, content):
    emoji = EmojiComponent(binary_hash="example", binary_data=b"emoji")
    load = AsyncMock(return_value=emoji)
    monkeypatch.setattr(BuiltinToolRuntimeContext, "load_emoji_by_description", load)
    context = _runtime_context(SimpleNamespace(session_id="session"))

    items = await context.post_process_reply_message_items_async(
        "正文", {"attach_emoji": reference}, skip_post_process=True,
    )

    load.assert_awaited_once_with(emotion, "session", content=content)
    assert items[1].sequence.components == [emoji]


def test_attach_pic_description_only_sends_real_images():
    description = _schema(get_tool_spec())["properties"]["attach_pic"]["description"]
    assert "仅在需要实际发图" in description
    assert "省略表示不发图" in description


@pytest.mark.asyncio
async def test_attach_emoji_json_string_unpacks_emotion_and_content(monkeypatch):
    emoji = EmojiComponent(binary_hash="example", binary_data=b"emoji")
    load = AsyncMock(return_value=emoji)
    monkeypatch.setattr(BuiltinToolRuntimeContext, "load_emoji_by_description", load)
    context = _runtime_context(SimpleNamespace(session_id="session"))

    await context._resolve_emoji_attachment('{"emotion":"害羞","content":"捂脸偷看"}')

    load.assert_awaited_once_with("害羞", "session", content="捂脸偷看")


@pytest.mark.asyncio
async def test_removed_collage_index_cannot_attach_an_emoji():
    spec = get_tool_spec()
    emoji_schema = _schema(spec)["properties"]["attach_emoji"]
    assert all(option["type"] != "integer" for option in emoji_schema["anyOf"])

    context = _runtime_context(SimpleNamespace())
    items = await context.post_process_reply_message_items_async(
        "正文", {"attach_emoji": 1}, skip_post_process=True,
    )
    assert [_text(item.sequence.components[0]) for item in items] == ["正文"]


@pytest.mark.asyncio
async def test_supplement_exposes_reply_target_while_attachment_is_pending(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    target = SimpleNamespace(message_id="target")
    emoji = EmojiComponent(binary_hash="example", binary_data=b"emoji")

    async def load(*args, **kwargs):
        started.set()
        await release.wait()
        return emoji

    monkeypatch.setattr(BuiltinToolRuntimeContext, "load_emoji_by_description", load)
    plan = ReplySupplementPlan.model_validate({
        "msg_id": "target", "parts": [{"type": "reply"}, {"type": "emoji", "emotion": "开心"}],
    })
    resources = SupplementResources(
        messages=cast(Dict[str, SessionMessage], {"target": target}), pictures={}, allow_at=False, allow_quote=True,
        context_emojis={}, session_id="session",
    )
    supplement = resolve_supplement(plan, resources, {})
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert supplement.target_message is target
        assert not supplement.attachments.done()
    finally:
        release.set()
        assert await supplement.attachments == [None, emoji]


@pytest.mark.asyncio
async def test_backfill_persists_vectors_and_matching_only_embeds_the_query(monkeypatch, tmp_path):
    """Exercise indexing and matching with an over-limit VLM response."""
    monkeypatch.setattr(semantic_match, "_index_path", tmp_path / "emoji.sqlite3")
    monkeypatch.setattr(semantic_match, "_config_key", lambda: "config")
    monkeypatch.setattr(semantic_match, "_model_key", lambda _: "test")
    monkeypatch.setattr(semantic_match, "_backfill_cursor", 0)
    monkeypatch.setattr(semantic_match, "_BACKFILL_BATCH_SIZE", 1)
    monkeypatch.setattr(semantic_match.config_manager, "is_vlm_task_configured", lambda: True)
    emojis = [
        SimpleNamespace(file_hash="a", description="安慰", last_used_time=None),
        SimpleNamespace(file_hash="b", description="自嘲", last_used_time=None),
    ]
    analyze = AsyncMock(
        side_effect=[
            '{"emotion_tags":["安慰","温柔","鼓励","理解","关切","放松"],'
            '"content_tags":["猫","拥抱","毛毯","闭眼","尾巴","靠垫"]}',
            '{"emotion_tags":["自嘲"],"content_tags":["猫","捂脸"]}',
        ]
    )
    monkeypatch.setattr(semantic_match, "emoji_manager", SimpleNamespace(
        emojis=emojis, analyze_emoji_image=analyze, get_emoji_by_hash_from_db=lambda _: emojis[1],
        recent_emoji_hashes=deque(maxlen=semantic_match.RECENT_EMOJI_WINDOW),
    ))

    async def embed(label):
        return SimpleNamespace(
            embedding={
                "安慰、温柔、鼓励、理解、关切": [0.6, 0.8],
                "猫、捂脸": [0, 1],
            }.get(label, [1, 0])
        )

    client = SimpleNamespace(embed_text=AsyncMock(side_effect=embed))
    monkeypatch.setattr(semantic_match, "EmbeddingServiceClient", lambda **_: client)
    with pytest.raises(ValueError, match="没有完成所需维度向量索引"):
        await semantic_match.match_emoji_description("轻松地自嘲", "session")
    client.embed_text.assert_not_awaited()

    await semantic_match.backfill_emoji_index()
    assert [call.args[0] for call in client.embed_text.await_args_list] == [
        "猫、拥抱、毛毯、闭眼、尾巴",
        "安慰、温柔、鼓励、理解、关切",
    ]
    content_tags = semantic_match.get_emoji_tags("a")
    assert content_tags is not None
    assert content_tags.content_tags == ["猫", "拥抱", "毛毯", "闭眼", "尾巴"]

    # 模拟注册提交后排队，第二张图无需等下一轮定时维护。
    semantic_match.schedule_emoji_index("b")
    await asyncio.sleep(0)
    await semantic_match._pending["b"]
    emotion_tags = semantic_match.get_emoji_tags("b")
    assert emotion_tags is not None
    assert emotion_tags.emotion_tags == ["自嘲"]
    client.embed_text.reset_mock()
    await semantic_match.backfill_emoji_index()
    assert await semantic_match.match_emoji_description("轻松地自嘲", "session") == "b"
    client.embed_text.assert_awaited_once_with("轻松地自嘲")
    client.embed_text.reset_mock()
    assert await semantic_match.match_emoji_description("", "session", content="猫抱在一起") == "a"
    client.embed_text.assert_awaited_once_with("猫抱在一起")
    client.embed_text.reset_mock()
    both_started = asyncio.Event()
    started = set()

    async def embed_together(text):
        started.add(text)
        if len(started) == 2:
            both_started.set()
        await both_started.wait()
        return await embed(text)

    client.embed_text.side_effect = embed_together
    assert await asyncio.wait_for(
        semantic_match.match_emoji_description("轻松地自嘲", "session", content="猫抱在一起"), timeout=2,
    ) == "a"
    assert [call.args[0] for call in client.embed_text.await_args_list] == ["轻松地自嘲", "猫抱在一起"]
    assert analyze.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        (
            '{"emotion_tags":["开心","惊喜","俏皮","撒娇","自嘲","得意"],'
            '"content_tags":[" 猫 ","猫"," ","一二三四五六七八九十一二三四五六七八九十甲","捂脸","尾巴","爪子","地毯","椅子"]}',
            (["开心", "惊喜", "俏皮", "撒娇", "自嘲"], ["猫", "捂脸", "尾巴", "爪子", "地毯"]),
        ),
        ('{"emotion_tags":[],"content_tags":[" ","一二三四五六七八九十一二三四五六七八九十甲"]}', None),
        ('{"emotion_tags":[],"content_tags":["猫","捂脸","尾巴","爪子","地毯",1]}', None),
        ('{"emotion_tags":[],"content_tags":["猫",]}', None),
    ],
)
async def test_backfill_trims_extra_model_tags_and_rejects_invalid_tags(monkeypatch, tmp_path, raw_tags, expected):
    """Save normalized model tags only when the JSON and tag values are valid."""
    monkeypatch.setattr(semantic_match, "_index_path", tmp_path / "emoji.sqlite3")
    monkeypatch.setattr(semantic_match, "_config_key", lambda: None)
    monkeypatch.setattr(semantic_match, "_backfill_cursor", 0)
    monkeypatch.setattr(semantic_match.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(
        semantic_match,
        "emoji_manager",
        SimpleNamespace(
            emojis=[SimpleNamespace(file_hash="test")],
            analyze_emoji_image=AsyncMock(return_value=raw_tags),
        ),
    )

    await semantic_match.backfill_emoji_index()

    tags = semantic_match.get_emoji_tags("test")
    if expected is None:
        assert tags is None
    else:
        assert tags is not None
        assert (tags.emotion_tags, tags.content_tags) == expected


def _context_emoji_message(message_id: str, emoji_hash: str, source_kind: str) -> SessionBackedMessage:
    original = SimpleNamespace(
        session_id="session", is_notify=False, message_id=message_id, timestamp=datetime(2026, 1, 1),
        platform="qq", message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=f"sender-{message_id}")),
    )
    return SessionBackedMessage.from_session_message(
        cast(SessionMessage, original), raw_message=MessageSequence([EmojiComponent(binary_hash=emoji_hash)]),
        visible_text=message_id, source_kind=source_kind,
    )


@pytest.mark.asyncio
async def test_reply_supplement_sets_tool_choice_none_and_strips_tools_on_tool_call_retry(monkeypatch):
    tool = ToolOption(name="reply", description="send a reply", parameters_schema_override={"type": "object"})
    request = ResponseRequest(
        model_info=ModelInfo(name="model", model_type="llm", model_identifier="any-model", api_provider="provider"),
        context_items=[], tool_options=[tool],
    )
    snapshot = PlannerRequestSnapshot(request=request, history=())
    seen: list[ResponseRequest] = []

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs

        async def generate_response_from_snapshot(self, incoming: ResponseRequest) -> LLMResponseResult:
            seen.append(incoming)
            if len(seen) == 1:
                return LLMResponseResult.from_portable_output(
                    tool_calls=[ToolCall(call_id="call-1", func_name="reply", args={"chat_anlyze": "局面"})],
                )
            return LLMResponseResult.from_portable_output(
                response=json.dumps({"msg_id": None, "parts": [{"type": "reply"}]}),
            )

    monkeypatch.setattr("src.maisaka.reply_supplement.LLMServiceClient", FakeClient)
    monkeypatch.setattr("src.maisaka.reply_supplement.request_snapshots_suppressed", lambda: True)
    supplement = await generate_reply_supplement(snapshot, "打招呼", "session", False)

    assert len(seen) == 2
    assert seen[0].tool_choice == "none"
    assert [option.name for option in seen[0].tool_options or []] == ["reply"]
    assert seen[1].tool_options == []
    assert isinstance(supplement.plan, ReplySupplementPlan)
    assert [part.type for part in supplement.plan.parts] == ["reply"]


@pytest.mark.asyncio
async def test_execute_reply_preserves_text_when_supplement_fails(monkeypatch):
    warnings: list[str] = []

    def warning(message: str, *args: object, **kwargs: object) -> None:
        del kwargs
        warnings.append(message % args if args else message)

    async def generate_reply_with_context(**kwargs):
        del kwargs
        return True, ReplyGenerationResult(
            success=True, completion=LLMCompletionResult(response_text="已经生成的正文"),
        )

    async def post_process(reply_text: str, attachments=None, **kwargs):
        del attachments, kwargs
        return [PostProcessedReplyMessage(MessageSequence([TextComponent(reply_text)]))]

    monkeypatch.setattr(reply_module, "get_reply_extensions", lambda context=None: {})
    monkeypatch.setattr(reply_module, "render_cli_message", lambda segment: None)
    monkeypatch.setattr(
        reply_module, "_invoke_before_post_process_hook",
        AsyncMock(side_effect=lambda tool_ctx, reply_text, target_message_id, reply_tool_args: (
            reply_text, {"skip_post_process": True, "enable_splitter": False, "enable_chinese_typo": False},
        )),
    )
    monkeypatch.setattr(reply_module.logger, "warning", warning)
    monkeypatch.setattr(
        reply_module.replyer_manager, "get_replyer",
        lambda **kwargs: SimpleNamespace(generate_reply_with_context=generate_reply_with_context),
    )

    async def supplement_runner():
        raise ValueError("回复补充器不得调用工具")

    runtime = SimpleNamespace(
        session_id="session", log_prefix="[test]", _chat_history=[],
        _update_stage_status=lambda *args: None, record_planner_reply=lambda: None,
        build_reply_history=AsyncMock(),
        chat_stream=SimpleNamespace(
            platform=CLI_PLATFORM_NAME, is_group_session=False, group_id="", user_id="user", account_id="bot",
        ),
    )
    tool_ctx = SimpleNamespace(
        runtime=runtime, post_process_reply_message_items_async=post_process,
        append_guided_reply_to_chat_history=lambda text: None,
        build_success_result=BuiltinToolRuntimeContext.build_success_result,
        build_failure_result=BuiltinToolRuntimeContext.build_failure_result,
    )
    result = await reply_module._execute_reply(
        cast(BuiltinToolRuntimeContext, tool_ctx), {"chat_anlyze": "对方在等回复"}, call_id="call-1", bot_user_id="bot",
        start_attachment_resolution=lambda attachments: (_ for _ in ()).throw(AssertionError(attachments)),
        supplement_runner=supplement_runner,
    )

    assert result.success
    assert result.structured_content["reply_text"] == "已经生成的正文"
    assert result.structured_content["send_results"][0]["success"] is True
    assert any("回复补充器执行失败，跳过补充附件并保留已生成回复正文" in item for item in warnings)
    assert any("回复补充器不得调用工具" in item for item in warnings)


def test_supplement_resources_excludes_bot_own_and_recent_emojis(monkeypatch):
    monkeypatch.setattr(emoji_manager, "recent_emoji_hashes", ["recent-hash"])
    bot_message = _context_emoji_message("bot-emoji", "bot-hash", "guided_reply")
    recent_message = _context_emoji_message("recent-emoji", "recent-hash", "user")
    fresh_message = _context_emoji_message("fresh-emoji", "fresh-hash", "user")
    snapshot = PlannerRequestSnapshot(
        request=cast(ResponseRequest, SimpleNamespace()), history=(bot_message, recent_message, fresh_message),
    )

    resources = SupplementResources.capture(snapshot, "session", False)

    assert list(resources.context_emojis) == ["fresh-emoji"]
    assert [emoji.binary_hash for emoji in resources.context_emojis["fresh-emoji"]] == ["fresh-hash"]


def test_select_match_expands_candidates_when_top1_is_on_cooldown():
    now = datetime(2026, 1, 1, 12)
    emojis = {
        "top": SimpleNamespace(last_used_time=now - timedelta(seconds=10)),
        "second": SimpleNamespace(last_used_time=None),
        "border": SimpleNamespace(last_used_time=None),
        "far": SimpleNamespace(last_used_time=None),
    }
    scores = {"top": 0.45, "second": 0.33, "border": 0.30, "far": 0.20}
    assert semantic_match._MATCH_SCORE_WINDOW == 0.1
    assert {semantic_match._select_match(scores, cast(Dict[str, MaiEmoji], emojis), now, []) for _ in range(20)} == {"top"}

    seen = {semantic_match._select_match(scores, cast(Dict[str, MaiEmoji], emojis), now, ["top"]) for _ in range(200)}
    assert "second" in seen
    assert "top" in seen
    assert "border" not in seen
    assert "far" not in seen


@pytest.mark.parametrize("locale,source_limit", [
    ("zh-CN", "仅当明确要复读"),
    ("en-US", "only when you explicitly want to echo"),
    ("ja-JP", "復唱"),
])
def test_reply_supplement_prompts_keep_placeholders_and_prefer_semantic_emoji(locale, source_limit):
    template = load_prompt_template("reply_supplement", locale=locale, include_custom=False).template
    assert {"guidance", "resources", "schema"} <= extract_prompt_placeholders(template)
    rendered = template.format(guidance="g", resources="r", schema="s")
    assert '{"type":"reply"}' in rendered
    assert '{"type":"emoji","emotion":"...","content":"..."}' in rendered
    assert source_limit in rendered


@pytest.mark.asyncio
async def test_execute_reply_preserves_text_when_supplement_fails_during_resolve_reply_target(monkeypatch):
    warnings: list[str] = []
    runner_calls = 0
    fallback_target = SimpleNamespace(
        message_id="m-fallback",
        timestamp=datetime(2026, 1, 1, 12),
        platform=CLI_PLATFORM_NAME,
        session_id="session",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user", user_nickname="用户", user_cardname="")),
    )
    resolved_targets: list[object] = []

    def warning(message: str, *args: object, **kwargs: object) -> None:
        del kwargs
        warnings.append(message % args if args else message)

    async def generate_reply_with_context(**kwargs):
        resolve_reply_target = kwargs["resolve_reply_target"]
        assert resolve_reply_target is not None
        resolved_targets.append(await resolve_reply_target())
        return True, ReplyGenerationResult(
            success=True, completion=LLMCompletionResult(response_text="正文照常发出"),
        )

    async def post_process(reply_text: str, attachments=None, **kwargs):
        del attachments, kwargs
        return [PostProcessedReplyMessage(MessageSequence([TextComponent(reply_text)]))]

    async def supplement_runner():
        nonlocal runner_calls
        runner_calls += 1
        raise ValueError("ValidationError: parts.0.reply.content Extra inputs are not permitted")

    monkeypatch.setattr(reply_module, "get_reply_extensions", lambda context=None: {})
    monkeypatch.setattr(reply_module, "render_cli_message", lambda segment: None)
    monkeypatch.setattr(
        reply_module, "_invoke_before_post_process_hook",
        AsyncMock(side_effect=lambda tool_ctx, reply_text, target_message_id, reply_tool_args: (
            reply_text, {"skip_post_process": True, "enable_splitter": False, "enable_chinese_typo": False},
        )),
    )
    monkeypatch.setattr(reply_module.logger, "warning", warning)
    monkeypatch.setattr(
        reply_module.replyer_manager, "get_replyer",
        lambda **kwargs: SimpleNamespace(generate_reply_with_context=generate_reply_with_context),
    )

    runtime = SimpleNamespace(
        session_id="session", log_prefix="[test]", _chat_history=[],
        _update_stage_status=lambda *args: None, record_planner_reply=lambda: None,
        build_reply_history=AsyncMock(),
        chat_stream=SimpleNamespace(
            platform=CLI_PLATFORM_NAME, is_group_session=False, group_id="", user_id="user", account_id="bot",
        ),
    )
    tool_ctx = SimpleNamespace(
        runtime=runtime, post_process_reply_message_items_async=post_process,
        append_guided_reply_to_chat_history=lambda text: None,
        build_success_result=BuiltinToolRuntimeContext.build_success_result,
        build_failure_result=BuiltinToolRuntimeContext.build_failure_result,
    )
    result = await reply_module._execute_reply(
        cast(BuiltinToolRuntimeContext, tool_ctx),
        {"msg_id": "m-fallback", "chat_anlyze": "对方在等回复"}, call_id="call-2", bot_user_id="bot",
        target_message=cast(SessionMessage, fallback_target),
        start_attachment_resolution=lambda attachments: (_ for _ in ()).throw(AssertionError(attachments)),
        supplement_runner=supplement_runner,
    )

    assert result.success
    assert resolved_targets == [fallback_target]
    assert runner_calls == 1
    assert result.structured_content["reply_text"] == "正文照常发出"
    assert result.structured_content["send_results"][0]["success"] is True
    assert len([item for item in warnings if "回复补充器执行失败" in item]) == 1


def test_reply_node_strips_extra_fields_while_keeping_strict_schema():
    schema = ReplySupplementPlan.model_json_schema()
    assert schema["$defs"]["ReplyNode"]["additionalProperties"] is False

    plan = ReplySupplementPlan.model_validate({
        "msg_id": None,
        "parts": [
            {"type": "reply", "content": "模型误塞正文", "description": "误塞描述", "index": 0},
            {"type": "emoji", "emotion": "开心", "content": "点头"},
        ],
    })
    assert [part.type for part in plan.parts] == ["reply", "emoji"]
    assert plan.parts[0].model_dump() == {"type": "reply"}

    plan = ReplySupplementPlan.model_validate({
        "parts": [
            {"type": "reply"},
            {"type": "pic", "source": "m1", "index": 0, "unexpected": "x"},
        ],
    })
    assert plan.msg_id is None
    assert plan.parts[1].model_dump() == {"type": "pic", "source": "m1", "index": 0}

    with pytest.raises(ValidationError):
        ReplySupplementPlan.model_validate({
            "msg_id": None,
            "parts": [
                {"type": "reply"},
                {"type": "pic", "source": "m1", "index": "0"},
            ],
        })
