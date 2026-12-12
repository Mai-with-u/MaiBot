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
    manager._cache_replyer("maisaka:s1", "first")
    manager._cache_replyer("maisaka:s2", "second")
    assert "maisaka:s1" in manager._repliers
    manager._repliers.move_to_end("maisaka:s1")
    manager._cache_replyer("default:s3", "third")
    assert list(manager._repliers) == ["maisaka:s1", "default:s3"]
    assert "maisaka:s2" not in manager._repliers
    assert manager._repliers["maisaka:s1"] == "first"
    manager.evict("s1")
    assert "maisaka:s1" not in manager._repliers
    assert manager._repliers["default:s3"] == "third"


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
        global_replyer_manager._repliers[f"maisaka:{session_id}"] = session_id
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
        assert f"maisaka:{session_ids[0]}" not in global_replyer_manager._repliers
        assert global_replyer_manager._repliers[f"maisaka:{session_ids[1]}"] == session_ids[1]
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
