"""插件数据库能力必须区分正常空结果和事务失败。"""

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import Table, inspect
from sqlmodel import Session, create_engine
import pytest

from src.common.database.database_model import ToolRecord
from src.plugin_runtime.capabilities.data import RuntimeDataCapabilityMixin
from src.services import database_service


@pytest.mark.asyncio
@pytest.mark.parametrize("query_type", ["create", "get", "update", "delete", "count"])
async def test_plugin_database_query_reports_database_errors(query_type: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(auto_commit: bool = True) -> None:
        raise OSError("database offline")

    monkeypatch.setattr(database_service, "get_db_session", unavailable)
    result = await RuntimeDataCapabilityMixin()._cap_database_query(
        "demo",
        "database.query",
        {"model_name": "ToolRecord", "query_type": query_type, "data": {"tool_name": "test"}, "filters": {"id": 1}},
    )
    assert result == {"success": False, "error": "database offline"}


@pytest.fixture
def tool_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    engine = create_engine(f"sqlite:///{tmp_path / 'tools.db'}")
    table = inspect(ToolRecord).local_table
    assert isinstance(table, Table)
    table.create(engine)

    @contextmanager
    def isolated_session(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(database_service, "get_db_session", isolated_session)
    try:
        yield
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("tool_database")
async def test_database_empty_results_and_field_errors() -> None:
    assert await database_service.db_get(ToolRecord) == []
    assert await database_service.db_get(ToolRecord, single_result=True) is None
    assert await database_service.db_count(ToolRecord) == 0
    assert await database_service.db_update(ToolRecord, {"tool_name": "test"}, {"id": 1}) == 0
    assert await database_service.db_delete(ToolRecord, {"id": 1}) == 0
    with pytest.raises(ValueError, match="missing_field"):
        await database_service.db_get(ToolRecord, {"missing_field": 1}, single_result=True)
    with pytest.raises(ValueError, match="missing_field"):
        await database_service.db_save(ToolRecord, {"missing_field": 1})


@pytest.mark.asyncio
@pytest.mark.usefixtures("tool_database")
async def test_database_reports_commit_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject_commit(session: Session) -> None:
        raise OSError("commit failed")

    monkeypatch.setattr(Session, "commit", reject_commit)
    with pytest.raises(OSError, match="commit failed"):
        await database_service.db_save(ToolRecord, {"tool_id": "1", "session_id": "s", "tool_name": "test"})
    assert await database_service.db_count(ToolRecord) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("tool_database")
async def test_database_upsert_and_ordered_single_result() -> None:
    for tool_id in ("1", "2"):
        await database_service.db_save(ToolRecord, {"tool_id": tool_id, "session_id": "s", "tool_name": "test"})
    saved = await database_service.db_save(ToolRecord, {"tool_name": "new"}, key_field="tool_id", key_value="2")
    assert saved["tool_name"] == "new"
    assert isinstance(saved["timestamp"], str)
    assert await database_service.db_count(ToolRecord) == 2
    assert await database_service.db_get(ToolRecord, order_by="-id", single_result=True) == saved
    assert await database_service.db_update(ToolRecord, {"tool_name": "old"}, {"tool_id": "1"}) == 1
    assert await database_service.db_delete(ToolRecord, {"tool_name": "old"}) == 1
    assert await database_service.db_get(ToolRecord) == [saved]
