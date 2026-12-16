"""FileStore 流式句柄、MCP 取消清理、Agent 流式落盘与 Focus 轻引用存档。"""

from contextlib import contextmanager
from datetime import datetime
from typing import Dict, Iterator, List

from sqlalchemy import Table, create_engine, inspect as sa_inspect
from sqlmodel import SQLModel
from starlette.requests import Request
from starlette.responses import StreamingResponse

import base64
import hashlib
import json
import os
import signal
import sys
import types

import anyio
import pytest

from src.agent.history import AgentHistory
from src.common.data_models.message_component_data_model import EmojiComponent, ImageComponent, MessageSequence
from src.files.config import FilesConfig
from src.files.http import download_transfer
from src.files.models import FileAsset, FileBinding, FileParse
from src.files.service import FileService
from src.files.store import FileStore
from src.llm_models.payload_content.context_item import ContextImagePart
from src.maisaka.context.messages import ContentContextMessage
from src.maisaka.focus.context import FocusCheckpointStore, FocusContextEntry
from src.mcp_module import stdio_filter


def _model_table(model: type) -> Table:
    table = sa_inspect(model).local_table
    assert isinstance(table, Table)
    return table


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'files.sqlite'}")
    SQLModel.metadata.create_all(
        engine,
        tables=[_model_table(FileAsset), _model_table(FileBinding), _model_table(FileParse)],
    )
    return engine


def _store(tmp_path) -> FileStore:
    return FileStore(tmp_path / "blobs", _engine(tmp_path), FilesConfig())


def _checkpoint_state() -> Dict[str, object]:
    return {
        "sequence": 1,
        "considered": {},
        "seen": [],
        "wait_until": None,
        "wait_session_id": None,
        "consecutive_waits": 0,
    }


def _png(width: int, height: int) -> bytes:
    from PIL import Image
    from io import BytesIO

    image = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_filestore_streams_without_per_chunk_commit_and_download_slot_stays_free(tmp_path, monkeypatch):
    store = _store(tmp_path)
    asset = store.begin_upload("session-1", "payload.bin")
    commits: List[str] = []
    original = store.transaction

    @contextmanager
    def counting() -> Iterator[object]:
        commits.append("begin")
        with original() as session:
            yield session

    monkeypatch.setattr(store, "transaction", counting)
    payload = b"abcdefghij" * 20
    chunks = [payload[index:index + 10] for index in range(0, len(payload), 10)]
    assert len(chunks) == 20
    for chunk in chunks:
        store.append(asset.file_ref, asset.transfer_id, chunk)
    assert commits == []
    finished = store.finish(asset.file_ref, asset.transfer_id)
    assert commits == ["begin"]
    assert finished.size == len(payload)
    assert finished.sha256 == hashlib.sha256(payload).hexdigest()
    assert asset.transfer_id not in store._transfers

    aborted = store.begin_upload("session-1", "partial.bin")
    store.append(aborted.file_ref, aborted.transfer_id, b"partial")
    handle = store._transfers[aborted.transfer_id].handle
    store.fail(aborted.file_ref, aborted.transfer_id, "文件传输已取消")
    assert handle.closed
    assert aborted.transfer_id not in store._transfers

    ready = store.begin_upload("session-1", "download.bin")
    store.append(ready.file_ref, ready.transfer_id, b"download-body")
    store.finish(ready.file_ref, ready.transfer_id)
    service = FileService(store, enabled_provider=lambda: True)
    monkeypatch.setattr("src.files.http.get_file_service", lambda: service)
    token = service.ticket("download", file_ref=ready.file_ref)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/files/transfers/token",
        "raw_path": b"/api/files/transfers/token",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 80),
    }
    response = download_transfer(token, Request(scope))
    assert response.status_code == 200
    assert service._active_readers == 0
    assert isinstance(response, StreamingResponse)
    body = response.body_iterator
    assert isinstance(body, types.AsyncGeneratorType)
    assert not body.ag_running


@pytest.mark.asyncio
async def test_tolerant_stdio_client_cancel_still_terminates_child(monkeypatch):
    from mcp.client.stdio import StdioServerParameters

    monkeypatch.setattr(stdio_filter, "PROCESS_TERMINATION_TIMEOUT", 0.2)
    terminated: List[int] = []
    pids: List[int] = []
    create_process = stdio_filter._create_platform_compatible_process
    terminate_tree = stdio_filter._terminate_process_tree

    async def capture_process(*args, **kwargs):
        process = await create_process(*args, **kwargs)
        pids.append(process.pid)
        return process

    async def capture_terminate(process):
        terminated.append(process.pid)
        await terminate_tree(process)

    monkeypatch.setattr(stdio_filter, "_create_platform_compatible_process", capture_process)
    monkeypatch.setattr(stdio_filter, "_terminate_process_tree", capture_terminate)
    entered = anyio.Event()

    async def session() -> None:
        params = StdioServerParameters(command=sys.executable, args=["-c", "import time; time.sleep(30)"])
        async with stdio_filter.tolerant_stdio_client(params):
            entered.set()
            await anyio.sleep(30)

    try:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(session)
            with anyio.fail_after(10):
                await entered.wait()
            task_group.cancel_scope.cancel()
        assert pids
        assert terminated == pids
        with pytest.raises(ProcessLookupError):
            os.kill(pids[0], 0)
    finally:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.asyncio
async def test_agent_history_merges_stream_chunks_and_bounds_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(AgentHistory, "STREAM_FLUSH_DELAY", 60.0)
    history = AgentHistory(tmp_path)
    history.load()
    for index in range(500):
        await history.append(
            {
                "id": f"chunk-{index}",
                "time": "2026-12-06T00:00:00+00:00",
                "kind": "step",
                "items": [{"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": "a"}]}],
            },
            stream_key="turn-1",
        )
    rollout = tmp_path / "rollout.jsonl"
    assert not rollout.exists()
    await history.flush()
    lines = rollout.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    stored = json.loads(lines[0])
    assert stored["items"][0]["parts"][0]["text"] == "a" * 500
    assert len(history.records) == 1

    for index in range(1200):
        await history.append(
            {
                "id": f"record-{index}",
                "time": "2026-12-06T00:00:01+00:00",
                "kind": "step",
                "items": [],
            }
        )
    assert len(history.records) <= AgentHistory.MAX_IN_MEMORY_RECORDS
    assert history.records[-1]["id"] == "record-1199"
    assert all(record["id"] != "record-0" for record in history.records)


def test_focus_checkpoint_writes_image_refs_and_reads_legacy_base64(tmp_path):
    image = _png(720, 720)
    encoded = base64.b64encode(image).decode("ascii")
    assert len(encoded) > 1_000_000
    component = ImageComponent(binary_hash="", content="diagram", binary_data=image)
    message = ContentContextMessage(
        raw_message=MessageSequence([component]),
        visible_text="diagram",
        timestamp=datetime(2026, 12, 6, 0, 0, 0),
        source_kind="user",
    )
    store = FocusCheckpointStore("scope-new", tmp_path)
    store.save([FocusContextEntry([message], {"session-1"}, 1)], _checkpoint_state())
    archived = store.path.read_text(encoding="utf-8")
    assert encoded not in archived
    assert '"kind": "image_ref"' in archived
    assert hashlib.sha256(image).hexdigest() in archived
    assert store.load()["entries"]

    tiny = _png(1, 1)
    tiny_encoded = base64.b64encode(tiny).decode("ascii")
    legacy = {
        "version": 1,
        "scope_id": "scope-old",
        "sequence": 1,
        "considered": {},
        "seen": [],
        "wait_until": None,
        "wait_session_id": None,
        "consecutive_waits": 0,
        "entries": [
            {
                "messages": [
                    {
                        "item": {
                            "$type": "UserMessageItem",
                            "fields": {
                                "meta": {
                                    "$type": "ContextItemMeta",
                                    "fields": {
                                        "item_id": "item-1",
                                        "logical_turn_id": None,
                                        "timestamp": {"$datetime": "2026-12-06T00:00:00"},
                                    },
                                },
                                "parts": {
                                    "$tuple": [
                                        {
                                            "$type": "ContextImagePart",
                                            "fields": {"image_format": "png", "image_base64": tiny_encoded},
                                        }
                                    ]
                                },
                            },
                        },
                        "text": "legacy",
                        "source": "user",
                        "counted": False,
                        "role": "user",
                        "kind": "internal",
                    }
                ],
                "session_ids": ["session-1"],
                "sequence": 1,
                "watermarks": {},
                "inputs": {},
            }
        ],
    }
    legacy_path = tmp_path / (hashlib.sha256(b"scope-old").hexdigest() + ".json")
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    restored = FocusCheckpointStore("scope-old", tmp_path).load()
    part = restored["entries"][0].messages[0].item.parts[0]
    assert isinstance(part, ContextImagePart)
    assert part.image_base64 == tiny_encoded


def test_focus_checkpoint_skips_pil_transcode_and_skips_noop_purge(tmp_path, monkeypatch):
    from src.maisaka.context import messages as context_messages

    image = _png(64, 64)
    emoji = _png(32, 32)
    monkeypatch.setattr(
        context_messages,
        "_guess_image_format",
        lambda *_args, **_kwargs: pytest.fail("checkpoint save must not decode image bytes"),
    )
    monkeypatch.setattr(
        context_messages,
        "_encode_image_for_context",
        lambda *_args, **_kwargs: pytest.fail("checkpoint save must not transcode image bytes"),
    )
    comp_img = ImageComponent(binary_hash="", content="diagram", binary_data=image)
    comp_emoji = EmojiComponent(binary_hash="", content="[笑]", binary_data=emoji)
    message = ContentContextMessage(
        raw_message=MessageSequence([comp_img, comp_emoji]),
        visible_text="diagram [笑]",
        timestamp=datetime(2026, 12, 6, 0, 0, 0),
        source_kind="user",
    )
    store = FocusCheckpointStore("scope-fast", tmp_path)
    store.save([FocusContextEntry([message], {"session-keep"}, 1)], _checkpoint_state())
    archived = store.path.read_text(encoding="utf-8")
    assert hashlib.sha256(image).hexdigest() in archived
    assert hashlib.sha256(emoji).hexdigest() in archived

    write_calls = 0
    original_write = FocusCheckpointStore._write

    def counted_write(self, payload):
        nonlocal write_calls
        write_calls += 1
        original_write(self, payload)

    monkeypatch.setattr(FocusCheckpointStore, "_write", counted_write)
    FocusCheckpointStore.purge_session("unrelated-session", set(), root=tmp_path)
    assert write_calls == 0

    FocusCheckpointStore.purge_session("session-keep", set(), root=tmp_path)
    assert write_calls == 1
