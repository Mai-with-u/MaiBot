"""WebUI 背压、日志尾读、批量删图与插件市场解析缓存。"""

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine
from starlette.websockets import WebSocketState

import asyncio
import io
import json
import os
import pytest
import sqlite3
import threading

from src.common.database.database_model import Images, ImageType
from src.common.git_source import GitSource
from src.plugin_market import service
from src.plugin_runtime.runner.manifest_validator import ManifestValidator
from src.webui.logs_ws import load_recent_logs
from src.webui.routers import system as system_routes
from src.webui.routers.websocket.manager import UnifiedWebSocketManager


class _BlockingWebSocket:
    """发送第一帧后停住，用来把出站队列灌满。"""

    def __init__(self) -> None:
        self.sent: List[str] = []
        self.closed = False
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def accept(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        self.started.set()
        await self.release.wait()
        self.sent.append(text)

    async def close(self) -> None:
        self.closed = True
        self.application_state = WebSocketState.DISCONNECTED


@pytest.mark.asyncio
async def test_send_queue_is_bounded_and_stops_after_sender_task() -> None:
    """满 1024 帧后队列不再增长，发送任务结束后不再堆积消息。"""

    manager = UnifiedWebSocketManager()
    websocket = _BlockingWebSocket()
    connection = await manager.connect("conn", websocket)  # type: ignore[arg-type]
    assert connection.send_queue.maxsize == 1024

    await manager.enqueue("conn", {"op": "event", "domain": "logs", "event": "entry", "data": {"i": 0}})
    await asyncio.wait_for(websocket.started.wait(), timeout=1)
    for index in range(1, 2000):
        await manager.enqueue(
            "conn",
            {"op": "event", "domain": "logs", "event": "entry", "data": {"i": index}},
        )

    assert connection.send_queue.qsize() <= 1024
    assert connection.sender_task is not None
    connection.sender_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connection.sender_task

    queued_before = connection.send_queue.qsize()
    await manager.enqueue("conn", {"op": "event", "domain": "logs", "event": "entry", "data": {"i": -1}})
    assert "conn" not in manager.connections
    assert connection.send_queue.qsize() <= queued_before
    websocket.release.set()


def test_logs_ws_tail_read_returns_last_lines_without_reading_whole_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """尾部读取只从文件末尾分块取出最后 N 行，不把整份日志读进内存。"""

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    lines = [
        json.dumps(
            {
                "timestamp": f"2026-01-01 00:00:{index:05d}",
                "level": "INFO",
                "logger_name": "webui.logs",
                "event": f"message-{index}-" + ("x" * 180),
            },
            ensure_ascii=False,
        )
        for index in range(4000)
    ]
    log_path = log_dir / "app_test.log.jsonl"
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    file_size = log_path.stat().st_size
    assert file_size > 256 * 1024

    bytes_read = 0
    real_open = io.open

    def tracking_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(file, mode, *args, **kwargs)
        if not str(file).endswith(".log.jsonl"):
            return handle
        original_read = handle.read
        original_readlines = handle.readlines

        def read(size: int = -1) -> Any:
            nonlocal bytes_read
            data = original_read(size)
            bytes_read += len(data) if isinstance(data, (bytes, bytearray)) else len(str(data).encode())
            return data

        def readlines(*readline_args: Any) -> Any:
            nonlocal bytes_read
            data = original_readlines(*readline_args)
            for item in data:
                bytes_read += len(item) if isinstance(item, (bytes, bytearray)) else len(str(item).encode())
            return data

        handle.read = read
        handle.readlines = readlines
        return handle

    monkeypatch.setattr(io, "open", tracking_open)
    monkeypatch.setattr("builtins.open", tracking_open)
    monkeypatch.chdir(tmp_path)

    logs = load_recent_logs(limit=5)

    assert [item["message"].split("-")[1] for item in logs] == ["3995", "3996", "3997", "3998", "3999"]
    assert bytes_read < file_size / 2
    assert bytes_read <= 256 * 1024


def test_delete_cache_image_items_uses_single_query_and_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """多张图片删除只打开一次数据库会话并只查询一次。"""

    from src.webui.routers import system as system_module

    image_dir = tmp_path / "images"
    image_dir.mkdir()
    names = ["a.png", "b.png", "c.png"]
    for name in names:
        (image_dir / name).write_bytes(b"png")
    monkeypatch.setattr(system_module, "_IMAGE_DIR", image_dir)

    stats = {"sessions": 0, "queries": 0}

    class _Result:
        def all(self) -> list[Any]:
            return []

    class _Session:
        def exec(self, statement: Any) -> _Result:
            del statement
            stats["queries"] += 1
            return _Result()

        def delete(self, record: Any) -> None:
            del record

    @contextmanager
    def fake_session(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        stats["sessions"] += 1
        yield _Session()

    monkeypatch.setattr(system_module, "get_db_session", fake_session)
    items = [
        system_module.LocalCacheImageItem(
            relative_path=name,
            file_name=name,
            full_path=str(image_dir / name),
            size=3,
            modified_time=0,
            format="png",
        )
        for name in names
    ]

    removed_files, removed_bytes, removed_records = system_module._delete_cache_image_items("images", items)

    assert removed_files == 3
    assert removed_bytes == 9
    assert removed_records == 0
    assert stats["sessions"] == 1
    assert stats["queries"] == 1
    assert not any((image_dir / name).exists() for name in names)


def _market_manifest(plugin_id: str) -> Dict[str, Any]:
    return {
        "manifest_version": 2,
        "id": plugin_id,
        "name": "Demo",
        "version": "1.0.0",
        "repository_url": "https://github.com/example/plugin",
    }


def _market_index() -> str:
    commit = "a" * 40
    return json.dumps(
        {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "example.plugin",
                    "manifest_id": "example.plugin",
                    "repositoryUrl": "https://github.com/example/plugin",
                    "mode": "releases",
                    "versions": [
                        {
                            "version": "1.0.0",
                            "tag": "v1.0.0",
                            "commit": commit,
                            "prerelease": False,
                            "manifest": _market_manifest("example.plugin"),
                        }
                    ],
                }
            ],
        }
    )


@pytest.mark.asyncio
async def test_plugin_market_list_reuses_parsed_manifest_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """连续查询列表命中解析缓存，不重复校验 Manifest。"""

    calls = {"count": 0}
    original = ManifestValidator.parse_manifest

    def counting_parse(self: ManifestValidator, manifest: Dict[str, Any]) -> Any:
        calls["count"] += 1
        return original(self, manifest)

    async def fake_fetch(file_path: str, source: Any = None, force_refresh: bool = False) -> Dict[str, Any]:
        del source, force_refresh
        if file_path == "plugin_details.json":
            payload = json.dumps([{"id": "example.plugin", "manifest": _market_manifest("example.plugin")}])
            etag = "details-etag"
            url = "https://example.test/plugin_details.json"
        else:
            payload = _market_index()
            etag = "versions-etag"
            url = "https://example.test/plugin_versions.json"
        return {"success": True, "data": payload, "url": url, "cache": {"etag": etag, "hit": True}}

    monkeypatch.setattr(ManifestValidator, "parse_manifest", counting_parse)
    monkeypatch.setattr(service, "fetch_information_file", fake_fetch)
    monkeypatch.setattr(service, "load_source_settings", lambda: SimpleNamespace(information_source="cnb"))
    monkeypatch.setattr(service, "download_source", lambda: GitSource.select("github"))

    first = await service.search(service.MarketSearch())
    parsed_once = calls["count"]
    second = await service.search(service.MarketSearch())

    assert first["success"] is True
    assert second["plugins"][0]["id"] == "example.plugin"
    assert parsed_once > 0
    assert calls["count"] == parsed_once


def test_global_exception_handler_formats_500_and_preserves_http_exception() -> None:
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    from src.webui.app import create_app

    app = create_app()

    @app.get("/_test/boom")
    def boom() -> None:
        raise RuntimeError("boom detail")

    @app.get("/_test/http-404")
    def missing() -> None:
        raise HTTPException(status_code=404, detail="resource missing")

    client = TestClient(app, raise_server_exceptions=False)
    boom_resp = client.get("/_test/boom")
    assert boom_resp.status_code == 500
    assert boom_resp.json() == {"detail": "boom detail"}

    missing_resp = client.get("/_test/http-404")
    assert missing_resp.status_code == 404
    assert missing_resp.json() == {"detail": "resource missing"}


def test_format_log_entry_populates_module_display_name() -> None:
    from src.common.logger import MODULE_ALIASES
    from src.webui.logs_ws import _format_log_entry

    sample_module, sample_display = next(iter(MODULE_ALIASES.items()))
    entry = _format_log_entry(
        {
            "timestamp": "2026-01-01 00:00:00",
            "level": "INFO",
            "module": sample_module,
            "message": "hello",
        },
        "log-1",
    )
    assert entry["moduleDisplayName"] == sample_display

    unknown_entry = _format_log_entry({"module": "custom_mod", "message": "hi"}, "log-2")
    assert unknown_entry["moduleDisplayName"] == "custom_mod"


def test_system_image_list_scans_paginates_before_page_db_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_dir = tmp_path / "images"
    image_dir.mkdir(parents=True)
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)

    executed_in_counts: List[int] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _track_select(
        _conn: Any,
        _cursor: Any,
        statement: str,
        params: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        if "FROM images" in statement:
            if isinstance(params, tuple):
                executed_in_counts.append(len(params) - 1)
            elif isinstance(params, dict):
                executed_in_counts.append(max(len(params) - 1, 0))

    @contextmanager
    def fake_db_session(*_args: Any, **_kwargs: Any) -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(system_routes, "get_db_session", fake_db_session)
    monkeypatch.setattr(system_routes, "_IMAGE_DIR", image_dir)
    monkeypatch.setattr(system_routes, "resolve_stored_image_path", lambda p: Path(p).resolve())

    base_ts = datetime(2026, 6, 10, 12, 0, 0)
    with Session(engine) as session:
        for idx in range(7):
            fp = image_dir / f"img-{idx}.png"
            fp.write_bytes(b"x" * (10 + idx))
            mtime = (base_ts - timedelta(days=idx)).timestamp()
            os.utime(fp, (mtime, mtime))
            session.add(
                Images(
                    image_hash=f"h-{idx}",
                    description=f"desc-{idx}",
                    full_path=str(fp.resolve()),
                    image_type=ImageType.IMAGE,
                    is_registered=(idx % 2 == 0),
                    is_banned=False,
                )
            )
        session.commit()

    resp = system_routes._build_local_cache_image_list_response(
        target="images",
        page=2,
        page_size=2,
        start_date=None,
        end_date=None,
    )
    assert resp.total == 7
    assert resp.total_size == sum(10 + idx for idx in range(7))
    assert len(resp.date_groups) == 7
    assert [item.file_name for item in resp.data] == ["img-2.png", "img-3.png"]
    assert [item.description for item in resp.data] == ["desc-2", "desc-3"]
    # 仅查询第 2 页的 2 张图片路径（2 个 candidate 路径，而非全表 7 条记录）
    assert executed_in_counts == [2]
    engine.dispose()


def test_system_stats_cache_single_flight_and_generation_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_routes._invalidate_local_cache_stats_cache()

    started = threading.Event()
    proceed = threading.Event()
    build_calls = {"count": 0}

    def fake_build_database_stats(_include_tables: bool) -> Any:
        build_calls["count"] += 1
        started.set()
        if not proceed.wait(timeout=2):
            raise TimeoutError("waiting for test signal")
        return SimpleNamespace(tag=f"gen-{build_calls['count']}")

    monkeypatch.setattr(system_routes, "_build_database_stats", fake_build_database_stats)

    results: List[Any] = []
    errors: List[BaseException] = []

    def _worker() -> None:
        try:
            results.append(system_routes.get_local_cache_database_stats())
        except BaseException as exc:  # pragma: no cover - 仅失败诊断用
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    assert started.wait(timeout=2)
    t2.start()
    # 构建进行中触发失效：允许当前响应返回，但禁止将过期结果写入缓存
    system_routes._invalidate_local_cache_stats_cache()
    proceed.set()
    t1.join(timeout=2)
    t2.join(timeout=2)

    assert not errors
    assert len(results) == 2
    assert build_calls["count"] == 2
    # 再次读取：由于第二个等待者拿到的是被标记过期或重建的结果，此时若 generation 未再变更仅命中最新缓存
    cached: Any = system_routes.get_local_cache_database_stats()
    assert cached.tag == results[1].tag
    assert build_calls["count"] == 2


def test_system_sqlite_helpers_close_connections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "test.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(system_routes, "_DATABASE_FILE", db_file)

    tracked_conns: List[Any] = []
    real_connect = sqlite3.connect

    class _TrackingConnection:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self.closed = False

        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            return self._inner.execute(sql, *args, **kwargs)

        @property
        def isolation_level(self) -> Any:
            return self._inner.isolation_level

        @isolation_level.setter
        def isolation_level(self, value: Any) -> None:
            self._inner.isolation_level = value

        def close(self) -> None:
            self.closed = True
            self._inner.close()

    def tracking_connect(*args: Any, **kwargs: Any) -> Any:
        wrapper = _TrackingConnection(real_connect(*args, **kwargs))
        tracked_conns.append(wrapper)
        return wrapper

    monkeypatch.setattr(system_routes.sqlite3, "connect", tracking_connect)

    page_size, page_count, _freelist = system_routes._get_database_page_stats()
    assert page_size > 0 and page_count > 0
    assert len(tracked_conns) == 1
    assert tracked_conns[-1].closed is True

    system_routes._checkpoint_database()
    assert len(tracked_conns) == 2
    assert tracked_conns[-1].closed is True

    vacuum_resp = system_routes._vacuum_database_response()
    assert vacuum_resp.success is True
    # _vacuum_database_response 会打开 1 次 VACUUM 连接 + 2 次 _checkpoint_database 连接
    assert len(tracked_conns) == 5
    assert all(conn.closed is True for conn in tracked_conns)
