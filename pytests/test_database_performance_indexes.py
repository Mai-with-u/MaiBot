"""SQLite 运行期索引、连接池页缓存与图片回写日志的性能契约。"""

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import QueuePool

import pytest

from src.common.database import database as database_module
from src.services import image_writeback_journal as journal_module

_SCHEMA = """
CREATE TABLE jargons (
    id INTEGER PRIMARY KEY,
    is_jargon INTEGER,
    is_global INTEGER,
    is_complete INTEGER,
    count INTEGER,
    scope_id TEXT,
    scope_kind TEXT,
    content TEXT
);
CREATE TABLE mai_messages (
    id INTEGER PRIMARY KEY,
    session_id TEXT,
    timestamp DATETIME,
    received_at DATETIME,
    reply_to TEXT,
    message_id TEXT
);
CREATE TABLE tool_records (
    id INTEGER PRIMARY KEY,
    session_id TEXT,
    timestamp DATETIME,
    tool_name TEXT
);
CREATE TABLE expressions (
    id INTEGER PRIMARY KEY,
    session_id TEXT,
    style TEXT
);
CREATE TABLE online_time (
    id INTEGER PRIMARY KEY,
    end_timestamp DATETIME
);
CREATE TABLE individuals (
    individual_id TEXT PRIMARY KEY,
    display_name TEXT
);
CREATE TABLE jargon_learning_records (
    id INTEGER PRIMARY KEY,
    scope_kind TEXT,
    scope_id TEXT,
    session_id TEXT
);
"""

_SEVEN_DAYS = 7 * 24 * 60 * 60


def _make_engine(path: Path) -> Engine:
    return create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})


def _create_schema(engine: Engine) -> None:
    raw = engine.raw_connection()
    try:
        raw.cursor().executescript(_SCHEMA)
        raw.commit()
    finally:
        raw.close()


def _plan(engine: Engine, sql: str, params: tuple = ()) -> str:
    with engine.connect() as connection:
        rows = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
    return "\n".join(str(row[-1]) for row in rows)


def _uses_index(plan: str) -> bool:
    return "USING INDEX" in plan or "USING COVERING INDEX" in plan


def _index_sql(engine: Engine, name: str) -> str:
    with engine.connect() as connection:
        row = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (name,),
        ).first()
    assert row is not None and row[0], f"缺少索引 {name}"
    return str(row[0])


def test_connection_pool_and_pragmas_shrink_cache(tmp_path: Path) -> None:
    pool = database_module.engine.pool
    assert isinstance(pool, QueuePool)
    assert pool.size() == 4
    assert pool._max_overflow == 4
    assert pool._pre_ping is False

    probe = _make_engine(tmp_path / "pragma.sqlite3")
    with probe.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA cache_size").scalar() == -16000
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 15000
        assert connection.exec_driver_sql("PRAGMA temp_store").scalar() == 2
        assert connection.exec_driver_sql("PRAGMA mmap_size").scalar() == 268435456
        assert connection.exec_driver_sql("PRAGMA synchronous").scalar() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    probe.dispose()


def test_runtime_indexes_serve_hot_queries_without_temp_btree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _make_engine(tmp_path / "indexes.sqlite3")
    _create_schema(engine)
    monkeypatch.setattr(database_module, "engine", engine)

    database_module.ensure_runtime_performance_indexes()

    descending = _plan(
        engine,
        "SELECT id FROM mai_messages WHERE session_id=? ORDER BY timestamp DESC, id DESC",
        ("session",),
    )
    ascending = _plan(
        engine,
        "SELECT id FROM mai_messages WHERE session_id=? ORDER BY timestamp ASC, id ASC",
        ("session",),
    )
    assert "TEMP B-TREE" not in descending
    assert "TEMP B-TREE" not in ascending
    assert _uses_index(descending)
    assert _uses_index(ascending)

    hot_queries = (
        ("SELECT id FROM mai_messages WHERE reply_to=?", ("reply",)),
        ("SELECT COUNT(*) FROM mai_messages WHERE session_id=? AND message_id != 'notice'", ("session",)),
        ("SELECT id FROM expressions WHERE session_id=?", ("session",)),
        (
            "SELECT id FROM tool_records WHERE session_id=? AND timestamp >= ? ORDER BY timestamp",
            ("session", "2020-01-01"),
        ),
        ("SELECT individual_id FROM individuals WHERE display_name=?", ("name",)),
    )
    for sql, params in hot_queries:
        plan = _plan(engine, sql, params)
        assert _uses_index(plan), plan
        assert "SCAN" not in plan, plan

    journal_module.ImageWritebackJournal(tmp_path / "jobs.sqlite3")
    journal_engine = create_engine(f"sqlite:///{tmp_path / 'jobs.sqlite3'}")
    journal_plan = _plan(
        journal_engine,
        "SELECT session_id, message_id FROM image_writeback_jobs "
        "WHERE status='pending' ORDER BY retry_at, updated_at",
    )
    assert "ix_image_writeback_pending" in journal_plan
    assert _uses_index(journal_plan)
    pending_lookup = _plan(
        journal_engine,
        "SELECT session_id, message_id FROM image_writeback_jobs "
        "WHERE status='pending' AND retry_at<=? ORDER BY retry_at, updated_at",
        (0,),
    )
    assert "ix_image_writeback_pending" in pending_lookup
    assert _uses_index(pending_lookup)
    assert "SCAN" not in pending_lookup
    journal_engine.dispose()


def test_descending_session_timestamp_index_rebuilds_to_ascending_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _make_engine(tmp_path / "legacy.sqlite3")
    _create_schema(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE INDEX ix_mai_messages_session_id_timestamp "
            "ON mai_messages (session_id, timestamp DESC)"
        )
    monkeypatch.setattr(database_module, "engine", engine)

    database_module.ensure_runtime_performance_indexes()
    rebuilt = _index_sql(engine, "ix_mai_messages_session_id_timestamp")
    assert "DESC" not in rebuilt
    assert "session_id" in rebuilt and "timestamp" in rebuilt

    database_module.ensure_runtime_performance_indexes()
    assert _index_sql(engine, "ix_mai_messages_session_id_timestamp") == rebuilt
    with engine.connect() as connection:
        count = connection.exec_driver_sql(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name=?",
            ("ix_mai_messages_session_id_timestamp",),
        ).scalar()
    assert count == 1
    engine.dispose()


def test_image_writeback_journal_reuses_connection_and_purges_old_done_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect_count = 0
    original_connect = journal_module.sqlite3.connect

    def counting_connect(*args, **kwargs):
        nonlocal connect_count
        connect_count += 1
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(journal_module.sqlite3, "connect", counting_connect)
    now = 1_700_000_000.0
    monkeypatch.setattr(journal_module.time, "time", lambda: now - _SEVEN_DAYS - 1)

    journal = journal_module.ImageWritebackJournal(tmp_path / "jobs.sqlite3")
    journal.enqueue("chat", "old")
    journal.complete("chat", "old")

    monkeypatch.setattr(journal_module.time, "time", lambda: now)
    journal.enqueue("chat", "fresh")
    journal.next_job()
    journal.complete("chat", "fresh")

    assert connect_count == 1
    done_ids = {item["message_id"] for item in journal.list_jobs("done", 25, 0)["items"]}
    assert done_ids == {"fresh"}
