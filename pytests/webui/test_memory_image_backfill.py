from contextlib import contextmanager
from types import SimpleNamespace

import threading

import pytest

from pytests.A_memorix_test.test_image_memory_runtime import _png
from src.A_memorix.core.image.asset_store import ImageAssetStore
from src.webui.routers import memory as routes


@pytest.mark.asyncio
async def test_writeback_jobs_show_real_chat_names_and_retry(monkeypatch, tmp_path):
    from src.services.image_writeback_journal import ImageWritebackJournal
    from src.services.memory_flow_service import ImageMemoryWritebackService

    service = ImageMemoryWritebackService(tmp_path / "jobs.sqlite3")
    journal = ImageWritebackJournal(service._journal_path)
    journal.enqueue("real", "message-1")
    job = journal.next_job()
    assert job is not None
    journal.fail(job, "原图缓存已缺失", max_attempts=1)
    monkeypatch.setattr(routes.memory_automation_service, "image_writeback", service)
    in_memory_session = SimpleNamespace(session_id="real")
    cold_session = SimpleNamespace(session_id="cold")
    journal = ImageWritebackJournal(service._journal_path)
    journal.enqueue("cold", "message-2")
    job2 = journal.next_job()
    assert job2 is not None
    journal.fail(job2, "次要失败", max_attempts=1)
    journal.enqueue("missing", "message-3")
    job3 = journal.next_job()
    assert job3 is not None
    journal.fail(job3, "已删会话失败", max_attempts=1)

    load_calls: list[list[str]] = []
    monkeypatch.setattr(
        routes._chat_manager,
        "get_session_by_session_id",
        lambda key: in_memory_session if key == "real" else None,
    )

    @contextmanager
    def fake_db_session(**kwargs):
        del kwargs
        yield SimpleNamespace()

    def fake_load_chat_sessions(missing_ids, _db_session):
        load_calls.append(list(missing_ids))
        return {"cold": cold_session} if "cold" in missing_ids else {}

    monkeypatch.setattr(routes, "get_db_session", fake_db_session)
    monkeypatch.setattr(routes, "load_chat_sessions", fake_load_chat_sessions)
    monkeypatch.setattr(
        routes,
        "_get_chat_name",
        lambda session, _latest: {"real": "测试读书会", "cold": "归档群"}[session.session_id],
    )

    payload = routes.list_image_writeback_jobs(limit=25, offset=0, status="failed")
    assert payload["total"] == 3
    names_by_session = {item["session_id"]: item["chat_name"] for item in payload["items"]}
    assert names_by_session == {
        "real": "测试读书会",
        "cold": "归档群",
        "missing": "来源聊天流已移除",
    }
    assert load_calls == [["missing", "cold"]] or load_calls == [["cold", "missing"]]
    assert routes.retry_image_writeback_jobs() == {"success": True, "count": 3}
    assert service.list_jobs("failed")["total"] == 0
    assert service.list_jobs("pending")["total"] == 3
    assert service._worker_task is None


class _Image:
    def __init__(self, payload: bytes, *, missing: bool = False) -> None:
        self.payload = payload
        self.binary_data = b""
        self.missing = missing

    async def load_image_binary(self) -> None:
        if self.missing:
            raise FileNotFoundError("原图缓存已缺失")
        self.binary_data = self.payload


@pytest.mark.asyncio
async def test_preview_classifies_each_image_without_writing_and_execution_keeps_valid_siblings(monkeypatch, tmp_path):
    good = _png((20, 30, 40))
    messages = {
        1: SimpleNamespace(
            session_id="real",
            message_id="m1",
            raw_message=SimpleNamespace(components=[_Image(good), _Image(b"", missing=True), _Image(b"broken")]),
        ),
        2: SimpleNamespace(
            session_id="unknown", message_id="m2", raw_message=SimpleNamespace(components=[_Image(good)])
        ),
        3: SimpleNamespace(session_id="real", message_id="", raw_message=SimpleNamespace(components=[_Image(good)])),
    }
    records = [SimpleNamespace(id=key) for key in messages]

    @contextmanager
    def session(**kwargs):
        yield SimpleNamespace(exec=lambda statement: SimpleNamespace(all=lambda: records))

    monkeypatch.setattr(routes, "get_db_session", session)
    monkeypatch.setattr(routes.SessionMessage, "from_db_instance", lambda row: messages[row.id])
    monkeypatch.setattr(routes, "iter_message_image_components", lambda parts: enumerate(parts))
    monkeypatch.setattr(
        routes._chat_manager,
        "get_existing_session_by_session_id",
        lambda key: object() if key == "real" else None,
    )
    monkeypatch.setattr(routes, "_get_chat_name", lambda *args: "测试读书会")
    runtime = SimpleNamespace(asset_store=ImageAssetStore(tmp_path, max_bytes=10000, max_pixels=1000))
    monkeypatch.setattr(routes, "get_runtime_kernel", lambda: SimpleNamespace(image_memory_runtime=runtime))
    written = []

    async def write(message, *, component_paths):
        written.extend((message.message_id, path) for path in component_paths)

    monkeypatch.setattr(routes.memory_automation_service.image_writeback, "_handle_message", write)
    preview = await routes.backfill_image_memories(limit=100, before_id=None, upper_id=None, preview=True)
    assert written == []
    assert preview["counts"] == {
        "ready": 1,
        "missing_file": 1,
        "invalid_image": 1,
        "missing_chat": 1,
        "missing_source": 1,
    }
    assert preview["upper_id"] == 3
    executed = await routes.backfill_image_memories(limit=100, before_id=None, upper_id=3, preview=False)
    assert written == [("m1", 0)]
    assert executed["processed_messages"] == 1
    assert executed["failed_messages"] == 3
    assert executed["counts"]["processed"] == 1


@pytest.mark.asyncio
async def test_backfill_prepares_in_worker_thread_dedups_sessions_and_calls_public_api(monkeypatch, tmp_path):
    good = _png((20, 30, 40))
    messages = {
        1: SimpleNamespace(
            session_id="chat-shared",
            message_id="m1",
            raw_message=SimpleNamespace(components=[_Image(good), _Image(good)]),
        ),
        2: SimpleNamespace(
            session_id="chat-shared",
            message_id="m2",
            raw_message=SimpleNamespace(components=[_Image(good)]),
        ),
    }
    records = [SimpleNamespace(id=key) for key in messages]
    main_thread_id = threading.get_ident()
    lookup_calls: list[tuple[str, int]] = []
    name_calls: list[int] = []
    deserialized_threads: list[int] = []

    @contextmanager
    def session(**kwargs):
        del kwargs
        yield SimpleNamespace(exec=lambda _statement: SimpleNamespace(all=lambda: records))

    def fake_from_db(row):
        deserialized_threads.append(threading.get_ident())
        return messages[row.id]

    def fake_get_existing_session(session_id: str):
        lookup_calls.append((session_id, threading.get_ident()))
        return SimpleNamespace(session_id=session_id)

    def fake_get_chat_name(_session, _latest):
        name_calls.append(threading.get_ident())
        return "共享测试群"

    monkeypatch.setattr(routes, "get_db_session", session)
    monkeypatch.setattr(routes.SessionMessage, "from_db_instance", fake_from_db)
    monkeypatch.setattr(routes, "iter_message_image_components", lambda parts: list(enumerate(parts)))
    monkeypatch.setattr(routes._chat_manager, "get_existing_session_by_session_id", fake_get_existing_session)
    monkeypatch.setattr(routes, "_get_chat_name", fake_get_chat_name)
    runtime = SimpleNamespace(asset_store=ImageAssetStore(tmp_path, max_bytes=10000, max_pixels=1000))
    monkeypatch.setattr(routes, "get_runtime_kernel", lambda: SimpleNamespace(image_memory_runtime=runtime))

    backfill_calls: list[tuple[str, list[int]]] = []

    async def fake_backfill_message(message, *, component_paths=None):
        backfill_calls.append((message.message_id, list(component_paths or [])))
        return True

    monkeypatch.setattr(routes.memory_automation_service.image_writeback, "backfill_message", fake_backfill_message)
    result = await routes.backfill_image_memories(limit=100, before_id=None, upper_id=None, preview=False)

    assert result["success"] is True
    assert result["counts"] == {"processed": 3}
    assert backfill_calls == [("m1", [0]), ("m1", [1]), ("m2", [0])]
    assert all(tid != main_thread_id for tid in deserialized_threads)
    assert len(lookup_calls) == 1
    assert lookup_calls[0][0] == "chat-shared"
    assert lookup_calls[0][1] != main_thread_id
    assert len(name_calls) == 1
    assert name_calls[0] != main_thread_id
