"""形式化不变量反例回归与随机状态机属性测试（Property-Based Tests）。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import asyncio
import importlib
import json
import os
import random
import sqlite3
import threading

import pytest
from pydantic import ValidationError
from sqlalchemy import Table, inspect as sa_inspect
from sqlmodel import Session, SQLModel, create_engine, select
from starlette.websockets import WebSocketState

from src.chat.heart_flow import heartflow_manager as hf_module
from src.chat.heart_flow.heartflow_manager import HeartflowManager
from src.chat.message_receive.chat_manager import BotChatSession, ChatManager
from src.chat.utils import statistic as stat_module
from src.common.database.database_model import ChatSession, OnlineTime
from src.files.config import FilesConfig
from src.files.models import FileAsset, FileBinding, FileParse
from src.files.store import FileBusyError, FileStore
from src.maisaka.tool_result_store import ToolResultStore
from src.person_info import identity
from src.person_info.person_info import (
    Person,
    _KNOWN_PERSON_CACHE,
    _person_from_registration_cache,
    _registration_unchanged,
    _remember_known_person,
    invalidate_known_person_cache,
)
from src.plugin_runtime.protocol.codec import MsgPackCodec
from src.plugin_runtime.protocol.envelope import Envelope, MessageType
from src.services import statistics_aggregation_service as agg_service
from src.webui.routers.websocket.manager import UnifiedWebSocketManager, _is_droppable_frame


def _model_table(model: type) -> Table:
    table = sa_inspect(model).local_table
    assert isinstance(table, Table)
    return table


# ============================================================================
# I1: HeartflowManager 并发创建/淘汰串行化与无死锁属性测试
# ============================================================================


class _FakeHeartflowChat:
    stop_pending = False

    def __init__(self, session_id: str, rng: random.Random) -> None:
        self.session_id = session_id
        self._rng = rng
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        await asyncio.sleep(self._rng.uniform(0.0, 0.002))
        self.started = True

    async def stop(self) -> None:
        await asyncio.sleep(self._rng.uniform(0.0, 0.003))
        self.stopped = True


async def _run_heartflow_seed(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    manager = HeartflowManager(
        max_active_chats=2,
        hard_max_active_sessions=2,
        active_retention_seconds=60.0,
        idle_sweep_interval_seconds=3600.0,
    )

    live_tool_cache: set[str] = set()
    live_replyer_cache: set[str] = set()
    live_last_msg_cache: set[str] = set()

    def make_chat(session_id: str) -> _FakeHeartflowChat:
        live_tool_cache.add(session_id)
        live_replyer_cache.add(session_id)
        live_last_msg_cache.add(session_id)
        return _FakeHeartflowChat(session_id=session_id, rng=rng)

    async def allow_all(_session: Any) -> bool:
        return True

    monkeypatch.setattr(hf_module, "MaisakaHeartFlowChatting", make_chat)
    monkeypatch.setattr(hf_module.focus_mode_manager, "bind_loop", lambda: None)

    async def noop_clear_context(_sid: str) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(hf_module.focus_mode_manager, "clear_context", noop_clear_context)
    monkeypatch.setattr(hf_module.tool_result_store, "clear_session", live_tool_cache.discard)
    monkeypatch.setattr(hf_module.replyer_manager, "evict", live_replyer_cache.discard)
    monkeypatch.setattr(hf_module.chat_manager, "evict_last_message", live_last_msg_cache.discard)
    monkeypatch.setattr(hf_module.chat_manager, "get_session_by_session_id", lambda sid: object() if sid else None)
    monkeypatch.setattr(manager, "_ensure_chat_online", lambda _sid: None)
    monkeypatch.setattr(manager, "_is_session_allowed", allow_all)

    session_pool = ["s0", "s1", "s2"]

    try:
        async def worker(worker_idx: int) -> None:
            local_rng = random.Random(seed * 100 + worker_idx)
            for _ in range(18):
                sid = local_rng.choice(session_pool)
                action = local_rng.randrange(4)
                if action in (0, 1):
                    chat = await manager.get_or_create_heartflow_chat(sid)
                    assert isinstance(chat, _FakeHeartflowChat)
                    assert chat.started
                elif action == 2:
                    await manager._evict_chat(sid, reason="hard_limit")
                else:
                    other = local_rng.choice(session_pool)
                    await manager.stop_migrating_chats({sid, other})

        await asyncio.wait_for(asyncio.gather(*(worker(i) for i in range(5))), timeout=5.0)

        assert len(manager.heartflow_chat_list) <= manager.hard_max_active_sessions
        assert manager._chat_lock_refs == {}
        assert set(manager._chat_create_locks.keys()) == set(manager.heartflow_chat_list.keys())
        for active_sid, active_chat in manager.heartflow_chat_list.items():
            assert isinstance(active_chat, _FakeHeartflowChat)
            assert not active_chat.stopped
            assert active_sid in live_tool_cache
            assert active_sid in live_replyer_cache
            assert active_sid in live_last_msg_cache
    finally:
        await manager._cancel_idle_sweep()


@pytest.mark.asyncio
async def test_pbt_heartflow_manager_concurrent_create_evict_invariants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """随机并发交错 get_or_create / _evict_chat / stop_migrating_chats 不破坏实例缓存且无死锁。"""

    for seed in range(25):
        await _run_heartflow_seed(seed, monkeypatch)


# ============================================================================
# I2: Person 快照完整性、失效钩子与 identity.py WAL/JSON 缓存签名属性测试
# ============================================================================


def test_pbt_person_registration_cache_snapshot_and_invalidation() -> None:
    """随机自定义 person_name、individual_id、know_times 与失效操作始终保持字段无损。"""

    invalidate_known_person_cache()
    rng = random.Random(20261205)
    try:
        for idx in range(80):
            person_id = f"pid_{idx % 8}"
            platform = "qq"
            user_id = f"1000{idx % 8}"
            nickname = f"raw_nick_{rng.randint(1, 50)}"
            custom_name = nickname if rng.random() < 0.3 else f"备注名_{rng.randint(1, 999)}"
            individual_id = "" if rng.random() < 0.25 else f"ind_{rng.randint(1, 50)}"
            know_times = rng.randint(1, 500)
            know_since = 1700000000.0 + rng.uniform(0, 10000)
            last_know = know_since + rng.uniform(0, 5000)
            cards = [{"group_id": f"g{g}", "group_cardname": f"card_{rng.randint(1, 99)}"} for g in range(rng.randint(0, 3))]

            source = Person.__new__(Person)
            source.person_id = person_id
            source.platform = platform
            source.user_id = user_id
            source.nickname = nickname
            source.is_known = True
            source.person_name = custom_name
            source.individual_id = individual_id
            source._loaded_individual_profile = (individual_id, custom_name, True) if individual_id else None
            source.know_times = know_times
            source.know_since = know_since
            source.last_know = last_know
            source.group_cardname_list = cards

            _remember_known_person(source)
            assert _registration_unchanged(person_id, nickname, None, None)

            restored = _person_from_registration_cache(Person, platform, user_id, person_id)
            assert restored is not None
            assert restored.nickname == nickname
            assert restored.person_name == custom_name
            assert restored.individual_id == individual_id
            assert restored.know_times == know_times
            assert restored.know_since == know_since
            assert restored.last_know == last_know
            assert restored.group_cardname_list == cards

            if rng.random() < 0.4:
                invalidate_known_person_cache(person_id)
                assert person_id not in _KNOWN_PERSON_CACHE
                assert _person_from_registration_cache(Person, platform, user_id, person_id) is None
    finally:
        invalidate_known_person_cache()


def test_pbt_identity_alias_cache_tracks_wal_and_json_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite WAL 未 checkpoint 提交与纯 JSON 模式写入都能在刷新窗口后触发重新加载。"""

    identity.invalidate_alias_cache()
    fake_clock = {"now": 100.0}
    monkeypatch.setattr(identity.time, "monotonic", lambda: fake_clock["now"])

    # 场景 A：纯 JSON 模式（MaiBot.db 不存在）
    json_dir = tmp_path / "json_only"
    json_dir.mkdir()
    alias_json = json_dir / "aliases.json"
    alias_json.write_text(
        json.dumps({"version": 1, "aliases": {"qq": {"legacy_1": "canonical_1"}}, "private_routes": []}),
        encoding="utf-8",
    )

    loaded_1 = identity.load_aliases(alias_json)
    assert loaded_1["aliases"]["qq"]["legacy_1"] == "canonical_1"

    fake_clock["now"] += 3.0
    alias_json.write_text(
        json.dumps(
            {
                "version": 1,
                "aliases": {"qq": {"legacy_1": "canonical_2", "legacy_2": "canonical_2"}},
                "private_routes": [],
            }
        ),
        encoding="utf-8",
    )
    stat = alias_json.stat()
    os.utime(alias_json, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    loaded_2 = identity.load_aliases(alias_json)
    assert loaded_2["aliases"]["qq"]["legacy_1"] == "canonical_2"
    assert loaded_2["aliases"]["qq"]["legacy_2"] == "canonical_2"

    # 场景 B：SQLite WAL 模式（写入仅推进 MaiBot.db-wal，主库 mtime 不变）
    identity.invalidate_alias_cache()
    wal_dir = tmp_path / "wal_mode"
    wal_dir.mkdir()
    wal_alias_json = wal_dir / "aliases.json"
    db_path = wal_dir / "MaiBot.db"

    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE person_identity_state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        payload_1 = json.dumps({"version": 1, "aliases": {"qq": {"old_a": "canon_a"}}, "private_routes": []})
        writer.execute("INSERT INTO person_identity_state VALUES (1, ?)", (payload_1,))
        writer.commit()

        db_mtime_before = db_path.stat().st_mtime_ns
        loaded_wal_1 = identity.load_aliases(wal_alias_json)
        assert loaded_wal_1["aliases"]["qq"] == {"old_a": "canon_a"}

        payload_2 = json.dumps(
            {"version": 1, "aliases": {"qq": {"old_a": "canon_a", "old_b": "canon_b"}}, "private_routes": []}
        )
        writer.execute("INSERT OR REPLACE INTO person_identity_state VALUES (1, ?)", (payload_2,))
        writer.commit()
        os.utime(db_path, ns=(db_mtime_before, db_mtime_before))
        wal_file = wal_dir / "MaiBot.db-wal"
        assert wal_file.exists()
        wal_stat = wal_file.stat()
        os.utime(wal_file, ns=(wal_stat.st_atime_ns, wal_stat.st_mtime_ns + 2_000_000))

        fake_clock["now"] += 3.0
        loaded_wal_2 = identity.load_aliases(wal_alias_json)
        assert loaded_wal_2["aliases"]["qq"] == {"old_a": "canon_a", "old_b": "canon_b"}
    finally:
        writer.close()
        identity.invalidate_alias_cache()


# ============================================================================
# I3: UnifiedWebSocketManager 背压保序与控制帧不丢失属性测试
# ============================================================================


class _StalledWebSocket:
    def __init__(self) -> None:
        self.sent: List[str] = []
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.first_send_entered = asyncio.Event()
        self.unblock = asyncio.Event()

    async def accept(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        self.first_send_entered.set()
        await self.unblock.wait()
        self.sent.append(text)

    async def close(self) -> None:
        self.client_state = WebSocketState.DISCONNECTED
        self.application_state = WebSocketState.DISCONNECTED


@pytest.mark.asyncio
async def test_pbt_websocket_backpressure_preserves_control_frames_and_causal_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """慢客户端积压溢出时，非可丢弃帧零丢失、因果顺序不乱，且客户端增量解码状态机收敛一致。"""

    from src.webui.routers.websocket import manager as ws_mod

    monkeypatch.setattr(ws_mod, "_SEND_QUEUE_MAXSIZE", 32)

    for seed in range(15):
        rng = random.Random(seed)
        manager = UnifiedWebSocketManager()
        socket = _StalledWebSocket()
        conn = await manager.connect("c1", socket)  # type: ignore[arg-type]

        # 第 0 帧进入 send_text 挂起，使后续帧全部在有界队列内竞争
        await manager.send_pong("c1", 0.0)
        await asyncio.wait_for(socket.first_send_entered.wait(), timeout=1.0)

        expected_critical_seqs: List[int] = []
        latest_round_state: Dict[str, Any] = {}
        seq = 1

        # 先压入初始 snapshot（位于队列头部！）
        await manager.send_event("c1", "maisaka_monitor", "snapshot", {"seq": seq, "sessions": []})
        expected_critical_seqs.append(seq)
        seq += 1

        for step in range(120):
            kind = rng.randrange(10)
            if kind < 5:
                await manager.send_event("c1", "logs", "entry", {"seq": seq, "msg": f"log-{step}"})
            elif kind < 8:
                round_data = {
                    "session_id": "s1",
                    "run_id": "run_1",
                    "cycle_id": 1,
                    "event_id": seq,
                    "status": "running",
                    "step": step,
                    "seq": seq,
                    "tools": [{"tool_name": "search", "ok": True}],
                }
                latest_round_state = dict(round_data)
                await manager.send_event("c1", "maisaka_monitor", "planner.progress", round_data, session="s1")
            elif kind == 8 and len(expected_critical_seqs) < 20:
                await manager.send_event("c1", "maisaka_monitor", "planner.reset", {"seq": seq}, session="s1")
                expected_critical_seqs.append(seq)
                latest_round_state = {}
            elif len(expected_critical_seqs) < 20:
                if rng.random() < 0.5:
                    await manager.send_event(
                        "c1",
                        "logs",
                        "entry",
                        {"seq": seq, "replayed": True, "msg": "history"},
                    )
                else:
                    final_round = {
                        "session_id": "s1",
                        "run_id": "run_1",
                        "cycle_id": 1,
                        "event_id": seq,
                        "status": "done",
                        "step": step,
                        "seq": seq,
                        "tools": [{"tool_name": "reply", "ok": True}],
                    }
                    latest_round_state = dict(final_round)
                    await manager.send_event("c1", "maisaka_monitor", "planner.finalized", final_round, session="s1")
                expected_critical_seqs.append(seq)
            seq += 1

        # 末尾收尾终态帧
        terminal_round = {
            "session_id": "s1",
            "run_id": "run_1",
            "cycle_id": 1,
            "event_id": seq,
            "status": "completed",
            "step": 999,
            "seq": seq,
            "tools": [{"tool_name": "reply", "ok": True}],
        }
        latest_round_state = dict(terminal_round)
        await manager.send_event("c1", "maisaka_monitor", "planner.finalized", terminal_round, session="s1")
        expected_critical_seqs.append(seq)

        assert conn.send_queue.qsize() <= 32
        assert "c1" in manager.connections

        socket.unblock.set()
        while not conn.send_queue.empty():
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.005)
        await manager.disconnect("c1")

        decoded_frames = [json.loads(raw) for raw in socket.sent]
        critical_received: List[int] = []
        reconstructed_round: Optional[Dict[str, Any]] = None

        for frame in decoded_frames:
            if frame.get("op") == "event":
                data = frame.get("data", {})
                event_name = frame.get("event")
                if event_name == "planner.reset":
                    reconstructed_round = None
                    critical_received.append(data["seq"])
                elif event_name in {"snapshot", "sessions.snapshot", "stage.snapshot", "subagent.history"}:
                    critical_received.append(data["seq"])
                elif event_name == "entry" and data.get("replayed") is True:
                    critical_received.append(data["seq"])
                elif event_name in {"planner.progress", "planner.finalized"}:
                    reconstructed_round = dict(data)
                    if event_name == "planner.finalized":
                        critical_received.append(data["seq"])
                elif event_name == "planner.delta":
                    assert reconstructed_round is not None, "收到增量帧前必须已有基准帧（快照/重置未被乱序后置）"
                    for k, v in data.get("changes", {}).items():
                        reconstructed_round[k] = v
                    for k in data.get("removed_fields", []):
                        reconstructed_round.pop(k, None)
                    if "tools_from" in data:
                        reconstructed_round["tools"] = (
                            reconstructed_round["tools"][: data["tools_from"]] + data["tools"]
                        )
                    if data.get("event_type") == "planner.finalized":
                        critical_received.append(reconstructed_round["seq"])

        assert not _is_droppable_frame({"op": "event", "domain": "maisaka_monitor", "event": "snapshot", "data": {}})
        assert not _is_droppable_frame(
            {
                "op": "event",
                "domain": "plugin_progress",
                "event": "update",
                "data": {"progress": {"stage": "completed", "progress": 100, "error": None}},
            }
        )
        assert _is_droppable_frame(
            {
                "op": "event",
                "domain": "plugin_progress",
                "event": "update",
                "data": {"progress": {"stage": "downloading", "progress": 45, "error": None}},
            }
        )
        assert critical_received == expected_critical_seqs
        assert reconstructed_round == latest_round_state


# ============================================================================
# I4 & 2a: ChatManager 单调版本防旧快照回退与单次批量 IN 查询属性测试
# ============================================================================


def test_pbt_chat_manager_monotonic_revision_and_batch_in_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧快照延迟落盘或异常回滚绝不覆盖更新版本，且批量保存仅触发一次 SELECT IN 查询。"""

    engine = create_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    SQLModel.metadata.create_all(engine, tables=[_model_table(ChatSession)])
    select_queries: List[str] = []

    @contextmanager
    def fake_db_session(*_args: Any, **_kwargs: Any):
        raw_session = Session(engine, expire_on_commit=False)
        orig_exec = raw_session.exec

        def counting_exec(statement: Any, *a: Any, **kw: Any) -> Any:
            sql_str = str(statement)
            if sql_str.lstrip().upper().startswith("SELECT"):
                select_queries.append(sql_str)
            return orig_exec(statement, *a, **kw)

        monkeypatch.setattr(raw_session, "exec", counting_exec)
        try:
            yield raw_session
            raw_session.commit()
        except Exception:
            raw_session.rollback()
            raise
        finally:
            raw_session.close()

    # 包 __init__ 把同名实例挂到包属性上，import 得到的是实例而不是模块。
    chat_manager_module = importlib.import_module("src.chat.message_receive.chat_manager")
    monkeypatch.setattr(chat_manager_module, "get_db_session", fake_db_session)

    manager = ChatManager()
    created_at = datetime(2026, 1, 1)
    for idx in range(6):
        sid = f"sess_{idx}"
        chat_session = BotChatSession(
            session_id=sid,
            platform="qq",
            user_id=f"u_{idx}",
            group_id=None,
            created_timestamp=created_at,
            last_active_timestamp=created_at + timedelta(seconds=idx),
        )
        manager.sessions[sid] = chat_session
        manager._mark_dirty_locked(sid)

    select_queries.clear()
    manager.save_all_sessions()
    assert len(select_queries) == 1

    # 构造并发乱序交错：线程 A 已捕获旧版本快照 (rev_old)，但在获取 _db_save_lock 前，
    # 线程 B 修改并成功调用 _save_session 写入新版本 (rev_new > rev_old)。
    target = manager.sessions["sess_0"]
    target.last_active_timestamp = datetime(2020, 1, 1)
    manager._mark_dirty_locked("sess_0")
    with manager._session_creation_lock:
        stale_rev = manager._next_revision_locked("sess_0")
        manager._dirty_session_ids.discard("sess_0")
        stale_snapshot = target.to_db_instance()

    fresh_active = datetime(2026, 6, 1)
    target.last_active_timestamp = fresh_active
    manager._save_session(target)

    # 此时延迟到达的旧快照尝试落盘，必须被跳过
    saved = manager._save_versioned_snapshots([(stale_rev, stale_snapshot)])
    assert saved == 0

    with Session(engine) as verify_session:
        row = verify_session.exec(select(ChatSession).where(ChatSession.session_id == "sess_0")).one()
        assert row.last_active_timestamp == fresh_active


# ============================================================================
# I5: FileStore.read_bytes open_readers 读租约防并发清理属性测试
# ============================================================================


def test_pbt_filestore_read_bytes_open_readers_blocks_concurrent_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发 remove + cleanup 在 read_bytes 磁盘读取与哈希校验期间不能删掉底层 .blob 原件。"""

    engine = create_engine(f"sqlite:///{tmp_path / 'files.sqlite'}")
    SQLModel.metadata.create_all(
        engine,
        tables=[_model_table(FileAsset), _model_table(FileBinding), _model_table(FileParse)],
    )
    store = FileStore(tmp_path / "files", engine, FilesConfig())
    payload = b"maibot-filestore-concurrency-lease-" * 256
    started = store.begin_upload("s1", "doc.bin", "application/octet-stream")
    store.append(started.file_ref, started.transfer_id, payload)
    asset = store.finish(started.file_ref, started.transfer_id)

    entered_disk_read = threading.Event()
    allow_finish_read = threading.Event()
    real_path_method = store.path

    class _PausedPath:
        def __init__(self, underlying: Path) -> None:
            self._underlying = underlying

        def read_bytes(self) -> bytes:
            entered_disk_read.set()
            assert allow_finish_read.wait(timeout=3.0)
            return self._underlying.read_bytes()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._underlying, name)

    monkeypatch.setattr(store, "path", lambda ref: _PausedPath(real_path_method(ref)) if ref == asset.file_ref else real_path_method(ref))

    read_result: Dict[str, Any] = {}

    def reader() -> None:
        try:
            read_result["data"] = store.read_bytes(asset.file_ref, "s1")
        except BaseException as exc:
            read_result["error"] = exc

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    assert entered_disk_read.wait(timeout=3.0)

    # 读租约持有期间 remove 必须失败，cleanup 也不能删掉底层原件。
    with pytest.raises(FileBusyError):
        store.remove(asset.file_ref)
    store.cleanup()
    assert real_path_method(asset.file_ref).exists()

    allow_finish_read.set()
    reader_thread.join(timeout=3.0)

    assert "error" not in read_result
    assert read_result["data"] == payload

    store.cleanup()
    assert real_path_method(asset.file_ref).exists()
    store.remove(asset.file_ref)
    assert not real_path_method(asset.file_ref).exists()


# ============================================================================
# I6 & Part 2: OnlineTimeRecordTask 线程卸载、统计单次扫描等价性与 MsgPackCodec 属性测试
# ============================================================================


@pytest.mark.asyncio
async def test_online_time_record_task_runs_db_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OnlineTimeRecordTask.run 必须在工作线程执行同步 SQLite 事务，不占用主事件循环线程。"""

    import src.common.database.database as db_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'online.db'}")
    SQLModel.metadata.create_all(engine, tables=[_model_table(OnlineTime)])
    observed_threads: List[int] = []

    @contextmanager
    def fake_db_session(*_args: Any, **_kwargs: Any):
        observed_threads.append(threading.get_ident())
        with Session(engine) as session:
            yield session
            session.commit()

    monkeypatch.setattr(db_mod, "get_db_session", fake_db_session)

    task = stat_module.OnlineTimeRecordTask()
    observed_threads.clear()
    loop_thread = threading.get_ident()
    await task.run()
    await task.run()

    assert task.record_id is not None
    assert observed_threads
    assert all(tid != loop_thread for tid in observed_threads)


def test_pbt_statistics_multi_period_single_pass_equivalence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """随机消息、迁移副本与工具调用记录下，单次条件聚合与逐时段多次扫描结果严格一致。"""

    engine = create_engine(f"sqlite:///{tmp_path / 'stats_pbt.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE mai_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME,
                received_at DATETIME,
                group_id TEXT,
                group_name TEXT,
                user_id TEXT,
                user_nickname TEXT
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE tool_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME,
                tool_name TEXT
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE chat_migration_copies (
                table_name TEXT NOT NULL,
                target_key TEXT NOT NULL
            )
            """
        )

    @contextmanager
    def fake_db_session(*_args: Any, **_kwargs: Any):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(agg_service, "get_db_session", fake_db_session)

    rng = random.Random(20261206)
    base_now = datetime(2026, 12, 5, 12, 0, 0)
    with engine.begin() as conn:
        for msg_id in range(1, 220):
            ts = base_now - timedelta(seconds=rng.randint(0, 40 * 86400))
            rec_at = None if rng.random() < 0.5 else ts + timedelta(seconds=rng.randint(-30, 30))
            is_group = rng.random() < 0.55
            gid = f"grp_{rng.randint(1, 6)}" if is_group else rng.choice([None, ""])
            gname = rng.choice([None, f"群名_{rng.randint(1, 15)}"]) if is_group else None
            uid = f"usr_{rng.randint(1, 8)}"
            unick = rng.choice([None, f"昵称_{rng.randint(1, 20)}"])
            conn.exec_driver_sql(
                "INSERT INTO mai_messages (id, timestamp, received_at, group_id, group_name, user_id, user_nickname) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (msg_id, ts.isoformat(sep=" "), rec_at.isoformat(sep=" ") if rec_at else None, gid, gname, uid, unick),
            )
            if rng.random() < 0.12:
                conn.exec_driver_sql(
                    "INSERT INTO chat_migration_copies (table_name, target_key) VALUES ('mai_messages', ?)",
                    (str(msg_id),),
                )

        for tool_id in range(1, 150):
            ts = base_now - timedelta(seconds=rng.randint(0, 40 * 86400))
            tname = rng.choice(["reply", "reply", "query_image_memory", "web_search"])
            conn.exec_driver_sql(
                "INSERT INTO tool_records (id, timestamp, tool_name) VALUES (?, ?, ?)",
                (tool_id, ts.isoformat(sep=" "), tname),
            )
            if rng.random() < 0.1:
                conn.exec_driver_sql(
                    "INSERT INTO chat_migration_copies (table_name, target_key) VALUES ('tool_records', ?)",
                    (str(tool_id),),
                )

    periods = [
        ("all_time", base_now - timedelta(days=45)),
        ("last_30_days", base_now - timedelta(days=30)),
        ("last_7_days", base_now - timedelta(days=7)),
        ("last_24_hours", base_now - timedelta(days=1)),
        ("last_hour", base_now - timedelta(hours=1)),
        ("last_15_minutes", base_now - timedelta(minutes=15)),
    ]

    batched_msgs = agg_service.fetch_message_counts_for_periods(periods)
    batched_tools = agg_service.count_tool_records_for_periods(periods, "reply")

    for period_key, start_dt in periods:
        expected_rows = sorted(
            agg_service.fetch_message_count_by_chat_since(start_dt),
            key=lambda r: r["chat_id"],
        )
        actual_rows = sorted(batched_msgs[period_key], key=lambda r: r["chat_id"])
        assert actual_rows == expected_rows
        assert batched_tools[period_key] == agg_service.count_tool_records_since(start_dt, "reply")


def test_pbt_msgpack_codec_envelope_roundtrip_and_strict_validation() -> None:
    """随机 Envelope 载荷编解码往返等价，且畸形字段（如 bool 冒充 int、非法枚举）严格抛出校验异常。"""

    codec = MsgPackCodec()
    rng = random.Random(42)
    msg_types = [MessageType.REQUEST, MessageType.RESPONSE, MessageType.BROADCAST]

    for idx in range(150):
        env = Envelope(
            request_id=idx + 1,
            message_type=rng.choice(msg_types),
            method=rng.choice(["plugin.invoke", "cap.send.text", ""]),
            plugin_id=rng.choice(["demo.plugin", ""]),
            timestamp_ms=1700000000000 + idx,
            timeout_ms=rng.choice([5000, 30000]),
            payload={
                "text": f"测试消息-{idx}-🚀",
                "count": rng.randint(-1000, 1000),
                "when": datetime(2026, 12, 5, 10, 30, 0),
            },
            error=None if rng.random() < 0.7 else {"code": "ERR_TEST", "message": "boom"},
        )
        encoded = codec.encode_envelope(env)
        decoded = codec.decode_envelope(encoded)
        assert decoded.model_dump() == env.model_dump()

    for invalid_raw in [
        {"request_id": "not-an-int", "message_type": "request", "payload": "bad"},
        {"request_id": 1, "message_type": "unknown_type"},
        {"request_id": 1, "message_type": "request", "error": ["not", "a", "dict"]},
        {"request_id": 1, "message_type": "request", "timestamp_ms": None},
        {"request_id": True, "message_type": "request"},
    ]:
        packed = codec.encode(invalid_raw)
        with pytest.raises(ValidationError):
            codec.decode_envelope(packed)


def test_pbt_tool_result_store_byte_conservation_and_utf8_truncation() -> None:
    """随机多字节 UTF-8 字符串截断、TTL 过期与容量淘汰始终满足字节守恒及容量硬上限。"""

    rng = random.Random(99)
    fake_now = [1000.0]
    store = ToolResultStore(
        max_total_bytes=2048,
        max_item_bytes=197,
        ttl_seconds=30.0,
        max_results_per_session=5,
        clock=lambda: fake_now[0],
    )
    alphabet = ["a", "中", "🙂", "🎉", "é", "テスト"]

    for _step in range(150):
        fake_now[0] += rng.uniform(0.0, 8.0)
        sid = f"s_{rng.randint(0, 3)}"
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 180)))

        rid = store.save(sid, "demo_tool", text)
        stored = store.get(sid, rid)
        if stored is not None:
            assert len(stored.content.encode("utf-8")) <= 197

        if rng.random() < 0.25:
            _ = store.get(sid, f"r{rng.randint(1, 10)}")
        if rng.random() < 0.15:
            store.clear_session(f"s_{rng.randint(0, 3)}")

        computed_total = sum(
            len(entry.content.encode("utf-8"))
            for bucket in store._results_by_session.values()
            for entry in bucket.values()
        )
        assert store.total_bytes == computed_total
        assert store.total_bytes <= 2048
        for bucket in store._results_by_session.values():
            assert len(bucket) <= 5
