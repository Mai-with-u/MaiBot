from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import asyncio
import json
import threading

import pytest

from src.A_memorix.core.utils.summary_importer import SUMMARY_PROMPT_TEMPLATE, SummaryImporter
from src.services import memory_flow_service as memory_flow_module


def _fake_global_config(**integration_values):
    return SimpleNamespace(
        a_memorix=SimpleNamespace(
            integration=SimpleNamespace(**integration_values),
        )
    )


def _fake_summary_message(
    session_id: str = "session-1",
    *,
    user_id: str = "user-1",
    group_id: str = "group-1",
    timestamp: float | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        timestamp=timestamp,
        message_info=SimpleNamespace(
            user_info=SimpleNamespace(user_id=user_id),
            group_info=SimpleNamespace(group_id=group_id) if group_id else None,
        ),
    )


def test_person_fact_looks_ephemeral_detects_short_chitchat():
    assert memory_flow_module.PersonFactWritebackService._looks_ephemeral("哈哈")
    assert memory_flow_module.PersonFactWritebackService._looks_ephemeral("好的？")
    assert not memory_flow_module.PersonFactWritebackService._looks_ephemeral("她最近在学法语和钢琴")


def test_person_fact_resolve_target_person_for_private_chat(monkeypatch):
    class FakePerson:
        def __init__(self, person_id: str):
            self.person_id = person_id
            self.is_known = True

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: False)
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: f"{platform}:{user_id}")
    monkeypatch.setattr(memory_flow_module, "Person", FakePerson)

    message = SimpleNamespace(session=SimpleNamespace(platform="qq", user_id="123", group_id=""))

    person = service._resolve_target_person(message, [])

    assert person is not None
    assert person.person_id == "qq:123"


def test_person_fact_resolve_target_person_for_group_without_reply(monkeypatch):
    class FakePerson:
        def __init__(self, person_id: str):
            self.person_id = person_id
            self.is_known = person_id in {"qq:user-1", "qq:user-2"}

    older_user_message = SimpleNamespace(
        message_id="old",
        processed_plain_text="较早的发言",
        platform="qq",
        user_id="user-1",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user-1")),
    )
    latest_user_message = SimpleNamespace(
        message_id="new",
        processed_plain_text="最近的发言",
        platform="qq",
        user_id="user-2",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user-2")),
    )

    fake_find_messages = Mock(return_value=[older_user_message, latest_user_message])

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    monkeypatch.setattr(memory_flow_module, "find_messages", fake_find_messages)
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: False)
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: f"{platform}:{user_id}")
    monkeypatch.setattr(memory_flow_module, "Person", FakePerson)

    message = SimpleNamespace(
        session_id="session-1",
        timestamp=20.0,
        reply_to="",
        session=SimpleNamespace(platform="qq", user_id="bot-1", group_id="group-1", session_id="session-1"),
    )

    person, evidence = service._load_person_fact_inputs(message)

    assert person is not None
    assert person.person_id == "qq:user-2"
    assert evidence.target_messages == [latest_user_message]
    fake_find_messages.assert_called_once_with(session_id="session-1", before_time=20.0, limit=6, filter_bot=True)


def test_person_fact_collect_user_evidence_keeps_latest_target_messages_without_reply(monkeypatch):
    class FakePerson:
        person_id = "qq:user-1"
        is_known = True

    def make_message(message_id: str, user_id: str, text: str):
        return SimpleNamespace(
            message_id=message_id,
            platform="qq",
            user_id=user_id,
            processed_plain_text=text,
            message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=user_id)),
        )

    messages = [
        make_message("user-1-a", "user-1", "第一条旧证据"),
        make_message("user-2-a", "user-2", "其他人的插话"),
        make_message("user-1-b", "user-1", "第二条证据"),
        make_message("user-1-c", "user-1", "第三条证据"),
        make_message("user-1-d", "user-1", "第四条最新证据"),
    ]

    def fake_find_messages(**kwargs):
        if kwargs.get("session_id") == "session-1":
            return messages
        return []

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    monkeypatch.setattr(memory_flow_module, "find_messages", fake_find_messages)
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: False)
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: f"{platform}:{user_id}")

    message = SimpleNamespace(
        session_id="session-1",
        timestamp=20.0,
        reply_to="",
    )

    monkeypatch.setattr(memory_flow_module, "Person", lambda person_id: FakePerson())
    _, evidence = service._load_person_fact_inputs(message)

    assert [item.message_id for item in evidence.target_messages] == ["user-1-b", "user-1-c", "user-1-d"]
    assert evidence.context_messages == messages


def test_person_fact_reply_evidence_keeps_context_for_short_answer(monkeypatch):
    class FakePerson:
        platform = "qq"
        user_id = "user-1"
        person_id = "qq:user-1"
        is_known = True

    def make_message(
        *,
        message_id: str,
        user_id: str,
        nickname: str,
        text: str,
        timestamp: float,
    ):
        return SimpleNamespace(
            message_id=message_id,
            platform="qq",
            user_id=user_id,
            timestamp=timestamp,
            processed_plain_text=text,
            message_info=SimpleNamespace(
                user_info=SimpleNamespace(
                    user_id=user_id,
                    user_nickname=nickname,
                    user_cardname="",
                ),
            ),
        )

    bot_question = make_message(
        message_id="bot-question",
        user_id="bot-1",
        nickname="麦麦",
        text="你对什么过敏？",
        timestamp=10.0,
    )
    user_answer = make_message(
        message_id="user-answer",
        user_id="user-1",
        nickname="测试用户",
        text="青霉素。",
        timestamp=11.0,
    )

    def fake_find_messages(**kwargs):
        if kwargs.get("message_id") == "user-answer":
            return [user_answer]
        if kwargs.get("session_id") == "session-1":
            assert kwargs.get("filter_bot") is None
            return [bot_question, user_answer]
        return []

    monkeypatch.setattr(memory_flow_module, "find_messages", fake_find_messages)
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: user_id == "bot-1")
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: f"{platform}:{user_id}")

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    reply_message = SimpleNamespace(
        session_id="session-1",
        reply_to="user-answer",
        timestamp=12.0,
    )

    monkeypatch.setattr(memory_flow_module, "Person", lambda person_id: FakePerson())
    _, evidence = service._load_person_fact_inputs(reply_message)
    evidence_text = service._format_user_evidence(evidence)

    assert evidence.target_messages == [user_answer]
    assert evidence.context_messages == [bot_question, user_answer]
    assert "目标用户原始发言" in evidence_text
    assert "青霉素。" in evidence_text
    assert "邻近上下文" in evidence_text
    assert "麦麦: 你对什么过敏？" in evidence_text


@pytest.mark.asyncio
async def test_person_fact_writeback_skips_bot_only_fact_without_user_evidence(monkeypatch):
    stored_facts: list[tuple[str, str, str]] = []

    class FakePerson:
        person_id = "person-1"
        person_name = "测试用户"
        nickname = "测试用户"
        is_known = True

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    monkeypatch.setattr(service, "_resolve_target_person", lambda message, users: FakePerson())

    async def fake_extract_facts(person, reply_text, user_evidence_text):
        del person, reply_text, user_evidence_text
        return ["测试用户喜欢辣椒"]

    async def fake_store_person_memory_from_answer(person_name: str, memory_content: str, chat_id: str, **kwargs):
        del kwargs
        stored_facts.append((person_name, memory_content, chat_id))

    service._extract_facts = fake_extract_facts
    monkeypatch.setattr(memory_flow_module, "store_person_memory_from_answer", fake_store_person_memory_from_answer)
    monkeypatch.setattr(memory_flow_module, "find_messages", lambda **kwargs: [])

    message = SimpleNamespace(
        processed_plain_text="我记得你喜欢辣椒。",
        session_id="session-1",
        timestamp=20.0,
        reply_to="",
        session=SimpleNamespace(platform="qq", user_id="bot-1", group_id=""),
    )

    await service._handle_message(message)

    assert stored_facts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("original,fact", [
    ("我长期用青轴键盘。", "重名用户长期使用青轴键盘"),
    ("我喜欢猫。我也喜欢狗。", "重名用户喜爱猫"),
    ("青霉素", "重名用户对青霉素过敏"),
])
async def test_person_fact_writeback_uses_resolved_person_id(monkeypatch, original, fact):
    stored_payloads: list[dict[str, object]] = []

    class FakePerson:
        person_id = "person-target"
        person_name = "重名用户"
        nickname = "重名用户"
        is_known = True

    user_message = SimpleNamespace(
        message_id="user-1",
        platform="qq",
        user_id="10001",
        processed_plain_text=original,
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="10001")),
    )

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    monkeypatch.setattr(service, "_resolve_target_person", lambda message, users: FakePerson())

    async def fake_extract_facts(person, reply_text, user_evidence_text):
        assert person.person_id == "person-target"
        assert original in user_evidence_text
        del reply_text
        return [fact]

    async def fake_store_person_memory_from_answer(person_name: str, memory_content: str, chat_id: str, **kwargs):
        stored_payloads.append(
            {
                "person_name": person_name,
                "memory_content": memory_content,
                "chat_id": chat_id,
                **kwargs,
            }
        )

    service._extract_facts = fake_extract_facts
    monkeypatch.setattr(memory_flow_module, "store_person_memory_from_answer", fake_store_person_memory_from_answer)
    monkeypatch.setattr(
        memory_flow_module,
        "find_messages",
        lambda **kwargs: [user_message] if kwargs.get("session_id") == "session-1" else [],
    )
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: False)
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: "person-target")

    message = SimpleNamespace(
        processed_plain_text="我记住了，你长期用青轴键盘。",
        session_id="session-1",
        reply_to="",
        timestamp=20.0,
        session=SimpleNamespace(platform="qq", user_id="bot-1", group_id="", session_id="session-1"),
    )

    await service._handle_message(message)

    assert len(stored_payloads) == 1
    assert stored_payloads[0]["person_id"] == "person-target"
    assert stored_payloads[0]["evidence_message_ids"] == ["user-1"]
    assert stored_payloads[0]["fact_claim"]["stability"] == "stable"


@pytest.mark.asyncio
async def test_person_fact_writeback_marks_verified_user_statement_stable(monkeypatch):
    from src.services import person_fact_verifier

    stored_payloads: list[dict[str, object]] = []
    user_message = SimpleNamespace(
        message_id="user-1",
        platform="qq",
        user_id="10001",
        processed_plain_text="我喜欢猫。",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="10001")),
    )

    class FakePerson:
        person_id = "person-target"
        person_name = "测试用户"
        nickname = "测试用户"
        is_known = True

    service = memory_flow_module.PersonFactWritebackService.__new__(memory_flow_module.PersonFactWritebackService)
    monkeypatch.setattr(service, "_resolve_target_person", lambda message, users: FakePerson())

    async def fake_extract_facts(person, reply_text, user_evidence_text):
        assert "消息ID: user-1" in user_evidence_text
        return [{"fact": "测试用户喜欢猫。", "evidence_message_id": "user-1", "evidence_quote": "我喜欢猫。"}]

    async def fake_store(person_name, memory_content, chat_id, **kwargs):
        stored_payloads.append(kwargs)

    service._extract_facts = fake_extract_facts
    monkeypatch.setattr(memory_flow_module, "store_person_memory_from_answer", fake_store)
    monkeypatch.setattr(memory_flow_module, "find_messages", lambda **kwargs: [user_message])
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: False)
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: "person-target")
    monkeypatch.setattr(person_fact_verifier, "find_messages", lambda **kwargs: [user_message])
    monkeypatch.setattr(person_fact_verifier, "get_person_id", lambda platform, user_id: "person-target")

    message = SimpleNamespace(
        processed_plain_text="我记住了。",
        session_id="session-1",
        reply_to="",
        timestamp=20.0,
        session=SimpleNamespace(platform="qq", user_id="bot-1", group_id="", session_id="session-1"),
    )
    await service._handle_message(message)

    assert stored_payloads[0]["fact_claim"] == {
        "authority": "direct_user",
        "stability": "stable",
        "profile_section": "stable_facts",
    }
    assert stored_payloads[0]["evidence_message_ids"] == ["user-1"]


@pytest.mark.asyncio
async def test_chat_summary_writeback_service_triggers_when_threshold_reached(monkeypatch):
    events: list[tuple[str, object]] = []

    monkeypatch.setattr(
        memory_flow_module,
        "global_config",
        _fake_global_config(
            chat_summary_writeback_enabled=True,
            chat_summary_writeback_message_threshold=3,
            chat_summary_writeback_context_length=7,
        ),
    )
    monkeypatch.setattr(memory_flow_module, "count_messages", lambda **kwargs: 5)

    async def fake_ingest_summary(**kwargs):
        events.append(("ingest_summary", kwargs))
        return SimpleNamespace(success=True, detail="ok")

    async def fake_load_last_trigger_message_count(self, *, session_id: str, total_message_count: int) -> int:
        del self, session_id, total_message_count
        return 0

    monkeypatch.setattr(memory_flow_module.memory_service, "ingest_summary", fake_ingest_summary)
    monkeypatch.setattr(
        memory_flow_module.ChatSummaryWritebackService,
        "_load_last_trigger_message_count",
        fake_load_last_trigger_message_count,
    )

    service = memory_flow_module.ChatSummaryWritebackService()
    message = _fake_summary_message()

    await service._handle_message(message)

    assert len(events) == 1
    _, payload = events[0]
    assert isinstance(payload, dict)
    assert payload["external_id"] == "chat_auto_summary:session-1:5"
    assert payload["chat_id"] == "session-1"
    assert payload["text"] == ""
    assert payload["metadata"]["generate_from_chat"] is True
    assert payload["metadata"]["context_length"] == 5
    assert payload["metadata"]["configured_context_length"] == 7
    assert payload["metadata"]["previous_trigger_message_count"] == 0
    assert payload["metadata"]["pending_message_count"] == 5
    assert payload["metadata"]["trigger"] == "message_threshold"
    assert payload["user_id"] == "user-1"
    assert payload["group_id"] == "group-1"


@pytest.mark.asyncio
async def test_chat_summary_writeback_service_skips_when_threshold_not_reached(monkeypatch):
    called = False

    monkeypatch.setattr(
        memory_flow_module,
        "global_config",
        _fake_global_config(
            chat_summary_writeback_enabled=True,
            chat_summary_writeback_message_threshold=6,
            chat_summary_writeback_context_length=9,
        ),
    )
    monkeypatch.setattr(memory_flow_module, "count_messages", lambda **kwargs: 5)

    async def fake_ingest_summary(**kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(success=True, detail="ok")

    async def fake_load_last_trigger_message_count(self, *, session_id: str, total_message_count: int) -> int:
        del self, session_id, total_message_count
        return 0

    monkeypatch.setattr(memory_flow_module.memory_service, "ingest_summary", fake_ingest_summary)
    monkeypatch.setattr(
        memory_flow_module.ChatSummaryWritebackService,
        "_load_last_trigger_message_count",
        fake_load_last_trigger_message_count,
    )

    service = memory_flow_module.ChatSummaryWritebackService()
    message = _fake_summary_message()

    await service._handle_message(message)

    assert called is False


@pytest.mark.asyncio
async def test_chat_summary_writeback_service_restores_previous_trigger_count(monkeypatch):
    events: list[tuple[str, object]] = []

    monkeypatch.setattr(
        memory_flow_module,
        "global_config",
        _fake_global_config(
            chat_summary_writeback_enabled=True,
            chat_summary_writeback_message_threshold=3,
            chat_summary_writeback_context_length=7,
        ),
    )
    monkeypatch.setattr(memory_flow_module, "count_messages", lambda **kwargs: 8)

    async def fake_ingest_summary(**kwargs):
        events.append(("ingest_summary", kwargs))
        return SimpleNamespace(success=True, detail="ok")

    async def fake_load_last_trigger_message_count(self, *, session_id: str, total_message_count: int) -> int:
        del self, session_id, total_message_count
        return 5

    monkeypatch.setattr(memory_flow_module.memory_service, "ingest_summary", fake_ingest_summary)
    monkeypatch.setattr(
        memory_flow_module.ChatSummaryWritebackService,
        "_load_last_trigger_message_count",
        fake_load_last_trigger_message_count,
    )

    service = memory_flow_module.ChatSummaryWritebackService()
    message = _fake_summary_message()

    await service._handle_message(message)

    assert len(events) == 1
    _, payload = events[0]
    assert isinstance(payload, dict)
    assert payload["external_id"] == "chat_auto_summary:session-1:8"
    assert service._states["session-1"].last_trigger_message_count == 8


def test_chat_summary_writeback_effective_context_length_uses_pending_window():
    assert (
        memory_flow_module.ChatSummaryWritebackService._effective_context_length(
            configured_context_length=50,
            pending_message_count=12,
        )
        == 12
    )
    assert (
        memory_flow_module.ChatSummaryWritebackService._effective_context_length(
            configured_context_length=8,
            pending_message_count=12,
        )
        == 8
    )


def test_chat_summary_writeback_counts_until_trigger_message(monkeypatch):
    calls: list[dict[str, object]] = []

    def fake_count_messages(**kwargs):
        calls.append(kwargs)
        return 12

    monkeypatch.setattr(memory_flow_module, "count_messages", fake_count_messages)

    assert (
        memory_flow_module.ChatSummaryWritebackService._count_messages_until_trigger(
            session_id="session-1",
            message_time=123.45,
        )
        == 12
    )
    assert calls == [{"session_id": "session-1", "end_time": 123.45}]


def test_summary_prompt_keeps_static_rules_before_chat_history():
    prompt = SUMMARY_PROMPT_TEMPLATE.format(
        bot_name="测试机器人",
        personality_context="你的性格设定是：稳定。",
        identity_catalog="[{id:1}]",
        previous_summary_context="上轮动态摘要",
        chat_history="用户：第一条动态消息",
        image_evidence_catalog="无",
    )

    rules_index = prompt.index("先筛选")
    chat_history_index = prompt.index("本轮聊天")
    dynamic_history_index = prompt.index("用户：第一条动态消息")

    assert rules_index < chat_history_index < dynamic_history_index
    assert rules_index < prompt.index("上轮动态摘要")
    assert rules_index < prompt.index("你的性格设定是：稳定。")
    assert rules_index < prompt.index("[{id:1}]")


def test_summary_prompt_forbids_repeating_rejected_fact_values():
    prompt = SUMMARY_PROMPT_TEMPLATE.format(
        bot_name="测试机器人",
        personality_context="你的性格设定是：稳定。",
        identity_catalog="[]",
        previous_summary_context="",
        chat_history="用户：不是猫毛，是青霉素",
        image_evidence_catalog="无",
    )

    assert "更正只写最终新状态" in prompt
    assert "不复述错误旧值和纠错过程" in prompt
    assert "不复述其具体值" in prompt


def test_summary_review_cleaner_does_not_guess_validity_from_keywords():
    dirty_summary = "此前记录林遥对花生过敏，这是测试示例，后来已纠正。"

    assert SummaryImporter._clean_review_summary(dirty_summary) == dirty_summary


@pytest.mark.asyncio
async def test_chat_summary_writeback_service_falls_back_to_current_count_for_legacy_summary(monkeypatch):
    called = False

    monkeypatch.setattr(
        memory_flow_module,
        "global_config",
        _fake_global_config(
            chat_summary_writeback_enabled=True,
            chat_summary_writeback_message_threshold=3,
            chat_summary_writeback_context_length=7,
        ),
    )
    monkeypatch.setattr(memory_flow_module, "count_messages", lambda **kwargs: 5)

    async def fake_ingest_summary(**kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(success=True, detail="ok")

    async def fake_load_last_trigger_message_count(self, *, session_id: str, total_message_count: int) -> int:
        del self, session_id, total_message_count
        return 5

    monkeypatch.setattr(memory_flow_module.memory_service, "ingest_summary", fake_ingest_summary)
    monkeypatch.setattr(
        memory_flow_module.ChatSummaryWritebackService,
        "_load_last_trigger_message_count",
        fake_load_last_trigger_message_count,
    )

    service = memory_flow_module.ChatSummaryWritebackService()
    message = _fake_summary_message()

    await service._handle_message(message)

    assert called is False
    assert service._states["session-1"].last_trigger_message_count == 5


@pytest.mark.asyncio
async def test_chat_summary_writeback_service_loads_trigger_count_from_summary_metadata(monkeypatch):
    class FakeMetadataStore:
        @staticmethod
        def get_summary_checkpoint_count(chat_id: str) -> int:
            return 0

        @staticmethod
        def get_paragraphs_by_source(source: str):
            assert source == "chat_summary:session-1"
            return [
                {"created_at": 1.0, "metadata": {"trigger_message_count": 3}},
                {"created_at": 2.0, "metadata": {"trigger_message_count": 6}},
            ]

    class FakeRuntimeManager:
        @staticmethod
        async def _ensure_kernel():
            return SimpleNamespace(metadata_store=FakeMetadataStore())

    monkeypatch.setattr(memory_flow_module.memory_service_module, "a_memorix_host_service", FakeRuntimeManager())

    service = memory_flow_module.ChatSummaryWritebackService()

    restored = await service._load_last_trigger_message_count(session_id="session-1", total_message_count=8)

    assert restored == 6


@pytest.mark.asyncio
async def test_memory_automation_service_starts_and_delegates(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(memory_flow_module.ImageMemoryWritebackService, 'start', AsyncMock())
    monkeypatch.setattr(memory_flow_module.ImageMemoryWritebackService, 'shutdown', AsyncMock())
    observe_identity = AsyncMock()
    monkeypatch.setattr(memory_flow_module.MemoryAutomationService, "_observe_sender_identity", observe_identity)
    events: list[tuple[str, str]] = []

    class FakeFactWriteback:
        async def start(self):
            events.append(("start", "fact"))

        async def enqueue(self, message):
            events.append(("sent", message.session_id))

        async def shutdown(self):
            events.append(("shutdown", "fact"))

    class FakeChatSummaryWriteback:
        async def start(self):
            events.append(("start", "summary"))

        async def enqueue(self, message):
            events.append(("summary", message.session_id))

        async def shutdown(self):
            events.append(("shutdown", "summary"))

    service = memory_flow_module.MemoryAutomationService()
    service.fact_writeback = cast(memory_flow_module.PersonFactWritebackService, FakeFactWriteback())
    service.chat_summary_writeback = cast(memory_flow_module.ChatSummaryWritebackService, FakeChatSummaryWriteback())

    await service.start()
    await service.on_message_sent(SimpleNamespace(session_id="session-1"))
    await service.shutdown()

    observe_identity.assert_awaited_once()
    assert events == [
        ("start", "fact"),
        ("start", "summary"),
        ("sent", "session-1"),
        ("summary", "session-1"),
        ("shutdown", "summary"),
        ("shutdown", "fact"),
    ]


@pytest.mark.asyncio
async def test_memory_automation_service_on_incoming_message_delegates_without_auto_start(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(memory_flow_module.ImageMemoryWritebackService, 'start', AsyncMock())
    monkeypatch.setattr(memory_flow_module.ImageMemoryWritebackService, 'enqueue', AsyncMock())
    monkeypatch.setattr(memory_flow_module.ImageMemoryWritebackService, 'shutdown', AsyncMock())
    observe_identity = AsyncMock()
    monkeypatch.setattr(memory_flow_module.MemoryAutomationService, "_observe_sender_identity", observe_identity)
    events: list[tuple[str, str]] = []

    class FakeFactWriteback:
        async def start(self):
            events.append(("start", "fact"))

        async def enqueue(self, message):
            events.append(("sent", message.session_id))

        async def shutdown(self):
            events.append(("shutdown", "fact"))

    class FakeChatSummaryWriteback:
        async def start(self):
            events.append(("start", "summary"))

        async def enqueue(self, message):
            events.append(("summary", message.session_id))

        async def shutdown(self):
            events.append(("shutdown", "summary"))

    service = memory_flow_module.MemoryAutomationService()
    service.fact_writeback = cast(memory_flow_module.PersonFactWritebackService, FakeFactWriteback())
    service.chat_summary_writeback = cast(memory_flow_module.ChatSummaryWritebackService, FakeChatSummaryWriteback())

    await service.start()
    await service.on_incoming_message(SimpleNamespace(session_id="session-1"))
    await service.shutdown()

    observe_identity.assert_awaited_once()
    assert events == [
        ("start", "fact"),
        ("start", "summary"),
        ("shutdown", "summary"),
        ("shutdown", "fact"),
    ]


def test_chat_summary_writeback_metadata_decodes_json_bytes_only():
    metadata = memory_flow_module.ChatSummaryWritebackService._paragraph_metadata(
        {"metadata": json.dumps({"trigger_message_count": 7}).encode("utf-8")}
    )
    invalid = memory_flow_module.ChatSummaryWritebackService._paragraph_metadata({"metadata": b"not-json-or-utf8"})

    assert metadata == {"trigger_message_count": 7}
    assert invalid == {}


def test_person_fact_parse_fact_items_allows_empty_list_and_surfaces_invalid_diagnostics():
    assert memory_flow_module.PersonFactWritebackService._parse_fact_items("[]", model_name="m-test") == []

    with pytest.raises(ValueError, match=r"model=m-test"):
        memory_flow_module.PersonFactWritebackService._parse_fact_items("", model_name="m-test")

    with pytest.raises(ValueError) as non_array_err:
        memory_flow_module.PersonFactWritebackService._parse_fact_items('{"fact": "不是数组"}', model_name="m-test")
    assert "model=m-test" in str(non_array_err.value)
    assert "不是数组" in str(non_array_err.value)

    with pytest.raises(ValueError) as filtered_empty_err:
        memory_flow_module.PersonFactWritebackService._parse_fact_items(
            '[{"wrong_key": "缺少fact字段"}, {"fact": "短"}]',
            model_name="m-test",
        )
    assert "model=m-test" in str(filtered_empty_err.value)
    assert "raw_count=2" in str(filtered_empty_err.value)
    assert "缺少fact字段" in str(filtered_empty_err.value)


@pytest.mark.asyncio
async def test_person_fact_handle_message_does_not_cache_malformed_non_empty_output(monkeypatch):
    class FakePerson:
        person_id = "person-target"
        person_name = "测试用户"
        nickname = "测试用户"
        is_known = True

    class FakeExtractor:
        async def generate_response(self, prompt: str):
            del prompt
            return SimpleNamespace(response='[{"unknown": "ignored"}]', model_name="no-think-flash")

    user_message = SimpleNamespace(
        message_id="user-1",
        platform="qq",
        user_id="10001",
        processed_plain_text="我喜欢打羽毛球。",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="10001")),
    )

    service = memory_flow_module.PersonFactWritebackService()
    service._extractor = FakeExtractor()
    monkeypatch.setattr(service, "_resolve_target_person", lambda message, users: FakePerson())
    monkeypatch.setattr(memory_flow_module, "find_messages", lambda **kwargs: [user_message])
    monkeypatch.setattr(memory_flow_module, "is_bot_self", lambda platform, user_id: False)
    monkeypatch.setattr(memory_flow_module, "get_person_id", lambda platform, user_id: "person-target")

    message = SimpleNamespace(
        processed_plain_text="我记住你喜欢打羽毛球啦，周末可以一起去球馆。",
        session_id="session-1",
        reply_to="",
        timestamp=20.0,
        session=SimpleNamespace(platform="qq", user_id="bot-1", group_id="", session_id="session-1"),
    )

    with pytest.raises(ValueError, match=r"model=no-think-flash"):
        await service._handle_message(message)

    assert len(service._extraction_cache) == 0


@pytest.mark.asyncio
async def test_image_writeback_lazy_starts_under_lock_on_hot_enable_and_reload(monkeypatch, tmp_path):
    enabled = True
    monkeypatch.setattr(memory_flow_module, "is_image_memory_enabled", lambda: enabled)
    service = memory_flow_module.ImageMemoryWritebackService(tmp_path / "hot-enable.sqlite3")
    monkeypatch.setattr(service, "_worker_loop", lambda: asyncio.sleep(3600))
    monkeypatch.setattr(service, "_compensation_loop", lambda: asyncio.sleep(3600))

    component = SimpleNamespace(type="image")
    monkeypatch.setattr(
        memory_flow_module,
        "iter_message_image_components",
        lambda parts: [("0", part) for part in parts],
    )
    msg1 = SimpleNamespace(session_id="chat-1", message_id="m1", raw_message=SimpleNamespace(components=[component]))
    msg2 = SimpleNamespace(session_id="chat-1", message_id="m2", raw_message=SimpleNamespace(components=[component]))

    # 未提前调用 start() 时并发入队，通过 asyncio.Lock 惰性初始化并仅创建一对后台任务
    await asyncio.gather(service.enqueue(msg1), service.enqueue(msg2))
    assert service._is_ready()
    assert service.list_jobs("pending")["total"] == 2
    await service.shutdown()


@pytest.mark.asyncio
async def test_memory_automation_config_reload_starts_hot_enabled_image_writeback(monkeypatch):
    registered: list[object] = []
    unregistered: list[object] = []
    monkeypatch.setattr(
        memory_flow_module.config_manager,
        "register_reload_callback",
        lambda cb: registered.append(cb),
    )
    monkeypatch.setattr(
        memory_flow_module.config_manager,
        "unregister_reload_callback",
        lambda cb: unregistered.append(cb),
    )

    automation = memory_flow_module.MemoryAutomationService()
    monkeypatch.setattr(automation.fact_writeback, "start", AsyncMock())
    monkeypatch.setattr(automation.fact_writeback, "shutdown", AsyncMock())
    monkeypatch.setattr(automation.chat_summary_writeback, "start", AsyncMock())
    monkeypatch.setattr(automation.chat_summary_writeback, "shutdown", AsyncMock())
    monkeypatch.setattr(automation.image_writeback, "start", AsyncMock())
    monkeypatch.setattr(automation.image_writeback, "shutdown", AsyncMock())
    ensure_started = AsyncMock()
    monkeypatch.setattr(automation.image_writeback, "ensure_started", ensure_started)

    await automation.start()
    assert registered == [automation._on_config_reload]

    # 仅无关域变更不触发启动，bot/model 变更触发 ensure_started
    await automation._on_config_reload(["other"])
    ensure_started.assert_not_awaited()
    await automation._on_config_reload(["bot"])
    ensure_started.assert_awaited_once()

    await automation.shutdown()
    assert unregistered == [automation._on_config_reload]


@pytest.mark.asyncio
async def test_image_writeback_reads_cached_description_in_worker_thread_and_backfills(monkeypatch, tmp_path):
    from src.chat.image_system.image_manager import image_manager

    monkeypatch.setattr(memory_flow_module, "is_image_memory_enabled", lambda: True)
    service = memory_flow_module.ImageMemoryWritebackService(tmp_path / "desc.sqlite3")
    calls: list[dict[str, object]] = []

    async def fake_image_memory(**kwargs):
        calls.append(kwargs)
        if kwargs["action"] == "ingest":
            return {"success": True, "content_hash": "hash-1"}
        return {"success": True}

    monkeypatch.setattr(memory_flow_module.memory_service, "image_memory", fake_image_memory)
    main_thread_id = threading.get_ident()
    lookup_threads: list[int] = []

    def fake_cached_description(binary_hash: str) -> str:
        assert binary_hash == "hash-1"
        lookup_threads.append(threading.get_ident())
        return "一只橘猫"

    monkeypatch.setattr(image_manager, "get_cached_image_description", fake_cached_description)
    component = SimpleNamespace(binary_data=b"png-bytes", binary_hash="hash-1", content="")
    monkeypatch.setattr(
        memory_flow_module,
        "iter_message_image_components",
        lambda _parts: [("0", component)],
    )
    message = SimpleNamespace(
        session_id="chat-1",
        message_id="msg-1",
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
        raw_message=SimpleNamespace(components=[]),
    )

    assert await service.backfill_message(message, component_paths=["0"]) is True
    assert len(lookup_threads) == 1
    assert lookup_threads[0] != main_thread_id
    assert any(call.get("action") == "describe" and call.get("text") == "[图片：一只橘猫]" for call in calls)
