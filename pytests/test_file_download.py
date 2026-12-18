"""在 ASGI 发送边界检查附件下载状态码与读租约。"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, Dict, Iterator, List, Tuple

from fastapi import FastAPI
from sqlalchemy import event
from sqlmodel import SQLModel, create_engine
from starlette.types import Message, Scope

import asyncio
import json
import pytest
import threading
import time

from src.common import runtime_loop
from src.files.config import FilesConfig
from src.files.http import router
from src.files.service import FileService
from src.files.store import FileStore

Download = Tuple[FastAPI, FileService, str, Scope]


@pytest.fixture
def download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Download]:
    engine = create_engine(f"sqlite:///{tmp_path / 'files.db'}")
    tables = [SQLModel.metadata.tables[name] for name in ("file_assets", "file_bindings", "file_parses")]
    SQLModel.metadata.create_all(engine, tables=tables)
    store = FileStore(tmp_path / "files", engine, FilesConfig(max_concurrent_transfers=1))
    asset = store.begin_upload("chat", "file.txt")
    store.append(asset.file_ref, asset.transfer_id, b"abcdef")
    store.finish(asset.file_ref, asset.transfer_id)
    service = FileService(store, enabled_provider=lambda: True)
    monkeypatch.setattr("src.files.http.get_file_service", lambda: service)
    token = service.ticket("download", file_ref=asset.file_ref)
    app = FastAPI()
    app.include_router(router)
    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": f"/api/files/transfers/{token}",
        "scheme": "http",
        "query_string": b"",
        "headers": [],
    }
    try:
        yield app, service, asset.file_ref, scope
    finally:
        engine.dispose()


async def _receive() -> Message:
    await asyncio.Event().wait()
    return {"type": "http.disconnect"}


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["2.3", "2.4"])
@pytest.mark.parametrize("use_range", [False, True])
async def test_full_download_slots_return_429_before_headers_and_allow_retry(
    download: Download,
    spec: str,
    use_range: bool,
) -> None:
    app, service, ref, scope = download
    scope["asgi"] = {"version": "3.0", "spec_version": spec}
    if use_range:
        scope["headers"] = [(b"range", b"bytes=1-3")]
    events: List[Message] = []

    async def send(event: Message) -> None:
        events.append(event)

    assert service.acquire_read()
    try:
        await app(scope, _receive, send)
        assert [event["status"] for event in events if event["type"] == "http.response.start"] == [429]
        assert (await asyncio.to_thread(service.store.get, ref, "chat")).open_readers == 0
        events.clear()
        await app({**scope, "method": "HEAD"}, _receive, send)
        assert events[0]["status"] == 200
    finally:
        service.release_read()

    events.clear()
    await app(scope, _receive, send)
    assert events[0]["status"] == (206 if use_range else 200)
    assert b"".join(event.get("body", b"") for event in events) == (b"bcd" if use_range else b"abcdef")
    assert (await asyncio.to_thread(service.store.get, ref, "chat")).open_readers == service._active_readers == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["2.3", "2.4"])
async def test_cancelled_download_releases_slot_and_file_lease(download: Download, spec: str) -> None:
    app, service, ref, scope = download
    scope["asgi"] = {"version": "3.0", "spec_version": spec}
    sending = asyncio.Event()

    async def send(event: Message) -> None:
        if event["type"] == "http.response.body":
            sending.set()
            await asyncio.Event().wait()

    transfer = asyncio.create_task(app(scope, _receive, send))
    try:
        await asyncio.wait_for(sending.wait(), timeout=5)
        assert (await asyncio.to_thread(service.store.get, ref, "chat")).open_readers == service._active_readers == 1
    finally:
        transfer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await transfer
    assert (await asyncio.to_thread(service.store.get, ref, "chat")).open_readers == service._active_readers == 0


@pytest.mark.asyncio
async def test_cancel_during_open_releases_reader_before_first_header(
    download: Download,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, service, ref, scope = download
    acquired = threading.Event()
    resume = threading.Event()
    reader = service.store.reader

    @contextmanager
    def paused_reader(file_ref: str) -> Iterator[BinaryIO]:
        with reader(file_ref) as handle:
            acquired.set()
            assert resume.wait(5)
            yield handle

    async def unexpected_send(event: Message) -> None:
        pytest.fail(f"取消发生在打开文件时，仍发送了 {event['type']}")

    monkeypatch.setattr(service.store, "reader", paused_reader)
    transfer = asyncio.create_task(app(scope, _receive, unexpected_send))
    try:
        assert await asyncio.to_thread(acquired.wait, 5)
        transfer.cancel()
        await asyncio.sleep(0)
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await transfer
    assert (await asyncio.to_thread(service.store.get, ref, "chat")).open_readers == service._active_readers == 0


@pytest.mark.asyncio
async def test_file_service_resolve_url_and_send_bridges_to_main_loop(
    download: Download,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _app, service, ref, _scope = download
    main_loop = asyncio.new_event_loop()
    ready = threading.Event()
    observed_loops: Dict[str, asyncio.AbstractEventLoop] = {}

    def run_main_loop() -> None:
        asyncio.set_event_loop(main_loop)
        ready.set()
        main_loop.run_forever()

    thread = threading.Thread(target=run_main_loop, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)

    try:
        runtime_loop.set_main_loop(main_loop)
        caller_loop = asyncio.get_running_loop()
        assert caller_loop is not main_loop

        async def fake_invoke_api(**_kwargs: Any) -> SimpleNamespace:
            observed_loops["resolve_url"] = asyncio.get_running_loop()
            return SimpleNamespace(error="", payload={"success": True, "result": {"url": "https://example.com/a.txt"}})

        fake_driver = SimpleNamespace(
            descriptor=SimpleNamespace(plugin_id="p1", account_id="acc", scope="sc", platform="qq")
        )
        fake_supervisor = SimpleNamespace(
            api_registry=SimpleNamespace(get_api=lambda *_args, **_kwargs: SimpleNamespace(handler_name="resolve")),
            invoke_api=fake_invoke_api,
        )
        monkeypatch.setattr(
            "src.platform_io.get_platform_io_manager",
            lambda: SimpleNamespace(driver_registry={"drv": fake_driver}),
        )
        monkeypatch.setattr(
            "src.plugin_runtime.integration.get_plugin_runtime_manager",
            lambda: SimpleNamespace(supervisors=[fake_supervisor]),
        )

        url = await service.resolve_url(
            {"driver_id": "drv", "plugin_id": "p1", "account_id": "acc", "scope": "sc", "platform": "qq"}
        )
        assert url == "https://example.com/a.txt"
        assert observed_loops["resolve_url"] is main_loop

        monkeypatch.setattr(FileService, "require_session", staticmethod(lambda sid: SimpleNamespace(session_id=sid)))

        async def fake_custom_to_stream(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
            observed_loops["send"] = asyncio.get_running_loop()
            return SimpleNamespace(message_id="msg-1")

        monkeypatch.setattr("src.services.send_service.custom_to_stream_with_message", fake_custom_to_stream)
        sent = await service.send(ref, "chat")
        assert sent["status"] == "sent"
        assert sent["message_id"] == "msg-1"
        assert observed_loops["send"] is main_loop
    finally:
        runtime_loop.set_main_loop(None)
        main_loop.call_soon_threadsafe(main_loop.stop)
        thread.join(timeout=5)
        main_loop.close()


@pytest.mark.asyncio
async def test_webui_file_router_endpoints_bridge_via_file_service_to_main_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.webui.routers import files as files_router

    engine = create_engine(f"sqlite:///{tmp_path / 'files_router.db'}")
    tables = [SQLModel.metadata.tables[name] for name in ("file_assets", "file_bindings", "file_parses")]
    SQLModel.metadata.create_all(engine, tables=tables)
    store = FileStore(tmp_path / "files", engine, FilesConfig())
    source = json.dumps({"driver_id": "drv", "plugin_id": "p1", "account_id": "acc", "scope": "sc", "platform": "qq"})
    asset = store.register_remote("chat", "m1", "note.txt", 3, "text/plain", json.loads(source), "k1")
    service = FileService(store, enabled_provider=lambda: True)

    main_loop = asyncio.new_event_loop()
    ready = threading.Event()
    observed_loops: Dict[str, asyncio.AbstractEventLoop] = {}

    def run_main_loop() -> None:
        asyncio.set_event_loop(main_loop)
        ready.set()
        main_loop.run_forever()

    thread = threading.Thread(target=run_main_loop, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)

    try:
        runtime_loop.set_main_loop(main_loop)
        caller_loop = asyncio.get_running_loop()
        assert caller_loop is not main_loop

        async def fake_invoke_api(**_kwargs: Any) -> SimpleNamespace:
            observed_loops["resolve_url"] = asyncio.get_running_loop()
            return SimpleNamespace(error="", payload={"success": True, "result": {"url": "https://example.com/note.txt"}})

        async def fake_download_chunks(*_args: Any, **_kwargs: Any):
            yield b"abc"

        fake_driver = SimpleNamespace(
            descriptor=SimpleNamespace(plugin_id="p1", account_id="acc", scope="sc", platform="qq")
        )
        fake_supervisor = SimpleNamespace(
            api_registry=SimpleNamespace(get_api=lambda *_args, **_kwargs: SimpleNamespace(handler_name="resolve")),
            invoke_api=fake_invoke_api,
        )
        monkeypatch.setattr(files_router, "get_file_service", lambda: service)
        monkeypatch.setattr("src.files.service.runtime_context", lambda: SimpleNamespace(bot_id="bot-1"))
        monkeypatch.setattr(
            "src.platform_io.get_platform_io_manager",
            lambda: SimpleNamespace(driver_registry={"drv": fake_driver}),
        )
        monkeypatch.setattr(
            "src.plugin_runtime.integration.get_plugin_runtime_manager",
            lambda: SimpleNamespace(supervisors=[fake_supervisor]),
        )
        monkeypatch.setattr("src.files.service.download_chunks", fake_download_chunks)
        monkeypatch.setattr(FileService, "require_session", staticmethod(lambda sid: SimpleNamespace(session_id=sid)))

        async def fake_custom_to_stream(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
            observed_loops["send"] = asyncio.get_running_loop()
            return SimpleNamespace(message_id="msg-router")

        monkeypatch.setattr("src.services.send_service.custom_to_stream_with_message", fake_custom_to_stream)

        download_res = await files_router.prepare_download(asset.file_ref)
        assert download_res["url"].startswith("/api/files/transfers/")
        assert observed_loops["resolve_url"] is main_loop

        text_res = await files_router.read_text(asset.file_ref)
        assert text_res["text"] == "abc"

        send_res = await files_router.send_file(asset.file_ref, files_router.SendFileRequest(session_id="chat"))
        assert send_res["status"] == "sent"
        assert send_res["message_id"] == "msg-router"
        assert observed_loops["send"] is main_loop
    finally:
        runtime_loop.set_main_loop(None)
        main_loop.call_soon_threadsafe(main_loop.stop)
        thread.join(timeout=5)
        main_loop.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_file_store_list_skips_bindings_for_non_admin_and_read_text_throttles_writes(
    download: Download,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _app, service, ref, _scope = download
    store = service.store
    executed_sql: List[str] = []

    def capture_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        executed_sql.append(statement)

    event.listen(store.engine, "before_cursor_execute", capture_sql)
    try:
        user_items = store.list("chat", admin=False)
        assert len(user_items) == 1
        assert "session_ids" not in user_items[0]
        assert sum("file_bindings" in sql for sql in executed_sql) == 1

        executed_sql.clear()
        admin_items = store.list("chat", admin=True)
        assert admin_items[0]["session_ids"] == ["chat"]
        assert sum("file_bindings" in sql for sql in executed_sql) == 2

        executed_sql.clear()
        await service.ensure(ref, "chat")
        assert not any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "BEGIN IMMEDIATE")) for sql in executed_sql)

        original_read_bytes = store.read_bytes
        read_calls = 0

        def counting_read_bytes(*args: Any, **kwargs: Any) -> bytes:
            nonlocal read_calls
            read_calls += 1
            return original_read_bytes(*args, **kwargs)

        monkeypatch.setattr(store, "read_bytes", counting_read_bytes)

        first = service.read_text(ref, "chat", offset=0, limit=3)
        assert first["text"] == "abc"
        assert first["next_offset"] == 3
        assert read_calls == 1

        executed_sql.clear()
        second = service.read_text(ref, "chat", offset=3, limit=3)
        assert second["text"] == "def"
        assert second["total_characters"] == 6
        assert read_calls == 1
        assert not any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "BEGIN IMMEDIATE")) for sql in executed_sql)

        # 原文件被覆盖后缓存自动失效并重新校验。
        store.path(ref).write_bytes(b"corrupted")
        with pytest.raises(RuntimeError, match="校验失败"):
            service.read_text(ref, "chat", offset=0, limit=3)
        assert read_calls == 2

        # 超过节流窗口后允许刷新 accessed_at。
        with store.transaction() as session:
            asset = store._get(session, ref, "chat", False)
            stale_at = time.time() - 600
            asset.accessed_at = stale_at
            session.add(asset)
        await service.ensure(ref, "chat")
        assert store.get(ref, "chat").accessed_at > stale_at
        assert json.loads(json.dumps(user_items))[0]["file_ref"] == ref
    finally:
        event.remove(store.engine, "before_cursor_execute", capture_sql)
