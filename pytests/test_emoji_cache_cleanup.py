"""表情原件和描述缓存各自的保留期，以及禁用记录的持久性。"""

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

from sqlalchemy.engine import Engine
from sqlmodel import SQLModel, Session, create_engine, select

import pytest

from src.common.database.database_model import Images
from src.common.database.migrations import create_database_migration_bootstrapper
from src.common.database.migrations.builtin import V63_SCHEMA_VERSION, V64_SCHEMA_VERSION
from src.config.official_configs import EmojiCacheCleanupConfig
from src.emoji_system import emoji_cache_cleanup as cleanup


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine, tables=[SQLModel.metadata.tables["images"]])

    @contextmanager
    def db(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(cleanup, "get_db_session", db)
    monkeypatch.setattr(cleanup, "EMOJI_DIR", tmp_path)
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)
    try:
        yield engine
    finally:
        engine.dispose()


def _cleanup_at(monkeypatch: pytest.MonkeyPatch, now: datetime) -> cleanup.EmojiCacheCleanupResult:
    monkeypatch.setattr(cleanup, "datetime", SimpleNamespace(now=lambda: now))
    config = EmojiCacheCleanupConfig(emoji_file_retention_days=30, no_file_record_retention_days=30)
    return cleanup.run_emoji_cache_cleanup(config)


def test_description_retention_starts_at_removal_and_preserves_bans(
    cache: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 4, 1)
    old = now - timedelta(days=31)
    with Session(cache) as session:
        for name in ("cached", "banned", "registered"):
            path = tmp_path / f"{name}.png"
            path.write_bytes(b"emoji")
            session.add(
                Images(
                    image_hash=name,
                    description="微笑",
                    full_path=path.name,
                    record_time=old,
                    last_used_time=old,
                    is_banned=name == "banned",
                    is_registered=name == "registered",
                )
            )
        session.commit()

    result = _cleanup_at(monkeypatch, now)
    assert (result.removed_files, result.removed_records) == (2, 0)
    assert [path.name for path in tmp_path.iterdir()] == ["registered.png"]
    with Session(cache) as session:
        rows = {item.image_hash: item for item in session.exec(select(Images))}
        assert rows["cached"].description == "微笑"
        assert rows["cached"].file_missing_since == rows["banned"].file_missing_since == now
        assert rows["cached"].last_used_time == rows["cached"].record_time == old
        assert rows["registered"].file_missing_since is None

    assert _cleanup_at(monkeypatch, now + timedelta(days=29)).removed_records == 0
    assert _cleanup_at(monkeypatch, now + timedelta(days=30)).removed_records == 1
    with Session(cache) as session:
        rows = {item.image_hash: item for item in session.exec(select(Images))}
        assert set(rows) == {"registered", "banned"}
        assert rows["banned"].is_banned


@pytest.mark.parametrize("already_missing", [True, False])
def test_missing_file_first_observation_and_restore(
    cache: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    already_missing: bool,
) -> None:
    now = datetime(2026, 4, 1)
    with Session(cache) as session:
        session.add(
            Images(
                image_hash="legacy",
                description="微笑",
                full_path="legacy.png",
                record_time=now - timedelta(days=100),
                no_file_flag=already_missing,
            )
        )
        session.commit()
    assert _cleanup_at(monkeypatch, now).marked_no_file_records == 1
    with Session(cache) as session:
        assert session.exec(select(Images)).one().file_missing_since == now

    path = tmp_path / "legacy.png"
    path.touch()
    assert _cleanup_at(monkeypatch, now + timedelta(days=31)).restored_file_flags == 1
    with Session(cache) as session:
        row = session.exec(select(Images)).one()
        assert not row.no_file_flag and row.file_missing_since is None
    path.unlink()
    assert _cleanup_at(monkeypatch, now + timedelta(days=32)).marked_no_file_records == 1
    assert _cleanup_at(monkeypatch, now + timedelta(days=61)).removed_records == 0


def test_v63_upgrade_preserves_missing_emoji_and_detects_new_column() -> None:
    engine = create_engine("sqlite://")
    bootstrap = create_database_migration_bootstrapper(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE images (id INTEGER PRIMARY KEY, no_file_flag BOOLEAN, is_banned BOOLEAN)"
        )
        connection.exec_driver_sql("INSERT INTO images VALUES (1, 1, 1)")
        connection.exec_driver_sql(
            "CREATE TABLE jargons (id, scope_kind, scope_id, baseline_id, archived, revision, contributing_chats, allow_update)"
        )
        for table in ("jargon_learning_records", "jargon_evidence_links", "jargon_snapshot_members"):
            connection.exec_driver_sql(f"CREATE TABLE {table} (id)")
        assert bootstrap.manager.resolver.resolve(connection).version == V63_SCHEMA_VERSION
        connection.exec_driver_sql("PRAGMA user_version = 63")
    bootstrap.manager.migrate(target_version=V64_SCHEMA_VERSION)
    with engine.begin() as connection:
        assert connection.exec_driver_sql("PRAGMA user_version").scalar_one() == V64_SCHEMA_VERSION
        assert connection.exec_driver_sql("SELECT * FROM images").one() == (1, 1, 1, None)
        connection.exec_driver_sql("PRAGMA user_version = 0")
        assert bootstrap.manager.resolver.resolve(connection).version == V64_SCHEMA_VERSION
    engine.dispose()
