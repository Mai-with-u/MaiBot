"""近期业务层修复（Planner 熔断、回复补充器、附件参数解包、图片描述补偿、模型兼容层）属性测试。"""

from __future__ import annotations

from datetime import datetime
from ipaddress import IPv4Address
from types import SimpleNamespace
from typing import Any, Dict, List, cast

import json
import random

from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChoiceDelta
from pydantic import ValidationError
import pytest

from src.chat.message_receive.message import SessionMessage
from src.common import network_security
from src.common.data_models.message_component_data_model import (
    EmojiComponent,
    ImageComponent,
    MessageSequence,
)
from src.config.config import global_config
from src.config.model_configs import ReasoningParseMode, ToolArgumentParseMode
from src.core.tooling import ToolInvocation, ToolSpec
from src.emoji_system.emoji_manager import emoji_manager
from src.llm_models.exceptions import EmptyResponseException
from src.llm_models.model_client.base_client import ResponseRequest
from src.llm_models.payload_content.tool_option import ToolDefinitionInput
from src.llm_models.model_client.openai_client import (
    _OpenAIStreamAccumulator,
    _default_normal_response_parser,
)
from src.llm_models.openai_compat import (
    normalize_openai_base_url,
    validate_image_embedding_transport,
)
from src.maisaka import reply_supplement as reply_supplement_module
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.builtin_tool.reply import _normalize_reply_arguments, get_tool_spec
from src.maisaka.context.compaction import PlannerRequestSnapshot
from src.maisaka.context.messages import SessionBackedMessage
from src.maisaka.reasoning_engine import (
    MAX_IDENTICAL_TOOL_CALLS_PER_TURN,
    MaisakaReasoningEngine,
    _canonical_tool_call_key,
    _tool_definition_name,
)
from src.maisaka.reply_supplement import EmojiNode, ReplySupplementPlan, SupplementResources
from src.maisaka.tool_discovery import (
    TOOL_LOADED_INSTRUCTION,
    TOOL_LOADED_TOP_LEVEL_INSTRUCTION,
    build_tool_search_result,
    search_tool_specs,
)
from src.services import memory_flow_service as memory_flow_module


# ============================================================================
# 1. 1df7312ba: Planner 重复工具调用熔断与工具发现属性测试
# ============================================================================


def _random_json_value(rng: random.Random, depth: int = 0) -> Any:
    if depth >= 3:
        return rng.choice(
            [
                rng.randint(-500, 500),
                round(rng.uniform(-50.0, 50.0), 3),
                rng.choice([True, False, None]),
                f"文本_{rng.randint(1, 999)}",
            ]
        )
    kind = rng.randrange(5)
    if kind in (0, 1):
        keys = [f"k_{idx}_{rng.choice(['a', '中', 'z'])}" for idx in range(rng.randint(1, 4))]
        rng.shuffle(keys)
        return {k: _random_json_value(rng, depth + 1) for k in keys}
    if kind == 2:
        return [_random_json_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return _random_json_value(rng, 3)


def _permute_nested_dicts(value: Any, rng: random.Random) -> Any:
    if isinstance(value, dict):
        items = [(k, _permute_nested_dicts(v, rng)) for k, v in value.items()]
        rng.shuffle(items)
        return dict(items)
    if isinstance(value, list):
        return [_permute_nested_dicts(item, rng) for item in value]
    return value


def test_pbt_canonical_tool_call_key_permutation_invariance_and_collision_resistance() -> None:
    """任意嵌套字典键顺序重排生成完全一致的规范化键，而参数值变更必定改变规范化键。"""

    rng = random.Random(2026120501)
    for step in range(120):
        base_args = {
            "query": f"查询_{step}",
            "nested": _random_json_value(rng),
            "limit": rng.randint(1, 20),
        }
        permuted_args = _permute_nested_dicts(base_args, rng)
        key_base = _canonical_tool_call_key("query_memory", base_args)
        key_perm = _canonical_tool_call_key("query_memory", permuted_args)
        assert key_base == key_perm

        mutated_args = _permute_nested_dicts(base_args, rng)
        mutated_args["limit"] = base_args["limit"] + 1
        assert _canonical_tool_call_key("query_memory", mutated_args) != key_base
        assert _canonical_tool_call_key("web_search", base_args) != key_base


def test_pbt_repeat_guard_state_machine_and_forced_reply_tool_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """相同规范化参数非回复工具在第 1..2 次放行、第 >=3 次熔断；reply 与 wait 永不熔断。"""

    rng = random.Random(2026120502)
    tool_pool = ["query_memory", "web_search", "tool_search", "reply", "wait"]
    all_defs: List[ToolDefinitionInput] = [{"name": name} for name in tool_pool]

    for seed_round in range(30):
        passive_mode = bool(seed_round % 2)
        monkeypatch.setattr(global_config.experimental, "passive_replyer", passive_mode)
        runtime = SimpleNamespace(log_prefix="[pbt]")
        engine = MaisakaReasoningEngine(runtime)  # type: ignore[arg-type]

        expected_counts: Dict[tuple[str, str], int] = {}
        expected_forced = False

        for call_idx in range(45):
            tool_name = rng.choice(tool_pool)
            arg_variant = rng.randint(0, 2)
            raw_args = {
                "slot_b": arg_variant,
                "slot_a": {"tag": f"v{arg_variant}", "lang": "zh"},
            }
            if rng.random() < 0.5:
                raw_args = _permute_nested_dicts(raw_args, rng)

            invocation = ToolInvocation(
                tool_name=tool_name,
                arguments=raw_args,
                call_id=f"c-{call_idx}",
                session_id="sess",
                stream_id="sess",
            )
            blocked = engine._block_repeated_tool_call(invocation)

            if tool_name in {"reply", "wait"}:
                assert blocked is None
            else:
                canon = _canonical_tool_call_key(tool_name, raw_args)
                expected_counts[canon] = expected_counts.get(canon, 0) + 1
                if expected_counts[canon] <= MAX_IDENTICAL_TOOL_CALLS_PER_TURN:
                    assert blocked is None
                else:
                    expected_forced = True
                    assert blocked is not None
                    assert blocked.success is False
                    assert tool_name in blocked.content
                    assert "请勿重复查询" in blocked.content

            assert engine._force_reply_without_tools is expected_forced
            limited = engine._limit_tools_for_forced_reply(all_defs)
            if not expected_forced:
                assert limited == all_defs
            elif passive_mode:
                assert limited == []
            else:
                assert [_tool_definition_name(d) for d in limited] == ["reply", "wait"]


def test_pbt_tool_discovery_ranking_limit_and_schema_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具检索满足空查询置空、精确命中置顶、limit 截断以及返回 schema 深拷贝隔离。"""

    rng = random.Random(2026120503)
    specs = [
        ToolSpec(
            name=f"plugin_tool_{idx}",
            description=f"用于处理域 {idx % 5} 的扩展查询工具 alpha_{idx}",
            parameters_schema={"type": "object", "properties": {"q": {"type": "string", "enum": ["a", "b"]}}},
            provider_name="plugin",
            provider_type="plugin",
        )
        for idx in range(18)
    ]

    for ws in ["", "   ", "\n\t  "]:
        assert search_tool_specs(specs, ws, limit=5) == []

    for _ in range(40):
        target = rng.choice(specs)
        limit = rng.randint(1, 6)
        hits = search_tool_specs(specs, f"  {target.name.upper()}  ", limit=limit)
        assert 1 <= len(hits) <= limit
        assert hits[0].name == target.name

        inject_top = rng.choice([True, False])
        monkeypatch.setattr(global_config.capabilities, "tool_search_inject_top_level", inject_top)
        payload = build_tool_search_result(target.name, hits, [hits[0].name])
        assert payload["status"] == "loaded"
        assert payload["instruction"] == (
            TOOL_LOADED_TOP_LEVEL_INSTRUCTION if inject_top else TOOL_LOADED_INSTRUCTION
        )
        assert payload["matched_tool_names"] == [s.name for s in hits]

        payload["tools"][0]["parameters"]["properties"]["q"]["enum"].append("mutated")
        assert target.parameters_schema is not None
        assert target.parameters_schema["properties"]["q"]["enum"] == ["a", "b"]

    empty_payload = build_tool_search_result("nonexistent_xyz", [], [])
    assert empty_payload["status"] == "not_found"
    assert empty_payload["tools"] == []


# ============================================================================
# 2. 3333028d7: 回复补充器编排单 reply 约束与防表情包回声采集属性测试
# ============================================================================


def test_pbt_emoji_node_and_supplement_plan_strict_invariants() -> None:
    """EmojiNode 严格区分语义/上下文互斥模式，ReplySupplementPlan 要求 parts 长度在 [1, 16] 且恰含 1 个 reply。"""

    rng = random.Random(2026120504)

    for _ in range(100):
        use_desc = rng.choice([None, "开心", "   "])
        use_emotion = rng.choice([None, "害羞", " \t "])
        use_content = rng.choice([None, "猫猫捂脸", ""])
        use_source = rng.choice([None, "m1", "   "])
        use_index = rng.choice([None, 0, 2, -1])

        raw_node: Dict[str, Any] = {"type": "emoji"}
        if use_desc is not None:
            raw_node["description"] = use_desc
        if use_emotion is not None:
            raw_node["emotion"] = use_emotion
        if use_content is not None:
            raw_node["content"] = use_content
        if use_source is not None:
            raw_node["source"] = use_source
        if use_index is not None:
            raw_node["index"] = use_index

        has_min_len_violation = any(
            v is not None and len(v) == 0 for v in (use_desc, use_emotion, use_content, use_source)
        ) or (use_index is not None and use_index < 0)
        is_semantic = any(v is not None for v in (use_desc, use_emotion, use_content))

        expected_valid = not has_min_len_violation and (
            (
                is_semantic
                and use_source is None
                and use_index is None
                and not (use_desc is not None and (use_emotion is not None or use_content is not None))
                and all(v is None or bool(v.strip()) for v in (use_desc, use_emotion, use_content))
            )
            or (not is_semantic and use_source is not None and bool(use_source.strip()))
        )

        if expected_valid:
            node = EmojiNode.model_validate(raw_node)
            assert node.is_semantic is is_semantic
        else:
            with pytest.raises(ValidationError):
                EmojiNode.model_validate(raw_node)

    for _ in range(100):
        total_parts = rng.randint(0, 18)
        reply_count = rng.randint(0, min(4, total_parts)) if total_parts > 0 else 0
        parts: List[Dict[str, Any]] = [{"type": "reply"} for _ in range(reply_count)]
        while len(parts) < total_parts:
            filler_kind = rng.randrange(3)
            if filler_kind == 0:
                parts.append({"type": "at", "msg_id": f"m_{rng.randint(1, 9)}"})
            elif filler_kind == 1:
                parts.append({"type": "pic", "source": f"m_{rng.randint(1, 9)}", "index": rng.randint(0, 2)})
            else:
                parts.append({"type": "emoji", "emotion": "开心", "content": "点头"})
        rng.shuffle(parts)

        should_succeed = (1 <= total_parts <= 16) and (reply_count == 1)
        payload = {"msg_id": None, "parts": parts}
        if should_succeed:
            plan = ReplySupplementPlan.model_validate(payload)
            assert len(plan.parts) == total_parts
        else:
            with pytest.raises(ValidationError):
                ReplySupplementPlan.model_validate(payload)


def test_pbt_supplement_resources_capture_excludes_bot_self_guided_reply_and_recent_emojis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SupplementResources.capture 绝不把 guided_reply、bot 自身消息或近期已发表情纳入 context_emojis。"""

    rng = random.Random(2026120505)
    bot_user_ids = {"bot_qq_1", "bot_qq_2"}
    monkeypatch.setattr(
        reply_supplement_module,
        "is_bot_self",
        lambda platform, user_id: platform == "qq" and user_id in bot_user_ids,
    )

    for _ in range(40):
        recent_hashes = [f"hash_{rng.randint(0, 7)}" for _ in range(rng.randint(0, 4))]
        recent_set = set(recent_hashes)
        monkeypatch.setattr(emoji_manager, "recent_emoji_hashes", recent_hashes)

        history: List[SessionBackedMessage] = []
        expected_emojis: Dict[str, List[str]] = {}
        expected_messages: set[str] = set()

        for idx in range(rng.randint(4, 14)):
            msg_id = f"msg_{idx}"
            same_session = rng.random() < 0.8
            is_notify = rng.random() < 0.15
            source_kind = rng.choice(["user", "user", "guided_reply"])
            sender_id = rng.choice(["user_a", "user_b", "bot_qq_1"])
            sticker_hashes = [f"hash_{rng.randint(0, 11)}" for _ in range(rng.randint(0, 3))]
            has_image = rng.random() < 0.3

            components: List[Any] = [EmojiComponent(binary_hash=h) for h in sticker_hashes]
            if has_image:
                components.append(ImageComponent(binary_hash=f"img_{idx}"))
            if not components:
                components.append(EmojiComponent(binary_hash=f"hash_{rng.randint(0, 11)}"))
                sticker_hashes = [components[0].binary_hash]

            original = SimpleNamespace(
                session_id="sess_main" if same_session else "sess_other",
                is_notify=is_notify,
                message_id=msg_id,
                timestamp=datetime(2026, 12, 5, 12, 0, 0),
                platform="qq",
                message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=sender_id)),
            )
            backed = SessionBackedMessage.from_session_message(
                cast(SessionMessage, original),
                raw_message=MessageSequence(components),
                visible_text=msg_id,
                source_kind=source_kind,
            )
            history.append(backed)

            if not same_session or is_notify:
                continue
            expected_messages.add(msg_id)
            if source_kind == "guided_reply" or sender_id in bot_user_ids:
                continue
            allowed = [h for h in sticker_hashes if h not in recent_set]
            if allowed:
                expected_emojis[msg_id] = allowed

        snapshot = PlannerRequestSnapshot(request=cast(ResponseRequest, SimpleNamespace()), history=tuple(history))
        captured = SupplementResources.capture(snapshot, "sess_main", is_group=True)

        assert set(captured.messages.keys()) == expected_messages
        actual_emojis = {
            mid: [item.binary_hash for item in items]
            for mid, items in captured.context_emojis.items()
        }
        assert actual_emojis == expected_emojis


# ============================================================================
# 3. a149011c7: attach_emoji JSON 字符串解包幂等性与 reply 参数双层包裹归一化属性测试
# ============================================================================


def test_pbt_normalize_emoji_attachment_reference_unwrapping_and_idempotence() -> None:
    """序列化 JSON 对象字符串自动解包为 dict 且满足幂等性 f(f(x)) == f(x)，畸形花括号串快速报错。"""

    rng = random.Random(2026120506)
    normalize = BuiltinToolRuntimeContext._normalize_emoji_attachment_reference

    for idx in range(100):
        if idx % 2 == 0:
            obj: Dict[str, Any] = {
                "emotion": f"情绪_{rng.randint(1, 50)}",
                "content": f"猫猫动作_{rng.randint(1, 50)}",
            }
        else:
            obj = {"msg_id": f"m_{rng.randint(1, 99)}", "index": rng.randint(0, 4)}

        pad_left = rng.choice(["", " ", "  \n\t"])
        pad_right = rng.choice(["", " ", "\t\n  "])
        serialized = f"{pad_left}{json.dumps(obj, ensure_ascii=False)}{pad_right}"

        unwrapped = normalize(serialized)
        assert unwrapped == obj
        assert normalize(unwrapped) == unwrapped

        plain_emotion = f"轻松调侃_{idx}"
        assert normalize(plain_emotion) == plain_emotion
        assert normalize(normalize(plain_emotion)) == plain_emotion

    for malformed in ["{bad json}", "{1: 2}"]:
        with pytest.raises(ValueError, match="JSON 对象无法解析"):
            normalize(malformed)


def test_pbt_normalize_reply_arguments_and_slot_separation() -> None:
    """reply 顶层单键 arguments JSON 对象字符串自动解包，正常多键原样保留，畸形单键精确返回结构错误。"""

    rng = random.Random(2026120507)
    spec = get_tool_spec()
    assert spec.parameters_schema is not None
    props = spec.parameters_schema["properties"]
    assert "chat_anlyze" in props
    assert "reply_intent" in props

    for idx in range(80):
        inner = {
            "chat_anlyze": f"局面分析_{idx}",
            "reply_intent": f"回复意图_{idx}",
            "after_reply": rng.choice(["wait", "continue"]),
        }
        serialized = json.dumps(inner, ensure_ascii=False)
        if rng.random() < 0.35:
            serialized = f"```json\n{serialized}\n```"

        unwrapped, err = _normalize_reply_arguments({"arguments": serialized})
        assert err == ""
        assert unwrapped == inner

        direct, direct_err = _normalize_reply_arguments(dict(inner))
        assert direct_err == ""
        assert direct == inner

    for bad_wrapped in [123, None, ["a"], "[1, 2, 3]", '"just_a_string"', "{broken_json"]:
        _, err = _normalize_reply_arguments({"arguments": bad_wrapped})
        assert err.startswith("reply 工具参数结构错误")


# ============================================================================
# 4. 21f1bdfdd: 图片描述补偿同会话合并锚点与摘要游标保护属性测试
# ============================================================================


@pytest.mark.asyncio
async def test_pbt_image_description_compensation_multi_chat_anchor_and_cursor_invariants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """随机多会话图片描述补偿：未越过游标零重跑，已覆盖同会话仅以最大 occurred_at 合并触发一次，全量完成回执。"""

    for seed in range(25):
        rng = random.Random(2026120510 + seed)
        chat_cursors = {
            f"chat_{c}": rng.choice([0, 15, 40, 80])
            for c in range(rng.randint(2, 5))
        }

        states = memory_flow_module.memory_automation_service.chat_summary_writeback._states
        for cid, cursor in chat_cursors.items():
            states[cid] = memory_flow_module.ChatSummaryWritebackState(last_trigger_message_count=cursor)

        def make_metadata_store(cursors: Dict[str, int]) -> Any:
            class _MetadataStore:
                @staticmethod
                def get_summary_checkpoint_count(requested_chat_id: str) -> int:
                    return cursors[requested_chat_id]

            return _MetadataStore()

        store_instance = make_metadata_store(chat_cursors)

        async def ensure_kernel(store: Any = store_instance) -> SimpleNamespace:
            return SimpleNamespace(metadata_store=store)

        monkeypatch.setattr(
            memory_flow_module.memory_service_module,
            "a_memorix_host_service",
            SimpleNamespace(_ensure_kernel=ensure_kernel),
        )

        claimed_items: List[Dict[str, Any]] = []
        msg_counts_by_key: Dict[tuple[str, float], int] = {}
        expected_anchor_by_chat: Dict[str, Dict[str, Any]] = {}

        chat_ids = list(chat_cursors.keys())
        for item_idx in range(rng.randint(1, 18)):
            cid = rng.choice(chat_ids)
            occ_id = f"occ_{seed}_{item_idx}"
            mid = f"m_{item_idx}"
            occurred_at = round(1000.0 + item_idx * 7.5 + rng.uniform(0.1, 5.0), 3)
            msg_count = rng.randint(1, 100)
            msg_counts_by_key[(cid, occurred_at)] = msg_count
            item = {
                "chat_id": cid,
                "message_id": mid,
                "occurred_at": occurred_at,
                "occurrence_id": occ_id,
                "description_hash": f"h_{occ_id}",
                "summary_external_id": f"image_description_compensation:{occ_id}:{mid}",
            }
            claimed_items.append(item)

            cursor = chat_cursors[cid]
            if cursor > 0 and msg_count <= cursor:
                prev = expected_anchor_by_chat.get(cid)
                if prev is None or occurred_at > prev["occurred_at"]:
                    expected_anchor_by_chat[cid] = item

        rng.shuffle(claimed_items)
        ingest_calls: List[Dict[str, Any]] = []
        completions: List[Dict[str, Any]] = []
        lease_token = f"lease_{seed}"

        async def fake_image_memory(
            *,
            action: str,
            batch: List[Dict[str, Any]] = claimed_items,
            token: str = lease_token,
            out: List[Dict[str, Any]] = completions,
            **kwargs: Any,
        ) -> Dict[str, Any]:
            if action == "claim_description_compensations":
                return {"success": True, "items": batch, "lease_token": token}
            if action == "complete_description_compensation":
                out.append(kwargs)
                return {"success": True}
            raise AssertionError(action)

        async def fake_ingest_summary(
            calls: List[Dict[str, Any]] = ingest_calls,
            **kwargs: Any,
        ) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(success=True, detail="")

        def fake_count_messages(
            *,
            session_id: str,
            end_time: float | None = None,
            lookup: Dict[tuple[str, float], int] = msg_counts_by_key,
            **_kwargs: Any,
        ) -> int:
            assert end_time is not None
            return lookup[(session_id, end_time)]

        monkeypatch.setattr(memory_flow_module.memory_service, "image_memory", fake_image_memory)
        monkeypatch.setattr(memory_flow_module.memory_service, "ingest_summary", fake_ingest_summary)
        monkeypatch.setattr(memory_flow_module, "count_messages", fake_count_messages)

        try:
            service = object.__new__(memory_flow_module.ImageMemoryWritebackService)
            await service._process_description_compensations()
        finally:
            for cid in chat_ids:
                states.pop(cid, None)

        assert len(completions) == len(claimed_items)
        assert {c["occurrence_id"] for c in completions} == {it["occurrence_id"] for it in claimed_items}
        assert all(c["success"] is True and c["lease_token"] == lease_token for c in completions)

        assert len(ingest_calls) == len(expected_anchor_by_chat)
        actual_by_chat = {call["chat_id"]: call for call in ingest_calls}
        assert set(actual_by_chat.keys()) == set(expected_anchor_by_chat.keys())
        for cid, expected_item in expected_anchor_by_chat.items():
            call = actual_by_chat[cid]
            assert call["external_id"] == expected_item["summary_external_id"]
            assert call["time_end"] == pytest.approx(expected_item["occurred_at"] + 0.001)
            assert call["metadata"]["image_message_id"] == expected_item["message_id"]
            assert call["metadata"]["writeback_source"] == "image_description_compensation"


@pytest.mark.asyncio
async def test_pbt_summary_cursor_ignores_compensation_only_paragraphs_when_checkpoint_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """检查点为 0 且仅有图片补偿写回段落时，任意消息总数下恢复的触发游标恒为 0。"""

    rng = random.Random(2026120511)
    for step in range(25):
        para_count = rng.randint(1, 6)
        paragraphs = [
            {
                "created_at": float(idx + 1),
                "metadata": {
                    "chat_id": f"s_{step}",
                    "writeback_source": "image_description_compensation",
                    **({"trigger_message_count": 0} if rng.random() < 0.5 else {}),
                },
            }
            for idx in range(para_count)
        ]

        class _Store:
            @staticmethod
            def get_summary_checkpoint_count(_chat_id: str) -> int:
                return 0

            @staticmethod
            def get_paragraphs_by_source(_source: str, rows: List[Dict[str, Any]] = paragraphs) -> List[Dict[str, Any]]:
                return rows

        store_obj = _Store()

        async def ensure_kernel(s: Any = store_obj) -> SimpleNamespace:
            return SimpleNamespace(metadata_store=s)

        monkeypatch.setattr(
            memory_flow_module.memory_service_module,
            "a_memorix_host_service",
            SimpleNamespace(_ensure_kernel=ensure_kernel),
        )
        service = memory_flow_module.ChatSummaryWritebackService()
        restored = await service._load_last_trigger_message_count(
            session_id=f"s_{step}",
            total_message_count=rng.randint(10, 500),
        )
        assert restored == 0


# ============================================================================
# 5. 9f2e10926: Mistral 嵌套 thinking 分块提取与图片嵌入内网 HTTP 传输校验属性测试
# ============================================================================


def test_pbt_mistral_interleaved_thinking_and_text_blocks_across_normal_and_stream() -> None:
    """随机交错 Mistral thinking 与 text 块：非流式与流式在 AUTO/NONE 模式下严格一致且互不串染。"""

    rng = random.Random(2026120512)
    for step in range(60):
        blocks: List[Dict[str, Any]] = []
        expected_thinking_parts: List[str] = []
        expected_text_parts: List[str] = []

        for blk_idx in range(rng.randint(1, 8)):
            if rng.random() < 0.5:
                sub_chunks = [f"思考_{step}_{blk_idx}_{sub}" for sub in range(rng.randint(1, 3))]
                expected_thinking_parts.extend(sub_chunks)
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": [{"type": "text", "text": chunk} for chunk in sub_chunks],
                        "closed": rng.choice([True, False]),
                    }
                )
            else:
                txt = f"正文_{step}_{blk_idx}"
                expected_text_parts.append(txt)
                blocks.append({"type": "text", "text": txt})

        expected_thinking = "".join(expected_thinking_parts) or None
        expected_visible = "".join(expected_text_parts) or None

        for mode in (ReasoningParseMode.AUTO, ReasoningParseMode.NONE):
            raw_resp = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=blocks, tool_calls=None), finish_reason="stop")],
                model="mistral-medium",
                usage=None,
            )
            acc = _OpenAIStreamAccumulator(
                reasoning_parse_mode=mode,
                tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
                reasoning_key="reasoning_content",
                logical_turn_id=f"turn-stream-{step}",
            )
            for block in blocks:
                acc.process_delta(ChoiceDelta.model_construct(content=[block]))

            expected_r = expected_thinking if mode == ReasoningParseMode.AUTO else None
            if expected_visible is None and expected_r is None:
                with pytest.raises(EmptyResponseException):
                    _default_normal_response_parser(
                        cast(ChatCompletion, raw_resp),
                        reasoning_parse_mode=mode,
                        tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
                        reasoning_key="reasoning_content",
                        logical_turn_id=f"turn-{step}",
                        max_tokens=None,
                        trace_context=None,
                    )
                with pytest.raises(EmptyResponseException):
                    acc.build_response()
                continue

            normal_parsed, _ = _default_normal_response_parser(
                cast(ChatCompletion, raw_resp),
                reasoning_parse_mode=mode,
                tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
                reasoning_key="reasoning_content",
                logical_turn_id=f"turn-{step}",
                max_tokens=None,
                trace_context=None,
            )
            stream_parsed = acc.build_response()

            assert normal_parsed.content == expected_visible
            assert stream_parsed.content == expected_visible
            assert (normal_parsed.reasoning_content or None) == expected_r
            assert (stream_parsed.reasoning_content or None) == expected_r


def test_openai_content_blocks_preserve_boundary_whitespace_between_blocks() -> None:
    """非流式多 text/thinking 块拼接应保留块边界空白，与流式累加器保持一致。"""

    blocks = [
        {"type": "thinking", "thinking": [{"type": "text", "text": "step 1\n"}]},
        {"type": "thinking", "thinking": [{"type": "text", "text": "step 2"}]},
        {"type": "text", "text": "Hello "},
        {"type": "text", "text": "world"},
    ]
    raw_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=blocks, tool_calls=None), finish_reason="stop")],
        model="mistral-medium",
        usage=None,
    )
    normal_parsed, _ = _default_normal_response_parser(
        cast(ChatCompletion, raw_resp),
        reasoning_parse_mode=ReasoningParseMode.AUTO,
        tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
        reasoning_key="reasoning_content",
        logical_turn_id="turn-boundary-ws",
        max_tokens=None,
        trace_context=None,
    )
    acc = _OpenAIStreamAccumulator(
        reasoning_parse_mode=ReasoningParseMode.AUTO,
        tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
        reasoning_key="reasoning_content",
        logical_turn_id="turn-boundary-ws-stream",
    )
    for block in blocks:
        acc.process_delta(ChoiceDelta.model_construct(content=[block]))
    stream_parsed = acc.build_response()

    assert normal_parsed.content == "Hello world"
    assert stream_parsed.content == "Hello world"
    assert normal_parsed.reasoning_content == "step 1\nstep 2"
    assert stream_parsed.reasoning_content == "step 1\nstep 2"


def _build_url(scheme: str, authority: str, path: str = "/v1") -> str:
    return f"{scheme}://{authority}{path}"


def test_pbt_validate_image_embedding_transport_private_vs_public_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开启公网限制时，HTTPS 与回环/RFC1918/链路本地 HTTP 全部放行，任意公网 HTTP 或混合解析主机名全部拦截。"""

    rng = random.Random(2026120513)
    monkeypatch.setattr(network_security, "_should_enforce_public_network", lambda _flag=None: True)

    for idx in range(80):
        raw_url = f"  {_build_url('https', f'api.example-{idx}.com', '/v1/chat/completions/')}  "
        assert normalize_openai_base_url(raw_url) == _build_url("https", f"api.example-{idx}.com", "/v1")
        validate_image_embedding_transport(raw_url)

        loopback_addr = IPv4Address((127 << 24) | (rng.randint(0, 255) << 16) | (rng.randint(0, 255) << 8) | rng.randint(1, 254))
        rfc1918_a = IPv4Address((10 << 24) | (rng.randint(0, 255) << 16) | (rng.randint(0, 255) << 8) | rng.randint(1, 254))
        rfc1918_b = IPv4Address((172 << 24) | (rng.randint(16, 31) << 16) | (rng.randint(0, 255) << 8) | rng.randint(1, 254))
        rfc1918_c = IPv4Address((192 << 24) | (168 << 16) | (rng.randint(0, 255) << 8) | rng.randint(1, 254))
        link_local_addr = IPv4Address((169 << 24) | (254 << 16) | (rng.randint(1, 254) << 8) | rng.randint(1, 254))

        private_candidates = [
            _build_url("http", f"localhost:{rng.randint(1024, 65535)}"),
            _build_url("http", f"{loopback_addr}:8000"),
            _build_url("http", "[::1]:11434", "/v1/"),
            _build_url("http", str(rfc1918_a)),
            _build_url("http", f"{rfc1918_b}:8080"),
            _build_url("http", str(rfc1918_c), "/v1/chat/completions"),
            _build_url("http", str(link_local_addr)),
        ]
        for url in private_candidates:
            validate_image_embedding_transport(url)

        first_octet = rng.choice([8, 1, 93, 140, 203, 45, 52])
        public_addr = IPv4Address(
            (first_octet << 24) | (rng.randint(1, 250) << 16) | (rng.randint(1, 250) << 8) | rng.randint(1, 250)
        )
        assert not (public_addr.is_loopback or public_addr.is_private or public_addr.is_link_local)
        with pytest.raises(ValueError, match="HTTPS"):
            validate_image_embedding_transport(_build_url("http", f"{public_addr}:8000"))

    monkeypatch.setattr(
        network_security,
        "_resolve_ip_addresses",
        lambda _host, _port: [IPv4Address((10 << 24) | 5), IPv4Address((192 << 24) | (168 << 16) | (1 << 8) | 9)],
    )
    validate_image_embedding_transport(_build_url("http", "internal-embed.corp.local:8080"))

    monkeypatch.setattr(
        network_security,
        "_resolve_ip_addresses",
        lambda _host, _port: [IPv4Address((10 << 24) | 5), IPv4Address((8 << 24) | (8 << 16) | (8 << 8) | 8)],
    )
    with pytest.raises(ValueError, match="HTTPS"):
        validate_image_embedding_transport(_build_url("http", "dual-homed.corp.local:8080"))
