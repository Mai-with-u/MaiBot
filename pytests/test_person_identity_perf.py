"""人物身份别名缓存与未变群名片跳过写盘。"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

from sqlmodel import Session, SQLModel, create_engine, select

import asyncio
import json
import pytest
import sqlite3

from src.common.database.database_model import PersonInfo
from src.person_info import identity
from src.person_info import person_info as person_runtime
from src.person_info.identity import invalidate_alias_cache
from src.person_info.person_info import Person


def _alias_payload() -> str:
    return json.dumps(
        {
            "version": 1,
            "aliases": {"qq": {"old": "mid", "mid": "new"}},
            "private_routes": [
                {
                    "platform": "qq",
                    "user_id": "new",
                    "account_id": "bot",
                    "scope": "scope-a",
                    "transport_user_id": "physical",
                }
            ],
            "user_transports": {"qq": {"new": "fallback"}},
        },
        ensure_ascii=False,
    )


def test_resolve_aliases_connects_once_until_invalidated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    database = data / "MaiBot.db"
    with sqlite3.connect(database) as conn:
        conn.execute(
            "CREATE TABLE person_identity_state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO person_identity_state VALUES (1, ?)", (_alias_payload(),))
    monkeypatch.setattr(identity, "get_instance_root", lambda: tmp_path)
    invalidate_alias_cache()
    connects = {"n": 0}
    real_connect = identity.sqlite3.connect

    def counting_connect(*args, **kwargs):
        connects["n"] += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(identity.sqlite3, "connect", counting_connect)
    canonical = identity.person_id_for("qq", "new")
    for _ in range(100):
        assert identity.resolve_user_id("qq", "old") == "new"
        assert identity.resolve_person_id(identity.person_id_for("qq", "old")) == canonical
        assert identity.resolve_person_id(identity.person_id_for("qq", "mid")) == canonical
    assert connects["n"] == 1
    assert identity.resolve_private_transport_user("qq", "new", "bot", "scope-a") == "physical"
    assert identity.resolve_private_transport_user("qq", "new", "", "") == "fallback"
    assert connects["n"] == 1
    state = identity.load_aliases(data / "person_identity_aliases.json")
    assert "person_id_reverse" not in state
    assert "private_route_index" not in state
    json.dumps(state)
    invalidate_alias_cache()
    assert identity.resolve_user_id("qq", "old") == "new"
    assert connects["n"] == 2


def test_unchanged_group_cardname_skips_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'person.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(identity, "get_instance_root", lambda: tmp_path)

    @contextmanager
    def isolated_session(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(person_runtime, "get_db_session", isolated_session)
    sync_calls = {"n": 0}
    original_sync = Person.sync_to_database

    def counting_sync(self) -> None:
        sync_calls["n"] += 1
        original_sync(self)

    monkeypatch.setattr(Person, "sync_to_database", counting_sync)
    person = Person.register_person("qq", "100", "昵称", "group-1", "旧名片")
    assert person is not None
    sync_calls["n"] = 0
    person.add_group_nick_name("group-1", "旧名片")
    assert sync_calls["n"] == 0
    person.add_group_nick_name("group-1", "新名片")
    assert sync_calls["n"] == 1
    with Session(engine) as session:
        row = session.exec(select(PersonInfo).where(PersonInfo.person_id == person.person_id)).one()
        group_cards = row.group_cardname
        assert group_cards is not None
        assert json.loads(group_cards) == [{"group_id": "group-1", "group_cardname": "新名片"}]
    engine.dispose()


def test_repeat_register_person_hits_memory_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'person.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(identity, "get_instance_root", lambda: tmp_path)
    db_calls = {"n": 0}

    @contextmanager
    def counting_session(auto_commit: bool = True) -> Iterator[Session]:
        db_calls["n"] += 1
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(person_runtime, "get_db_session", counting_session)
    first = Person.register_person("qq", "200", "同一昵称", "group-9", "同一名片")
    assert first is not None
    assert db_calls["n"] > 0
    db_calls["n"] = 0
    second = Person.register_person("qq", "200", "同一昵称", "group-9", "同一名片")
    assert second is not None
    assert second.person_id == first.person_id
    assert db_calls["n"] == 0
    engine.dispose()


def test_alias_cache_loaded_respects_ttl_and_caches_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    database = data / "MaiBot.db"
    with sqlite3.connect(database) as conn:
        conn.execute(
            "CREATE TABLE person_identity_state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO person_identity_state VALUES (1, ?)", (_alias_payload(),))

    clock = {"now": 100.0}
    monkeypatch.setattr(identity, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(identity, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    identity.invalidate_alias_cache()
    assert not identity.alias_cache_loaded()

    resolve_calls = {"n": 0}
    original_resolve = Path.resolve

    def counting_resolve(self: Path, strict: bool = False) -> Path:
        resolve_calls["n"] += 1
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    assert identity.resolve_user_id("qq", "old") == "new"
    initial_resolves = resolve_calls["n"]
    assert initial_resolves > 0
    assert identity.alias_cache_loaded()

    clock["now"] += 1.5
    assert identity.alias_cache_loaded()
    for _ in range(50):
        assert identity.resolve_user_id("qq", "old") == "new"
        assert identity.alias_cache_loaded()
    assert resolve_calls["n"] == initial_resolves

    clock["now"] += 0.6
    assert not identity.alias_cache_loaded()
    identity.invalidate_alias_cache()


@pytest.mark.asyncio
async def test_load_aliases_stale_while_revalidate_on_running_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import threading

    data = tmp_path / "data"
    data.mkdir()
    alias_path = data / "person_identity_aliases.json"
    db_path = data / "MaiBot.db"
    payload_1 = json.dumps({"version": 1, "aliases": {"qq": {"old": "v1"}}, "private_routes": []})
    payload_2 = json.dumps({"version": 1, "aliases": {"qq": {"old": "v2"}}, "private_routes": []})

    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE person_identity_state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)")
        writer.execute("INSERT INTO person_identity_state VALUES (1, ?)", (payload_1,))
        writer.commit()

        clock = {"now": 200.0}
        monkeypatch.setattr(identity, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
        identity.invalidate_alias_cache()

        assert identity.load_aliases(alias_path)["aliases"]["qq"]["old"] == "v1"

        db_mtime_before = db_path.stat().st_mtime_ns
        writer.execute("INSERT OR REPLACE INTO person_identity_state VALUES (1, ?)", (payload_2,))
        writer.commit()
        os.utime(db_path, ns=(db_mtime_before, db_mtime_before))
        wal_file = data / "MaiBot.db-wal"
        wal_stat = wal_file.stat()
        os.utime(wal_file, ns=(wal_stat.st_atime_ns, wal_stat.st_mtime_ns + 2_000_000))

        loop_tid = threading.get_ident()
        connect_tids: list[int] = []
        refresh_done = asyncio.Event()
        running_loop = asyncio.get_running_loop()
        real_connect = identity.sqlite3.connect

        def tracking_connect(*args, **kwargs):
            connect_tids.append(threading.get_ident())
            try:
                return real_connect(*args, **kwargs)
            finally:
                running_loop.call_soon_threadsafe(refresh_done.set)

        monkeypatch.setattr(identity.sqlite3, "connect", tracking_connect)
        clock["now"] += 3.0
        # 事件循环上已有旧缓存时，立即返回旧值并在后台线程异步刷新。
        stale = identity.load_aliases(alias_path)
        assert stale["aliases"]["qq"]["old"] == "v1"
        await asyncio.wait_for(refresh_done.wait(), timeout=2.0)
        # 等待 executor 写回缓存完成。
        for _ in range(50):
            if identity.load_aliases(alias_path)["aliases"]["qq"]["old"] == "v2":
                break
            await asyncio.sleep(0.01)

        assert connect_tids
        assert all(tid != loop_tid for tid in connect_tids)
        assert identity.load_aliases(alias_path)["aliases"]["qq"]["old"] == "v2"
    finally:
        writer.close()
        identity.invalidate_alias_cache()


def test_register_person_syncs_changed_nickname_without_repeat_db_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'person.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(identity, "get_instance_root", lambda: tmp_path)
    identity.invalidate_alias_cache()
    person_runtime.invalidate_known_person_cache()
    db_calls = {"n": 0}

    @contextmanager
    def counting_session(auto_commit: bool = True) -> Iterator[Session]:
        db_calls["n"] += 1
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(person_runtime, "get_db_session", counting_session)
    try:
        first = Person.register_person("qq", "300", "旧昵称", "group-1", "名片A")
        assert first is not None
        assert first.nickname == "旧昵称"
        assert identity.load_aliases(tmp_path / "data" / "person_identity_aliases.json") is not None

        db_calls["n"] = 0
        updated = Person.register_person("qq", "300", "新昵称", "group-1", "名片A")
        assert updated is not None
        assert updated.nickname == "新昵称"
        assert db_calls["n"] > 0

        with Session(engine) as session:
            row = session.exec(select(PersonInfo).where(PersonInfo.person_id == first.person_id)).one()
            assert row.user_nickname == "新昵称"

        db_calls["n"] = 0
        assert Person.has_unchanged_registration("qq", "300", "新昵称", "group-1", "名片A")
        repeat = Person.register_person("qq", "300", "新昵称", "group-1", "名片A")
        assert repeat is not None
        assert repeat.nickname == "新昵称"
        assert db_calls["n"] == 0
    finally:
        person_runtime.invalidate_known_person_cache()
        identity.invalidate_alias_cache()
        engine.dispose()
