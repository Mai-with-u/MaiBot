from datetime import datetime
from types import SimpleNamespace
from typing import Dict, List, cast

import asyncio
import sys
import time

from sqlalchemy.dialects import sqlite
import pytest

from src.chat.heart_flow.heartflow_manager import HeartflowManager
from src.chat.message_receive.chat_manager import MAX_LAST_MESSAGES, BotChatSession, ChatManager
from src.chat.message_receive.message import SessionMessage
from src.chat.message_receive.chat_manager import chat_manager as global_chat_manager
from src.chat.replyer.replyer_manager import MAX_REPLIERS, ReplyerManager
from src.chat.replyer.replyer_manager import replyer_manager as global_replyer_manager
from src.common.database.database_model import ChatSession
from src.maisaka.tool_result_store import (
    MAX_STORED_RESULTS_PER_SESSION,
    TTL_SECONDS,
    ToolResultStore,
)
from src.maisaka.tool_result_store import tool_result_store as global_tool_result_store


class _RecordingDatabase:
    def __init__(self, rows: List[ChatSession]) -> None:
        self.rows = rows
        self.added: List[ChatSession] = []
        self.statements: List[object] = []

    def exec(self, statement: object) -> "_RecordingResult":
        self.statements.append(statement)
        return _RecordingResult(self.rows)

    def add(self, instance: ChatSession) -> None:
        self.added.append(instance)


class _RecordingResult:
    def __init__(self, rows: List[ChatSession]) -> None:
        self._rows = rows

    def first(self) -> ChatSession | None:
        return self._rows[0] if self._rows else None

    def all(self) -> List[ChatSession]:
        return list(self._rows)


class _DatabaseContext:
    def __init__(self, database: _RecordingDatabase) -> None:
        self._database = database

    def __enter__(self) -> _RecordingDatabase:
        return self._database

    def __exit__(self, *_args: object) -> bool:
        return False


class _FakeRuntime:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.stopped = False

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.stopped = True


def _compile_sql(statement: object) -> str:
    compiled = statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})  # type: ignore[attr-defined]
    return str(compiled)


def test_tool_result_store_enforces_global_bytes_item_cap_and_ttl() -> None:
    clock = {"now": 10_000.0}
    store = ToolResultStore(max_total_bytes=4096, ttl_seconds=TTL_SECONDS, clock=lambda: clock["now"])

    first = store.save("budget-a", "search", "a" * 2000)
    second = store.save("budget-a", "search", "b" * 2000)
    third = store.save("budget-b", "search", "c" * 2000)

    assert store.total_bytes <= 4096
    assert store.get("budget-a", first) is None
    assert store.get("budget-a", second) is not None
    assert store.get("budget-b", third) is not None
    stored = store.get("budget-a", second)
    assert stored is not None
    assert stored.content == "b" * 2000

    clock["now"] += TTL_SECONDS - 1
    assert store.get("budget-b", third) is not None
    clock["now"] += 1
    assert store.get("budget-a", second) is None
    assert store.get("budget-b", third) is None
    assert store.total_bytes == 0

    capped = ToolResultStore(max_total_bytes=4096, max_item_bytes=128, ttl_seconds=TTL_SECONDS, clock=lambda: 0.0)
    capped_id = capped.save("item-cap", "search", "字" * 200)
    capped_result = capped.get("item-cap", capped_id)
    assert capped_result is not None
    assert 0 < len(capped_result.content.encode("utf-8")) <= 128
    assert capped.total_bytes <= 128

    counted = ToolResultStore(max_total_bytes=4096, ttl_seconds=TTL_SECONDS, clock=lambda: 0.0)
    counted_ids = [counted.save("counted", "search", "q") for _ in range(MAX_STORED_RESULTS_PER_SESSION + 1)]
    assert counted.get("counted", counted_ids[0]) is None
    assert counted.get("counted", counted_ids[-1]) is not None

    counted.clear_session("counted")
    assert counted.get("counted", counted_ids[-1]) is None
    assert counted.total_bytes == 0


def test_chat_manager_saves_only_dirty_sessions_in_one_transaction_and_bounds_last_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ChatManager()
    chat_manager_module = sys.modules["src.chat.message_receive.chat_manager"]
    monkeypatch.setattr(chat_manager_module, "chat_manager", manager)
    dirty = BotChatSession("dirty-session", "qq", group_id="1", group_name="旧群")
    clean = BotChatSession("clean-session", "qq", group_id="2", group_name="干净群")
    other = BotChatSession("other-session", "qq", group_id="3", group_name="旁路群")
    manager.sessions[dirty.session_id] = dirty
    manager.sessions[clean.session_id] = clean
    manager.sessions[other.session_id] = other
    manager._dirty_session_ids.clear()
    dirty.group_name = "新群"

    assert manager._dirty_session_ids == {"dirty-session"}

    database = _RecordingDatabase([])
    calls: List[bool] = []

    def open_database(auto_commit: bool = True) -> _DatabaseContext:
        calls.append(auto_commit)
        return _DatabaseContext(database)

    monkeypatch.setattr(chat_manager_module, "get_db_session", open_database)
    manager.save_all_sessions()

    assert calls == [True]
    assert [row.session_id for row in database.added] == ["dirty-session"]
    assert database.added[0].group_name == "新群"
    assert manager._dirty_session_ids == set()

    manager._dirty_session_ids.update({"dirty-session", "clean-session"})
    manager.save_all_sessions()
    assert calls == [True, True]
    assert len(database.added) == 3
    assert {row.session_id for row in database.added[1:]} == {"dirty-session", "clean-session"}

    for index in range(MAX_LAST_MESSAGES + 10):
        manager._remember_last_message(
            f"message-{index}",
            cast(SessionMessage, SimpleNamespace(session_id=f"message-{index}")),
        )
    assert len(manager.last_messages) == MAX_LAST_MESSAGES
    assert "message-0" not in manager.last_messages
    newest_id = f"message-{MAX_LAST_MESSAGES + 9}"
    assert newest_id in manager.last_messages
    manager.evict_last_message(newest_id)
    assert newest_id not in manager.last_messages

    group_row = ChatSession(
        session_id="db-group",
        platform="qq",
        user_id=None,
        group_id="42",
        group_name="数据库群",
        created_timestamp=datetime.now(),
        last_active_timestamp=datetime.now(),
    )
    private_row = ChatSession(
        session_id="db-private",
        platform="qq",
        user_id="42",
        user_nickname="私聊",
        created_timestamp=datetime.now(),
        last_active_timestamp=datetime.now(),
    )
    memory_group = BotChatSession("db-group", "qq", group_id="42", group_name="内存群")
    manager.sessions[memory_group.session_id] = memory_group
    unrelated = BotChatSession("unrelated", "qq", group_id="99", group_name="无关群")
    manager.sessions[unrelated.session_id] = unrelated
    query_database = _RecordingDatabase([group_row, private_row])
    monkeypatch.setattr(
        chat_manager_module,
        "get_db_session",
        lambda auto_commit=True: _DatabaseContext(query_database),
    )

    matched = manager.resolve_sessions_by_target(platform="qq", target_id="42", chat_type="group")

    assert [session.session_id for session in matched] == ["db-group"]
    assert matched[0] is memory_group
    assert len(query_database.statements) == 1
    sql = _compile_sql(query_database.statements[0])
    assert "platform" in sql
    assert "group_id" in sql
    assert "user_id" in sql
    assert "42" in sql


def test_replyer_lru_evicts_oldest_and_session() -> None:
    manager = ReplyerManager(max_repliers=2)
    assert MAX_REPLIERS == 256
    manager._cache_replyer("s1", "first")
    manager._cache_replyer("s2", "second")
    assert "s1" in manager._repliers
    manager._repliers.move_to_end("s1")
    manager._cache_replyer("s3", "third")
    assert list(manager._repliers) == ["s1", "s3"]
    assert "s2" not in manager._repliers
    assert manager._repliers["s1"] == "first"
    manager.evict("s1")
    assert "s1" not in manager._repliers
    assert manager._repliers["s3"] == "third"


@pytest.mark.asyncio
async def test_hard_limit_evicts_recent_sessions_and_cascades(monkeypatch: pytest.MonkeyPatch) -> None:
    session_ids = [f"hf-hard-{index}" for index in range(6)]
    created: Dict[str, _FakeRuntime] = {}

    class _TrackedRuntime(_FakeRuntime):
        def __init__(self, session_id: str) -> None:
            super().__init__(session_id)
            created[session_id] = self

    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.MaisakaHeartFlowChatting", _TrackedRuntime)
    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.focus_mode_manager.bind_loop", lambda: None)
    monkeypatch.setattr(HeartflowManager, "_ensure_chat_online", staticmethod(lambda _session_id: None))
    monkeypatch.setattr(
        "src.chat.heart_flow.heartflow_manager.chat_manager.get_session_by_session_id",
        lambda session_id: SimpleNamespace(session_id=session_id),
    )

    manager = HeartflowManager(max_active_chats=1, hard_max_active_sessions=5, idle_sweep_interval_seconds=3600)

    async def _allow(_session: object) -> bool:
        return True

    monkeypatch.setattr(manager, "_is_session_allowed", _allow)

    for session_id in session_ids:
        global_tool_result_store.save(session_id, "search", f"payload-{session_id}")
        global_replyer_manager._repliers[session_id] = session_id
        global_chat_manager.last_messages[session_id] = SimpleNamespace(session_id=session_id)  # type: ignore[assignment]

    try:
        for session_id in session_ids:
            runtime = await manager.get_or_create_heartflow_chat(session_id)
            assert runtime.session_id == session_id

        assert list(manager.heartflow_chat_list) == session_ids[1:]
        assert session_ids[0] not in manager._chat_create_locks
        assert all(session_id in manager._chat_create_locks for session_id in session_ids[1:])
        assert created[session_ids[0]].stopped is True
        assert created[session_ids[-1]].stopped is False
        assert global_tool_result_store.get(session_ids[0], "r1") is None
        assert global_tool_result_store.get(session_ids[1], "r1") is not None
        assert session_ids[0] not in global_replyer_manager._repliers
        assert global_replyer_manager._repliers[session_ids[1]] == session_ids[1]
        assert session_ids[0] not in global_chat_manager.last_messages
        assert session_ids[1] in global_chat_manager.last_messages

        stale = _FakeRuntime("hf-idle-old")
        fresh = _FakeRuntime("hf-idle-new")
        manager.heartflow_chat_list[stale.session_id] = stale  # type: ignore[assignment]
        manager.heartflow_chat_list[fresh.session_id] = fresh  # type: ignore[assignment]
        manager._chat_last_active_at[stale.session_id] = 0.0
        manager._chat_last_active_at[fresh.session_id] = time.time()
        manager._chat_create_locks[stale.session_id] = asyncio.Lock()
        global_tool_result_store.save(stale.session_id, "search", "stale")
        await manager._sweep_idle_chats()
        assert stale.session_id not in manager.heartflow_chat_list
        assert stale.stopped is True
        assert fresh.session_id in manager.heartflow_chat_list
        assert global_tool_result_store.get(stale.session_id, "r1") is None
    finally:
        await manager.shutdown()
        for session_id in [*session_ids, "hf-idle-old", "hf-idle-new"]:
            global_tool_result_store.clear_session(session_id)
            global_replyer_manager.evict(session_id)
            global_chat_manager.evict_last_message(session_id)


def test_chat_manager_state_lock_is_not_blocked_by_db_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    chat_manager_module = sys.modules["src.chat.message_receive.chat_manager"]
    manager = ChatManager()
    monkeypatch.setattr(chat_manager_module, "chat_manager", manager)

    existing = BotChatSession("existing", "qq", group_id="100", group_name="旧群", account_id="bot-1")
    manager.sessions[existing.session_id] = existing

    entered_db = threading.Event()
    release_db = threading.Event()

    class _BlockingDbContext:
        def __enter__(self) -> _RecordingDatabase:
            entered_db.set()
            assert release_db.wait(timeout=3.0)
            return _RecordingDatabase([])

        def __exit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(chat_manager_module, "get_db_session", lambda auto_commit=True: _BlockingDbContext())

    # 模拟外层创建路径持 _session_creation_lock 进入 DB 事务
    def create_with_lock() -> None:
        with manager._session_creation_lock:
            manager._get_or_create_session("qq", "u-new", group_id="200", account_id="bot-1")

    creator = threading.Thread(target=create_with_lock)
    creator.start()
    try:
        assert entered_db.wait(timeout=2.0)

        # 纯内存操作与 _register_loaded_session 必须只拿 _state_lock，不被 DB 创建阻塞
        existing.group_name = "新群名"
        assert "existing" in manager._dirty_session_ids

        loaded_row = ChatSession(
            session_id="loaded-1",
            platform="qq",
            user_id="u-loaded",
            created_timestamp=datetime.now(),
            last_active_timestamp=datetime.now(),
        )
        registered = manager._register_loaded_session(loaded_row, manager._revision_seq)
        assert registered is not None and registered.session_id == "loaded-1"
        assert manager.resolve_unique_outbound_route(platform="qq", target_id="100", is_group=True) == (
            "bot-1",
            None,
            False,
        )
        assert manager.get_named_session_options()["新群名"] == "existing"
    finally:
        release_db.set()
        creator.join(timeout=3.0)


def test_get_or_create_session_reuses_concurrently_registered_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
    from src.common.utils.utils_session import SessionUtils

    chat_manager_module = sys.modules["src.chat.message_receive.chat_manager"]
    manager = ChatManager()
    monkeypatch.setattr(chat_manager_module, "chat_manager", manager)

    session_id = SessionUtils.calculate_session_id("qq", user_id="u1", group_id="g-race", account_id="bot-1")
    stale_row = ChatSession(
        session_id=session_id,
        platform="qq",
        user_id=None,
        group_id="g-race",
        group_name="旧群",
        account_id=None,
        created_timestamp=datetime.now(),
        last_active_timestamp=datetime.now(),
    )
    registered_holder: List[BotChatSession] = []

    class _RaceOnExitDbContext:
        def __init__(self, rows: List[ChatSession], *, mutate_after_register: bool = False) -> None:
            self._db = _RecordingDatabase(rows)
            self._mutate_after_register = mutate_after_register

        def __enter__(self) -> _RecordingDatabase:
            return self._db

        def __exit__(self, *_args: object) -> bool:
            if not registered_holder:
                loaded = manager._register_loaded_session(stale_row, manager._revision_seq)
                assert loaded is not None
                if self._mutate_after_register:
                    loaded.group_name = "并发改名"
                registered_holder.append(loaded)
            return False

    monkeypatch.setattr(
        chat_manager_module,
        "get_db_session",
        lambda auto_commit=True: _RaceOnExitDbContext([stale_row]),
    )

    msg = SessionMessage(message_id="m-race", timestamp=datetime.now(), platform="qq")
    msg.message_info = MessageInfo(
        user_info=UserInfo(user_id="u1", user_nickname="U1"),
        group_info=GroupInfo(group_id="g-race", group_name="新群"),
    )
    with manager._session_creation_lock:
        created = manager._get_or_create_session("qq", "u1", group_id="g-race", account_id="bot-1", message=msg)

    assert len(registered_holder) == 1
    canonical = registered_holder[0]
    assert created is canonical
    assert manager.sessions[session_id] is canonical
    assert canonical.account_id == "bot-1"
    assert canonical.group_name == "新群"
    assert session_id not in manager._dirty_session_ids

    canonical.group_name = "再改名"
    assert session_id in manager._dirty_session_ids
    manager._save_session(canonical)
    assert session_id not in manager._dirty_session_ids

    # 并发登记后立即被修改成脏对象时，仍复用同一实例且不覆盖并发修改。
    dirty_manager = ChatManager()
    monkeypatch.setattr(chat_manager_module, "chat_manager", dirty_manager)
    registered_holder.clear()
    manager = dirty_manager
    monkeypatch.setattr(
        chat_manager_module,
        "get_db_session",
        lambda auto_commit=True: _RaceOnExitDbContext([stale_row], mutate_after_register=True),
    )

    msg_without_name = SessionMessage(message_id="m-race-dirty", timestamp=datetime.now(), platform="qq")
    msg_without_name.message_info = MessageInfo(
        user_info=UserInfo(user_id="u1", user_nickname="U1"),
        group_info=GroupInfo(group_id="g-race", group_name=""),
    )
    with dirty_manager._session_creation_lock:
        dirty_created = dirty_manager._get_or_create_session(
            "qq", "u1", group_id="g-race", account_id="bot-1", message=msg_without_name
        )

    assert dirty_created is registered_holder[0]
    assert dirty_manager.sessions[session_id] is dirty_created
    assert dirty_created.group_name == "并发改名"
    assert dirty_created.account_id == "bot-1"
    assert session_id in dirty_manager._dirty_session_ids


@pytest.mark.asyncio
async def test_heartflow_sweep_isolates_errors_and_shutdown_does_not_rethrow_sweep_failure() -> None:
    class _BrokenChat(_FakeRuntime):
        stop_pending = False

        async def stop(self) -> None:
            raise RuntimeError("stop failed")

    class _GoodChat(_FakeRuntime):
        stop_pending = False

    manager = HeartflowManager(
        max_active_chats=10,
        hard_max_active_sessions=10,
        active_retention_seconds=60.0,
        idle_sweep_interval_seconds=3600.0,
    )
    broken = _BrokenChat("broken-idle")
    good = _GoodChat("good-idle")
    active = _GoodChat("active-chat")
    manager.heartflow_chat_list["broken-idle"] = broken  # type: ignore[assignment]
    manager.heartflow_chat_list["good-idle"] = good  # type: ignore[assignment]
    manager.heartflow_chat_list["active-chat"] = active  # type: ignore[assignment]
    manager._chat_last_active_at["broken-idle"] = 0.0
    manager._chat_last_active_at["good-idle"] = 0.0
    manager._chat_last_active_at["active-chat"] = time.time()

    await manager._sweep_idle_chats()
    assert good.stopped is True
    assert "good-idle" not in manager.heartflow_chat_list
    assert "broken-idle" in manager.heartflow_chat_list

    # 模拟后台巡检任务此前已带异常退出，shutdown 不得重抛旧错并应停掉其余活跃会话
    async def _crashed_sweep() -> None:
        raise RuntimeError("old sweep crash")

    crashed_task = asyncio.create_task(_crashed_sweep())
    await asyncio.sleep(0)
    assert crashed_task.done()
    manager._idle_sweep_task = crashed_task

    with pytest.raises(RuntimeError, match="1 个聊天运行实例未能停止"):
        await manager.shutdown()
    assert active.stopped is True


def test_image_receive_compressor_keeps_forward_node_non_empty_on_discard(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.chat.message_receive.image_receive_compressor import process_received_images_in_message
    from src.common.data_models.message_component_data_model import (
        ForwardComponent,
        ForwardNodeComponent,
        ImageComponent,
        MessageSequence,
        TextComponent,
    )
    from src.config.config import global_config

    monkeypatch.setattr(global_config.visual, "handle_oversized_images", True)
    monkeypatch.setattr(global_config.visual, "max_image_size_mb", 0.001)
    monkeypatch.setattr(global_config.visual, "oversized_image_handle_method", "discard")

    oversized = ImageComponent(binary_hash="h1", content="", binary_data=b"x" * 4096)
    node = ForwardComponent(user_nickname="Alice", message_id="m1", content=[oversized])
    seq = MessageSequence([ForwardNodeComponent(forward_components=[node])])

    report = process_received_images_in_message(seq.components)
    assert report.discarded_count == 1
    assert len(node.content) == 1
    assert isinstance(node.content[0], TextComponent)
    assert node.content[0].text == "[图片过大已丢弃]"
    restored = MessageSequence.from_dict(seq.to_dict())
    assert isinstance(restored.components[0], ForwardNodeComponent)


@pytest.mark.asyncio
async def test_forward_empty_id_and_cycle_detection_do_not_deadlock() -> None:
    from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
    from src.common.data_models.message_component_data_model import (
        ForwardComponent,
        ForwardNodeComponent,
        MessageSequence,
        ReplyComponent,
        TextComponent,
    )

    msg = SessionMessage(message_id="fwd-cycle", timestamp=datetime.now(), platform="qq")
    msg.message_info = MessageInfo(user_info=UserInfo(user_id="u1", user_nickname="U1"))
    node1 = ForwardComponent(
        user_nickname="A",
        user_id="ua",
        message_id="m1",
        content=[TextComponent("hi"), ReplyComponent(target_message_id="m2")],
    )
    node2 = ForwardComponent(
        user_nickname="B",
        user_id="ub",
        message_id="m2",
        content=[TextComponent("yo"), ReplyComponent(target_message_id="m1")],
    )
    node_empty1 = ForwardComponent(
        user_nickname="C",
        user_id="uc",
        message_id="",
        content=[TextComponent("c1"), ReplyComponent(target_message_id="")],
    )
    node_empty2 = ForwardComponent(
        user_nickname="D",
        user_id="ud",
        message_id="",
        content=[TextComponent("c2")],
    )
    msg.raw_message = MessageSequence([ForwardNodeComponent([node1, node2, node_empty1, node_empty2])])

    await asyncio.wait_for(
        msg.process(enable_heavy_media_analysis=False, enable_voice_transcription=False),
        timeout=2.0,
    )
    assert msg.processed_plain_text is not None
    assert "[循环引用消息]" in msg.processed_plain_text
    assert "c1" in msg.processed_plain_text and "c2" in msg.processed_plain_text


@pytest.mark.asyncio
async def test_voice_retry_reloads_binary_after_store_clears_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.common.data_models.message_component_data_model import VoiceComponent
    from src.common.utils import utils_message, utils_voice

    voice_bytes = b"RIFF-voice-payload"
    voice = VoiceComponent(binary_hash="", binary_data=voice_bytes)

    async def fake_store(component: VoiceComponent) -> None:
        component.binary_hash = "saved-voice-hash"
        component.binary_data = b""

    async def fake_load(self: VoiceComponent) -> None:
        assert self.binary_hash == "saved-voice-hash"
        self.binary_data = voice_bytes

    seen_audio: list[bytes] = []

    async def fake_asr(data: bytes) -> str | None:
        seen_audio.append(data)
        if len(seen_audio) == 1:
            raise RuntimeError("temporary asr failure")
        return "转写成功"

    monkeypatch.setattr(utils_message.MessageUtils, "store_voice_component_async", staticmethod(fake_store))
    monkeypatch.setattr(VoiceComponent, "load_voice_binary", fake_load)
    monkeypatch.setattr(utils_voice, "get_voice_text", fake_asr)

    msg = SessionMessage(message_id="voice-retry", timestamp=datetime.now(), platform="qq")
    with pytest.raises(RuntimeError, match="temporary asr failure"):
        await msg.process_voice_component(voice)
    assert voice.binary_data == b""

    result = await msg.process_voice_component(voice)
    assert result == "[语音: 转写成功]"
    assert seen_audio == [voice_bytes, voice_bytes]
    assert voice.binary_data == b""


@pytest.mark.asyncio
async def test_empty_voice_payload_with_asr_disabled_falls_back_without_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.common.data_models.message_component_data_model import VoiceComponent
    from src.config.config import global_config

    monkeypatch.setattr(global_config.voice, "enable_asr", False)

    voice = VoiceComponent(binary_hash="", binary_data=b"")
    msg = SessionMessage(message_id="voice-empty", timestamp=datetime.now(), platform="qq")

    result = await msg.process_voice_component(voice)
    assert result == "[语音消息，转录失败]"
    assert voice.content == "[语音消息，转录失败]"


def test_statistic_stat_period_is_readonly_across_cache_hit_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from src.chat.utils import statistic

    now = datetime(2026, 10, 27, 12, 0, 0)
    start = now - timedelta(days=2)
    old_record = {
        "timestamp": start + timedelta(hours=1),
        "request_type": "replyer",
        "model_api_provider_name": "p1",
        "model_assign_name": "m1",
        "model_name": "m1",
        "task_name": "replyer",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.1,
        "time_cost": 1.0,
        "cached_tokens": 0,
        "cache_creation_tokens": 0,
    }
    records = [old_record]

    class _Cache:
        def __init__(self) -> None:
            self.value: object = None

        def load(self) -> object:
            return self.value

        def save(self, value: object) -> bool:
            self.value = value
            return True

    cache = _Cache()
    monkeypatch.setattr(statistic, "full_statistics_cache", cache)
    monkeypatch.setattr(
        statistic,
        "fetch_model_usage_since",
        lambda since: (r for r in records if r["timestamp"] >= since),
    )

    task = object.__new__(statistic.StatisticOutputTask)
    task.stat_period = (("all_time", now - start),)
    task.all_time_start_time = start
    task.name_mapping = {}
    monkeypatch.setattr(task, "_collect_online_time_for_period", lambda periods, _now: {k: {} for k, _ in periods})
    monkeypatch.setattr(task, "_collect_message_count_for_period", lambda periods: {k: {} for k, _ in periods})
    monkeypatch.setattr(task, "_refresh_all_time_duration_stats", lambda _data: None)

    first = task._collect_all_statistics(now)
    assert first["all_time"]["total_requests"] == 1

    # 命中缓存时执行增量统计，不得原地改写 task.stat_period
    second = task._collect_all_statistics(now + timedelta(minutes=15))
    assert second["all_time"]["total_requests"] == 1
    assert task.stat_period == (("all_time", now - start),)

    # 缓存失效回退全量统计时，仍从 all_time_start_time 重扫完整历史，不丢失 old_record
    cache.value = None
    rebuilt = task._collect_all_statistics(now + timedelta(minutes=30))
    assert rebuilt["all_time"]["total_requests"] == 1
