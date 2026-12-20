"""聊天流删除与后台保存、运行时和新消息之间的时序。"""

from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator, List
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine, select
import asyncio
import pytest
import sys
import threading

from src.agent import planner_state
from src.chat.heart_flow import heartflow_manager as heartflow
from src.chat.message_receive.chat_manager import ChatManager
from src.chat.message_receive.message import SessionMessage
from src.cli.maisaka_cli_sender import CLI_PLATFORM_NAME
from src.common import runtime_loop
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.common.database.database_model import ChatSession, Messages
from src.core.local_operator import MAISAKA_CLI_BOT_ID
from src.files.config import FilesConfig
from src.files.store import FileStore
from src.maisaka import runtime as maisaka_runtime
from src.maisaka.monitor import event_store
from src.platform_io.adapter_policy import AdapterIdentity, AdapterPolicyManager
from src.services import chat_migration_gate
from src.webui.routers.chat import routes


def _build_session_message(*, user_text: str, timestamp: datetime) -> SessionMessage:
    message = SessionMessage(
        message_id=f"maisaka_cli_{int(timestamp.timestamp() * 1000)}",
        timestamp=timestamp,
        platform=CLI_PLATFORM_NAME,
        received_at=timestamp,
    )
    message.account_id = MAISAKA_CLI_BOT_ID
    message.message_info = MessageInfo(
        user_info=UserInfo(
            user_id="maisaka_user",
            user_nickname="用户",
            user_cardname=None,
        ),
        group_info=None,
        additional_config={},
    )
    message.raw_message = MessageSequence([TextComponent(text=user_text)])
    message.processed_plain_text = user_text
    message.initialized = True
    return message


@pytest.fixture
def chats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    engine = create_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    SQLModel.metadata.create_all(engine)
    manager = ChatManager()
    runtimes = heartflow.HeartflowManager()
    gate = chat_migration_gate.ChatMigrationGate()
    policy = AdapterPolicyManager(tmp_path / "adapter_policy.toml")
    monkeypatch.setattr(policy, "deleting_chat_overrides", Mock(wraps=policy.deleting_chat_overrides))
    manager_module = sys.modules["src.chat.message_receive.chat_manager"]

    @contextmanager
    def db(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine, autoflush=False, expire_on_commit=False) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(manager_module, "chat_manager", manager)
    monkeypatch.setattr(manager_module, "get_db_session", db)
    monkeypatch.setattr(heartflow, "chat_manager", manager)
    monkeypatch.setattr(heartflow.focus_mode_manager, "clear_context", AsyncMock())
    monkeypatch.setattr(heartflow.replyer_manager, "evict", Mock())
    monkeypatch.setattr(heartflow.tool_result_store, "clear_session", Mock())
    monkeypatch.setattr(planner_state, "reset_planner_session", AsyncMock())
    monkeypatch.setattr(chat_migration_gate, "chat_migration_gate", gate)
    monkeypatch.setattr(routes, "chat_migration_gate", gate)
    monkeypatch.setattr(routes, "get_db_session", db)
    monkeypatch.setattr(event_store, "get_db_session", db)
    monkeypatch.setattr(routes, "get_adapter_policy_manager", lambda: policy)
    monkeypatch.setattr(routes, "core_chat_manager", manager)
    monkeypatch.setattr(routes, "heartflow_manager", runtimes)
    message = _build_session_message(user_text="旧消息", timestamp=datetime.now())
    chat = manager.register_message(message)
    with db() as session:
        session.add(message.to_db_instance())
    runtime = Mock(stop=AsyncMock(), stop_pending=False)
    runtimes.heartflow_chat_list[chat.session_id] = runtime
    runtimes._chat_last_active_at[chat.session_id] = 123.0

    def stored():
        with db() as session:
            return session.exec(select(ChatSession)).all(), session.exec(select(Messages)).all()

    try:
        yield SimpleNamespace(
            engine=engine,
            manager=manager,
            runtimes=runtimes,
            runtime=runtime,
            gate=gate,
            chat=chat,
            sid=chat.session_id,
            policy=policy,
            stored=stored,
            message=message,
            clear_focus=heartflow.focus_mode_manager.clear_context,
            reset_planner=planner_state.reset_planner_session,
            evict_replyer=heartflow.replyer_manager.evict,
            clear_tools=heartflow.tool_result_store.clear_session,
        )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_delete_drains_inbound_on_main_loop_and_fences_stale_work(chats, monkeypatch):
    main_loop = asyncio.get_running_loop()
    monkeypatch.setattr(runtime_loop, "_main_loop", main_loop)
    manager, sid = chats.manager, chats.sid
    chats.chat.user_nickname = "改名前"
    old_row = chats.chat.to_db_instance()
    old_revision = manager._revision_seq
    snapshot_taken = threading.Event()
    release = threading.Event()
    save = manager._save_versioned_snapshots

    def delayed_save(snapshots):
        snapshot_taken.set()
        assert release.wait(5)
        assert save(snapshots) == 0
        return 0

    async def stop():
        assert asyncio.get_running_loop() is main_loop
        assert sid in chats.gate.blocked and sid not in chats.gate.active
        assert len((await asyncio.to_thread(chats.stored))[0]) == 1

    chats.runtime.stop.side_effect = stop
    monkeypatch.setattr(manager, "_save_versioned_snapshots", delayed_save)
    background = asyncio.create_task(asyncio.to_thread(manager.save_all_sessions))
    try:
        assert await asyncio.to_thread(snapshot_taken.wait, 5)
        chats.chat.user_nickname = "待保存"
        async with chats.gate.activity(sid):
            deletion = asyncio.create_task(asyncio.to_thread(asyncio.run, routes.delete_chat_session(sid)))
            async with asyncio.timeout(5):
                while sid not in chats.gate.blocked:
                    await asyncio.sleep(0)
            chats.runtime.stop.assert_not_awaited()
        result = await deletion
    finally:
        release.set()
        await background
    assert result["success"] and result["deleted_total"] == 2
    chats.runtime.stop.assert_awaited_once()
    chats.clear_focus.assert_awaited_once_with(sid)
    chats.reset_planner.assert_awaited_once_with(sid)
    chats.evict_replyer.assert_called_once_with(sid)
    chats.clear_tools.assert_called_once_with(sid)
    assert sid not in chats.gate.blocked
    assert sid not in chats.runtimes.heartflow_chat_list
    assert sid not in chats.runtimes._chat_last_active_at
    assert sid not in chats.runtimes._chat_create_locks
    assert sid not in manager.sessions and sid not in manager.last_messages
    assert sid not in manager._dirty_session_ids
    assert manager._register_loaded_session(old_row, old_revision) is None
    assert await asyncio.to_thread(chats.stored) == ([], [])

    monkeypatch.setattr(manager, "_save_versioned_snapshots", save)
    new_message = _build_session_message(user_text="新消息", timestamp=datetime.now())
    recreated = await manager.register_and_get_session(new_message)
    assert recreated is manager.sessions[sid] and recreated is not chats.chat
    assert manager.last_messages[sid].processed_plain_text == "新消息"
    assert await asyncio.to_thread(save, [(old_revision, old_row)]) == 0
    rows, messages = await asyncio.to_thread(chats.stored)
    assert len(rows) == 1 and rows[0].user_nickname == "用户" and not messages


@pytest.mark.asyncio
async def test_delete_removes_observation_and_detaches_only_its_own_files(
    chats: SimpleNamespace, tmp_path: Path,
) -> None:
    sid = chats.sid
    other = "other-session"
    focus = "focus:team"
    files = await asyncio.to_thread(FileStore, tmp_path / "files", chats.engine, FilesConfig())
    asset = await asyncio.to_thread(files.begin_upload, sid, "shared.txt")
    await asyncio.to_thread(files.append, asset.file_ref, asset.transfer_id, b"shared")
    await asyncio.to_thread(files.finish, asset.file_ref, asset.transfer_id)
    await asyncio.to_thread(files.grant, asset.file_ref, other)
    for source in (sid, other):
        payload = {"session_id": source, "content": source, "message_id": source}
        await asyncio.to_thread(event_store.record_monitor_event, "message.ingested", payload)
        await asyncio.to_thread(
            event_store.record_monitor_event, "message.ingested",
            {**payload, "session_id": focus, "source_session_id": source},
        )

    async def replay(session_id: str) -> List[str]:
        page = await asyncio.to_thread(event_store.load_session_event_page, session_id=session_id)
        return [event["data"]["content"] for event in page.events]

    chats.policy.deleting_chat_overrides.side_effect = OSError("策略写入失败")
    with pytest.raises(OSError, match="策略写入失败"):
        await routes.delete_chat_session(sid)
    assert await replay(sid) == [sid]
    assert await replay(focus) == [sid, other]
    assert await asyncio.to_thread(files.read_bytes, asset.file_ref, sid) == b"shared"

    chats.policy.deleting_chat_overrides.side_effect = None
    result = await routes.delete_chat_session(sid)
    assert isinstance(result["items"], list)
    counts = {item["key"]: item["count"] for item in result["items"]}
    assert await replay(sid) == []
    assert await replay(other) == [other]
    assert await replay(focus) == [other]
    assert counts["maisaka_monitor_events"] == 2 and counts["file_bindings"] == 1
    recreated = await chats.manager.register_and_get_session(chats.message)
    assert recreated.session_id == sid
    assert await asyncio.to_thread(files.list, sid) == []
    with pytest.raises(PermissionError):
        await asyncio.to_thread(files.read_bytes, asset.file_ref, sid)
    assert await asyncio.to_thread(files.read_bytes, asset.file_ref, other) == b"shared"


@pytest.mark.asyncio
async def test_failed_creation_is_not_visible_and_retry_uses_one_lookup(chats, monkeypatch):
    await routes.delete_chat_session(chats.sid)
    manager, sid = chats.manager, chats.sid
    commit = Session.commit

    def fail_new_session(session):
        if any(isinstance(record, ChatSession) for record in session.new):
            raise OSError("创建提交失败")
        commit(session)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", fail_new_session)
        with pytest.raises(OSError, match="创建提交失败"):
            await manager.register_and_get_session(chats.message)
    assert manager.get_session_by_session_id(sid) is None
    assert sid not in manager.last_messages and sid not in manager._dirty_session_ids
    assert await asyncio.to_thread(chats.stored) == ([], [])

    statements = []
    event.listen(chats.engine, "before_cursor_execute", lambda conn, cursor, stmt, *args: statements.append(stmt))
    fresh = await manager.register_and_get_session(chats.message)
    assert fresh is manager.sessions[sid] and fresh is not chats.chat
    assert sum(stmt.startswith("SELECT") for stmt in statements) == 1
    rows, messages = await asyncio.to_thread(chats.stored)
    assert [row.session_id for row in rows] == [sid] and not messages


@pytest.mark.asyncio
async def test_delete_waits_for_an_already_writing_snapshot(chats, monkeypatch):
    writing, deleting, release = threading.Event(), threading.Event(), threading.Event()
    write = chats.manager._save_session_snapshots
    delete = routes._delete_chat_session_scope

    def delayed_write(snapshots):
        writing.set()
        assert release.wait(5)
        write(snapshots)

    def start_delete(row):
        deleting.set()
        return delete(row)

    monkeypatch.setattr(chats.manager, "_save_session_snapshots", delayed_write)
    monkeypatch.setattr(routes, "_delete_chat_session_scope", start_delete)
    chats.chat.user_nickname = "写入中"
    background = asyncio.create_task(asyncio.to_thread(chats.manager.save_all_sessions))
    try:
        assert await asyncio.to_thread(writing.wait, 5)
        deletion = asyncio.create_task(routes.delete_chat_session(chats.sid))
        assert await asyncio.to_thread(deleting.wait, 5)
        assert chats.manager._db_save_lock.locked() and not deletion.done()
        assert chats.sid in chats.gate.blocked
    finally:
        release.set()
        await background
    assert (await deletion)["success"]
    assert await asyncio.to_thread(chats.stored) == ([], [])


@pytest.mark.asyncio
async def test_delete_waits_for_startup_before_clearing_the_cache(chats, monkeypatch):
    sid = chats.sid
    started, release = asyncio.Event(), asyncio.Event()

    async def start():
        started.set()
        await release.wait()

    chats.runtimes.heartflow_chat_list.pop(sid)
    chats.runtime.start = start
    monkeypatch.setattr(heartflow, "MaisakaHeartFlowChatting", Mock(return_value=chats.runtime))
    monkeypatch.setattr(heartflow.focus_mode_manager, "bind_loop", Mock())
    monkeypatch.setattr(heartflow.chat_pause_state, "is_paused", Mock(return_value=False))
    monkeypatch.setattr(chats.runtimes, "_ensure_idle_sweep_started", Mock())
    monkeypatch.setattr(chats.runtimes, "_is_session_allowed", AsyncMock(return_value=True))
    startup = asyncio.create_task(chats.runtimes.get_or_create_heartflow_chat(sid))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            deletion = asyncio.create_task(routes.delete_chat_session(sid))
            while chats.runtimes._chat_lock_refs.get(sid) != 2:
                await asyncio.sleep(0)
            assert sid in chats.gate.blocked
            chats.clear_focus.assert_not_awaited()
    finally:
        release.set()
    with pytest.raises(heartflow.ChatPausedError):
        await startup
    assert (await deletion)["success"]
    chats.runtime.stop.assert_awaited_once()
    assert sid not in chats.runtimes._chat_create_locks
    assert sid not in chats.runtimes.heartflow_chat_list


@pytest.mark.asyncio
async def test_conflict_and_stop_failure_preserve_chat_for_retry(chats, monkeypatch):
    sid = chats.sid
    monkeypatch.setattr(maisaka_runtime, "chat_manager", chats.manager)
    monkeypatch.setattr(maisaka_runtime.MaisakaHeartFlowChatting, "_emit_monitor_session_start", Mock())
    runtime = maisaka_runtime.MaisakaHeartFlowChatting(sid)
    runtime._running = True
    close = AsyncMock(side_effect=[RuntimeError("停止失败"), None])
    monkeypatch.setattr(runtime._tool_registry, "close", close)
    chats.runtimes.heartflow_chat_list[sid] = runtime
    await chats.gate.pause({sid})
    with pytest.raises(HTTPException) as conflict:
        await routes.delete_chat_session(sid)
    assert conflict.value.status_code == 409 and sid in chats.gate.blocked
    chats.gate.resume({sid})
    close.assert_not_awaited()
    with pytest.raises(RuntimeError, match="停止失败"):
        await routes.delete_chat_session(sid)
    assert chats.runtimes.heartflow_chat_list[sid] is runtime
    assert not runtime._running and runtime.stop_pending
    assert chats.runtimes._chat_last_active_at[sid] == 123.0
    assert sid not in chats.gate.blocked and chats.manager.sessions[sid] is chats.chat
    chats.policy.deleting_chat_overrides.assert_not_called()
    assert (await routes.delete_chat_session(sid))["success"]
    with pytest.raises(HTTPException) as missing:
        await routes.delete_chat_session(sid)
    assert missing.value.status_code == 404 and sid not in chats.gate.blocked
    assert close.await_count == 2 and not runtime.stop_pending


@pytest.mark.asyncio
async def test_new_message_finishes_an_interrupted_stop_before_recreating_runtime(chats, monkeypatch):
    chats.runtime.stop_pending = True
    fresh = Mock(start=AsyncMock(), stop_pending=False)
    monkeypatch.setattr(heartflow, "MaisakaHeartFlowChatting", Mock(return_value=fresh))
    monkeypatch.setattr(heartflow.focus_mode_manager, "bind_loop", Mock())
    monkeypatch.setattr(heartflow.chat_pause_state, "is_paused", lambda *args: False)
    monkeypatch.setattr(chats.runtimes, "_ensure_idle_sweep_started", Mock())
    monkeypatch.setattr(chats.runtimes, "_is_session_allowed", AsyncMock(return_value=True))
    assert await chats.runtimes.get_or_create_heartflow_chat(chats.sid) is fresh
    chats.runtime.stop.assert_awaited_once()
    fresh.start.assert_awaited_once()
    chats.clear_tools.assert_called_once_with(chats.sid)


@pytest.mark.asyncio
async def test_transaction_failure_preserves_dirty_session_and_retry_cleans_cold_caches(chats):
    chats.chat.user_nickname = "新昵称"
    chats.policy.deleting_chat_overrides.side_effect = OSError("策略文件写入失败")
    with pytest.raises(OSError, match="策略文件写入失败"):
        await routes.delete_chat_session(chats.sid)
    assert chats.sid not in chats.gate.blocked
    assert chats.manager.sessions[chats.sid] is chats.chat and chats.sid in chats.manager._dirty_session_ids
    await asyncio.to_thread(chats.manager.save_all_sessions)
    rows, messages = await asyncio.to_thread(chats.stored)
    assert len(rows) == len(messages) == 1 and rows[0].user_nickname == "新昵称"
    chats.policy.deleting_chat_overrides.side_effect = None
    assert (await routes.delete_chat_session(chats.sid))["success"]
    assert chats.clear_tools.call_count == 2


@pytest.mark.asyncio
async def test_failed_database_commit_restores_policy_bytes_and_chat(chats, monkeypatch):
    identity = AdapterIdentity(platform=chats.chat.platform)
    scope = {"chat_type": "private", "target_id": chats.chat.user_id}
    policy = chats.policy
    policy.set_chat_override(identity, **scope, action="block")
    path = policy.policy_path
    original = b"# keep comment\r\n" + path.read_bytes()
    path.write_bytes(original)
    commit = Session.commit

    def fail_delete(session):
        if path.read_bytes() != original:
            assert policy.get_adapter_policy(identity)["private"]["deny_ids"] == []
            raise OSError("提交失败")
        commit(session)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "commit", fail_delete)
        with pytest.raises(OSError, match="提交失败"):
            await routes.delete_chat_session(chats.sid)
    assert path.read_bytes() == original
    assert policy.get_adapter_policy(identity)["private"]["deny_ids"] == [chats.chat.user_id]
    assert chats.manager.sessions[chats.sid] is chats.chat
    assert [len(rows) for rows in chats.stored()] == [1, 1]
    assert (await routes.delete_chat_session(chats.sid))["success"]
    assert policy.get_adapter_policy(identity)["private"]["deny_ids"] == []


@pytest.mark.asyncio
async def test_cancel_does_not_release_gate_before_commit(chats):
    deleting = threading.Event()
    release = threading.Event()

    def hold_transaction(**kwargs):
        deleting.set()
        assert release.wait(5)
        return nullcontext(0)

    chats.policy.deleting_chat_overrides.side_effect = hold_transaction
    task = asyncio.create_task(routes.delete_chat_session(chats.sid))
    try:
        assert await asyncio.to_thread(deleting.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert chats.sid in chats.gate.blocked
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert chats.sid not in chats.gate.blocked and chats.sid not in chats.manager.sessions
    assert await asyncio.to_thread(chats.stored) == ([], [])


@pytest.mark.asyncio
async def test_rename_is_persisted_off_event_loop(chats, monkeypatch):
    loop_thread = threading.get_ident()
    save = chats.manager._save_session_snapshots

    def check_write_thread(snapshots):
        assert threading.get_ident() != loop_thread
        save(snapshots)

    monkeypatch.setattr(chats.manager, "_save_session_snapshots", check_write_thread)
    chats.message.message_info.user_info.user_nickname = "新昵称"
    assert await chats.manager.register_and_get_session(chats.message) is chats.chat
    rows, _ = await asyncio.to_thread(chats.stored)
    assert rows[0].user_nickname == "新昵称"
