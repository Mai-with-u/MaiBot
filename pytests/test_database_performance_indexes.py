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


def test_redundant_indexes_removed_from_models_and_v65_migration(tmp_path: Path) -> None:
    from sqlalchemy import inspect as sa_inspect
    from sqlmodel import SQLModel

    from src.common.database import database_model  # noqa: F401
    from src.common.database.migrations import create_database_migration_bootstrapper
    from src.common.database.migrations.builtin import V64_SCHEMA_VERSION, V65_SCHEMA_VERSION

    fresh_engine = _make_engine(tmp_path / "fresh.sqlite3")
    SQLModel.metadata.create_all(fresh_engine)
    inspector = sa_inspect(fresh_engine)
    message_indexes = {idx["name"] for idx in inspector.get_indexes("mai_messages")}
    tool_indexes = {idx["name"] for idx in inspector.get_indexes("tool_records")}
    with fresh_engine.connect() as conn:
        jargon_indexes = {
            row[0]
            for row in conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='jargons'"
            ).all()
        }
    assert "ix_mai_messages_session_id" not in message_indexes
    assert "ix_mai_messages_session_id_timestamp" in message_indexes
    assert "ix_tool_records_session_id" not in tool_indexes
    assert "ix_tool_records_tool_name" not in tool_indexes
    assert {"ix_tool_records_session_timestamp", "ix_tool_records_tool_name_timestamp"} <= tool_indexes
    assert "ix_jargons_content" not in jargon_indexes
    assert "ix_jargon_term" in jargon_indexes
    fresh_engine.dispose()

    legacy_engine = _make_engine(tmp_path / "v64.sqlite3")
    with legacy_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE mai_messages (id INTEGER PRIMARY KEY, session_id TEXT, timestamp DATETIME)")
        conn.exec_driver_sql("CREATE TABLE tool_records (id INTEGER PRIMARY KEY, session_id TEXT, tool_name TEXT, timestamp DATETIME)")
        conn.exec_driver_sql("CREATE TABLE jargons (id INTEGER PRIMARY KEY, content TEXT)")
        conn.exec_driver_sql("CREATE INDEX ix_mai_messages_session_id ON mai_messages (session_id)")
        conn.exec_driver_sql("CREATE INDEX ix_tool_records_session_id ON tool_records (session_id)")
        conn.exec_driver_sql("CREATE INDEX ix_tool_records_tool_name ON tool_records (tool_name)")
        conn.exec_driver_sql("CREATE INDEX ix_jargons_content ON jargons (content)")
        conn.exec_driver_sql(f"PRAGMA user_version = {V64_SCHEMA_VERSION}")

    bootstrapper = create_database_migration_bootstrapper(legacy_engine)
    bootstrapper.manager.migrate()
    with legacy_engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == V65_SCHEMA_VERSION
    legacy_inspector = sa_inspect(legacy_engine)
    assert "ix_mai_messages_session_id" not in {i["name"] for i in legacy_inspector.get_indexes("mai_messages")}
    assert "ix_mai_messages_session_id_timestamp" in {i["name"] for i in legacy_inspector.get_indexes("mai_messages")}
    assert "ix_tool_records_session_id" not in {i["name"] for i in legacy_inspector.get_indexes("tool_records")}
    assert "ix_tool_records_tool_name" not in {i["name"] for i in legacy_inspector.get_indexes("tool_records")}
    assert "ix_jargons_content" not in {i["name"] for i in legacy_inspector.get_indexes("jargons")}
    legacy_engine.dispose()


def test_ensure_runtime_indexes_restores_busy_timeout_rolls_back_and_narrows_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    engine = _make_engine(tmp_path / "tx.sqlite3")
    _create_schema(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE INDEX ix_mai_messages_session_id_timestamp ON mai_messages (session_id, timestamp DESC)"
        )
    monkeypatch.setattr(database_module, "engine", engine)

    # 1. 成功重建后，连接池连接的 busy_timeout 必须恢复 15000，且二次检查不打开写事务。
    assert database_module.ensure_runtime_performance_indexes() is True
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 15000

    # 2. 模拟重建过程中非锁类 OperationalError：回滚 DROP INDEX 且必须向上抛出，busy_timeout 仍还原。
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_mai_messages_session_id_timestamp")
        conn.exec_driver_sql(
            "CREATE INDEX ix_mai_messages_session_id_timestamp ON mai_messages (session_id, timestamp DESC)"
        )

    real_begin = engine.begin

    class _FailingConnection:
        def __init__(self, inner):
            self._inner = inner

        def exec_driver_sql(self, statement: str, *args, **kwargs):
            if "CREATE INDEX IF NOT EXISTS ix_mai_messages_session_id_timestamp" in statement:
                raise OperationalError(statement, {}, Exception("database or disk is full"))
            return self._inner.exec_driver_sql(statement, *args, **kwargs)

    class _WrappingBegin:
        def __init__(self) -> None:
            self._cm = real_begin()

        def __enter__(self):
            return _FailingConnection(self._cm.__enter__())

        def __exit__(self, exc_type, exc, tb):
            return self._cm.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(engine, "begin", _WrappingBegin)
    with pytest.raises(OperationalError, match="disk is full"):
        database_module.ensure_runtime_performance_indexes()
    # 旧索引必须因 BEGIN IMMEDIATE 回滚而保留，且 busy_timeout 还原为 15000。
    assert "DESC" in _index_sql(engine, "ix_mai_messages_session_id_timestamp")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 15000

    # 3. 锁占用 OperationalError 仅返回 False 并告警，不崩溃。
    class _LockedBegin:
        def __enter__(self):
            raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))

        def __exit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(engine, "begin", _LockedBegin)
    assert database_module.ensure_runtime_performance_indexes() is False
    engine.dispose()


def test_transactional_migration_rolls_back_ddl_on_failure(tmp_path: Path) -> None:
    from src.common.database.migrations.exceptions import DatabaseMigrationExecutionError
    from src.common.database.migrations.manager import DatabaseMigrationManager
    from src.common.database.migrations.models import MigrationStep
    from src.common.database.migrations.registry import MigrationRegistry

    engine = _make_engine(tmp_path / "ddl_rollback.sqlite3")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE sample (id INTEGER PRIMARY KEY, old_col TEXT)")
        conn.exec_driver_sql("PRAGMA user_version = 1")

    def failing_ddl_step(ctx) -> None:
        ctx.connection.exec_driver_sql("ALTER TABLE sample DROP COLUMN old_col")
        raise RuntimeError("mid-step failure")

    registry = MigrationRegistry([
        MigrationStep(version_from=1, version_to=2, name="v1_to_v2", description="test", handler=failing_ddl_step)
    ])
    manager = DatabaseMigrationManager(engine=engine, registry=registry)
    with pytest.raises(DatabaseMigrationExecutionError):
        manager.migrate(target_version=2)

    with engine.connect() as conn:
        cols = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(sample)").all()]
        assert cols == ["id", "old_col"]
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 1
    engine.dispose()
