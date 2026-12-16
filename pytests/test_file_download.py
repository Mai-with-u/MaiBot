"""在 ASGI 发送边界检查附件下载状态码与读租约。"""

from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator, List, Tuple

from fastapi import FastAPI
from sqlmodel import SQLModel, create_engine
from starlette.types import Message, Scope

import asyncio
import pytest
import threading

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
