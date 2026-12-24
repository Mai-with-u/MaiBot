"""人物身份别名缓存与未变群名片跳过写盘。"""

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlmodel import Session, SQLModel, create_engine, select

import json
import pytest
import sqlite3

from src.common.database.database_model import PersonInfo
from src.person_info import identity
from src.person_info import person_info as person_runtime
from src.person_info.identity import invalidate_alias_cache
from src.person_info.person_info import Person


@pytest.mark.parametrize("platform", ["qq", "adapter-qq"])
def test_person_id_preserves_historical_database_key(platform: str) -> None:
    assert identity.person_id_for(platform, "1001") == "1bc8b8291fd69e22a81527169ba22c7d"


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
