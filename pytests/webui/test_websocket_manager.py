from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import asyncio
import json
import logging
import threading
import time

import pytest
from starlette.websockets import WebSocketState

from src.common import logger as logger_module
from src.common import remote as remote_module
from src.common.http_service import server as http_server_module
from src.common.logger import TimestampedFileHandler, WebSocketLogHandler
from src.maisaka.monitor import events as monitor_events
from src.manager.local_store_manager import LocalStoreManager
from src.webui.routers.websocket import manager as ws_manager_module
from src.webui.routers.websocket.manager import UnifiedWebSocketManager


class FakeWebSocket:
    """只实现管理器用到的接口：accept / send_text / close 与两个状态字段。"""

    def __init__(self, fail_on_send: bool = False) -> None:
        self.fail_on_send = fail_on_send
        self.sent: List[Dict[str, Any]] = []
        self.closed = False
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED

    async def accept(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        if self.fail_on_send:
            raise RuntimeError("transport broken")
        self.sent.append(json.loads(text))

    async def close(self) -> None:
        self.closed = True
        self.application_state = WebSocketState.DISCONNECTED


async def _drain(manager: UnifiedWebSocketManager, connection_id: str) -> None:
    connection = manager.connections[connection_id]
    for _ in range(20):
        if connection.send_queue.empty():
            break
        await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_unserializable_message_is_dropped_without_killing_connection() -> None:
    manager = UnifiedWebSocketManager()
    websocket = FakeWebSocket()
    connection = await manager.connect("conn", websocket)  # type: ignore[arg-type]

    await manager.enqueue("conn", {"op": "event", "data": {"bad": object()}})
    await manager.enqueue("conn", {"op": "pong", "ts": 1})
    await _drain(manager, "conn")

    assert websocket.sent == [{"op": "pong", "ts": 1}]
    assert connection.sender_task is not None and not connection.sender_task.done()
    assert websocket.closed is False

    await manager.disconnect("conn")


@pytest.mark.asyncio
async def test_send_failure_closes_websocket_so_client_reconnects() -> None:
    manager = UnifiedWebSocketManager()
    websocket = FakeWebSocket(fail_on_send=True)
    connection = await manager.connect("conn", websocket)  # type: ignore[arg-type]

    await manager.enqueue("conn", {"op": "pong", "ts": 1})
    assert connection.sender_task is not None
    await asyncio.wait_for(connection.sender_task, timeout=1)

    assert websocket.closed is True

    await manager.disconnect("conn")


@pytest.mark.asyncio
async def test_monitor_history_marks_model_errors_as_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.maisaka.monitor import event_store
    from src.webui.routers.websocket import unified

    manager = UnifiedWebSocketManager()
    websocket = FakeWebSocket()
    await manager.connect("conn", websocket)  # type: ignore[arg-type]
    payload = {"session_id": "s", "event_id": 1, "message": "参数不正确"}
    page = event_store.MonitorEventPage(
        events=[{"event": "llm.error", "data": payload}],
        oldest_event_id=1,
        has_more=False,
    )
    monkeypatch.setattr(unified, "websocket_manager", manager)
    monkeypatch.setattr(event_store, "load_session_event_page", lambda **kwargs: page)

    try:
        await unified._handle_maisaka_monitor_call(
            "conn", {"id": "history", "method": "history.load", "data": {"session_id": "s"}}
        )
        await _drain(manager, "conn")
        event, response = websocket.sent
        assert event["event"] == "llm.error"
        assert event["data"] == {**payload, "replayed": True}
        assert "replayed" not in payload
        assert response["ok"] is True
    finally:
        await manager.disconnect("conn")


@pytest.mark.asyncio
async def test_monitor_broadcast_order_follows_event_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.maisaka.monitor import event_store
    from src.webui.routers.websocket import manager as manager_module

    next_event_id = 0
    id_lock = threading.Lock()
    first_recorded = threading.Event()

    def fake_record(event_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal next_event_id
        with id_lock:
            next_event_id += 1
            event_id = next_event_id
        if event_id == 1:
            # 第一条事件拿到 event_id 后写库较慢，并发的第二条若不加锁会先广播出去
            first_recorded.set()
            threading.Event().wait(0.05)
        return {**payload, "event_id": event_id}

    broadcast_ids: List[int] = []

    async def fake_broadcast_to_topic(domain: str, topic: str, event: str, data: Dict[str, Any]) -> None:
        broadcast_ids.append(int(data["event_id"]))

    monkeypatch.setattr(event_store, "record_monitor_event", fake_record)
    monkeypatch.setattr(manager_module.websocket_manager, "broadcast_to_topic", fake_broadcast_to_topic)
    monkeypatch.setattr(monitor_events, "_enrich_session_identity", lambda data: data)

    first = asyncio.create_task(monitor_events._broadcast("message.ingested", {"session_id": "s", "timestamp": 1}))
    await asyncio.to_thread(first_recorded.wait, 1)
    second = asyncio.create_task(monitor_events._broadcast("message.sent", {"session_id": "s", "timestamp": 2}))
    await asyncio.gather(first, second)

    assert broadcast_ids == [1, 2]


@pytest.mark.asyncio
async def test_unified_ws_manager_atomic_topic_subscribers_and_chat_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = UnifiedWebSocketManager()
    ws1 = FakeWebSocket()
    ws2 = FakeWebSocket()
    conn1 = await manager.connect("c1", ws1)  # type: ignore[arg-type]
    await manager.connect("c2", ws2)  # type: ignore[arg-type]

    assert not hasattr(conn1, "chat_sessions")
    assert not manager.has_log_subscribers()

    manager.subscribe("c1", "logs", "main")
    manager.subscribe("c1", "logs", "main")
    manager.subscribe("c2", "logs", "main")
    assert manager.has_log_subscribers()
    assert manager.topic_subscribers["logs:main"] == {"c1", "c2"}

    manager.unsubscribe("c1", "logs", "main")
    assert manager.has_log_subscribers()
    await manager.disconnect("c2")
    assert not manager.has_log_subscribers()
    assert "logs:main" not in manager.topic_subscribers

    assert manager.get_chat_session_id("c1", "tab") is None
    manager.subscribe("c1", "chat", "tab")
    assert manager.get_chat_session_id("c1", "tab") == "c1:tab"
    manager.unsubscribe("c1", "chat", "tab")
    assert manager.get_chat_session_id("c1", "tab") is None

    # _has_log_subscribers() 异常必须在 WebSocketLogHandler.emit 的 try 块内被捕获
    monkeypatch.setattr(logger_module, "_has_log_subscribers", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    handler = WebSocketLogHandler()
    errors: List[logging.LogRecord] = []
    handler.handleError = lambda record: errors.append(record)  # type: ignore[method-assign]
    handler.emit(logging.LogRecord("t", logging.INFO, __file__, 1, "msg", (), None))
    assert len(errors) == 1

    await manager.disconnect("c1")


@pytest.mark.asyncio
async def test_ws_log_handler_binds_http_loop_and_batches_bounded_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.webui import logs_ws

    http_loop = asyncio.new_event_loop()
    http_ready = threading.Event()

    def run_http_loop() -> None:
        asyncio.set_event_loop(http_loop)
        http_loop.call_soon(http_ready.set)
        http_loop.run_forever()

    http_thread = threading.Thread(target=run_http_loop, daemon=True)
    http_thread.start()
    assert http_ready.wait(timeout=2.0)

    sent_threads: List[int] = []
    sent_messages: List[str] = []
    flushed = threading.Event()
    expected_count = 300

    async def fake_broadcast_log(log_data: Dict[str, Any]) -> None:
        sent_threads.append(threading.get_ident())
        message = str(log_data["message"])
        if message.startswith("log-"):
            sent_messages.append(message)
            if len(sent_messages) >= expected_count:
                flushed.set()

    manager = UnifiedWebSocketManager()

    async def setup_conn() -> None:
        await manager.connect("c1", FakeWebSocket())  # type: ignore[arg-type]
        manager.subscribe("c1", "logs", "main")

    asyncio.run_coroutine_threadsafe(setup_conn(), http_loop).result(timeout=2.0)
    monkeypatch.setattr(ws_manager_module, "websocket_manager", manager)
    monkeypatch.setattr(logs_ws, "broadcast_log", fake_broadcast_log)

    original_ws_handler = logger_module._ws_handler
    original_http_loop = logger_module._ws_http_loop
    test_handler = WebSocketLogHandler()
    test_handler.setLevel(logging.DEBUG)
    monkeypatch.setattr(logger_module, "_ws_handler", test_handler)
    monkeypatch.setattr(logger_module, "_ws_http_loop", None)

    main_loop = asyncio.get_running_loop()
    try:
        logger_module.bind_ws_http_loop(http_loop)
        logger_module.initialize_ws_handler(main_loop)
        assert test_handler.loop is http_loop
        assert test_handler.formatter is None

        # _apply_logging_config 也不应给 _ws_handler 绑定 formatter
        logger_module._apply_logging_config()
        assert test_handler.formatter is None

        for index in range(expected_count):
            record = logging.LogRecord("perf", logging.DEBUG, __file__, 1, f"log-{index}", (), None)
            test_handler.emit(record)

        assert await asyncio.to_thread(flushed.wait, 5.0)
        assert len(sent_messages) == expected_count
        assert all(tid == http_thread.ident for tid in sent_threads)

        # 验证队列有界：暂停消费后灌入超过 _MAX_QUEUE_SIZE 的日志，队列长度严格受限
        pause_gate = threading.Event()
        first_blocked = threading.Event()
        monkeypatch.setattr(test_handler, "_BATCH_SIZE", 8)

        async def blocked_broadcast_log(log_data: Dict[str, Any]) -> None:
            del log_data
            first_blocked.set()
            if not pause_gate.is_set():
                await asyncio.to_thread(pause_gate.wait, 2.0)

        monkeypatch.setattr(logs_ws, "broadcast_log", blocked_broadcast_log)
        test_handler.emit(logging.LogRecord("perf", logging.DEBUG, __file__, 1, "burst-head", (), None))
        assert await asyncio.to_thread(first_blocked.wait, 2.0)
        for index in range(WebSocketLogHandler._MAX_QUEUE_SIZE + 100):
            test_handler.emit(logging.LogRecord("perf", logging.DEBUG, __file__, 1, f"burst-{index}", (), None))
        with test_handler._queue_lock:
            assert len(test_handler._pending_logs) == WebSocketLogHandler._MAX_QUEUE_SIZE
        pause_gate.set()

        # 跨循环停止日志广播（模拟 main_loop 调用 stop_ws_broadcasts）
        await logger_module.stop_ws_broadcasts()
        assert test_handler.loop is None
        assert not test_handler._initialized
    finally:
        logging.getLogger().removeHandler(test_handler)
        test_handler.close()
        logger_module._ws_handler = original_ws_handler
        logger_module._ws_http_loop = original_http_loop

        async def cleanup_conn() -> None:
            await manager.disconnect("c1")

        if http_loop.is_running():
            asyncio.run_coroutine_threadsafe(cleanup_conn(), http_loop).result(timeout=2.0)
            http_loop.call_soon_threadsafe(http_loop.stop)
        http_thread.join(timeout=2.0)
        http_loop.close()


def test_timestamped_file_handler_same_second_rollover_avoids_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed_now = datetime(2026, 12, 17, 1, 2, 3, 456789)

    class _FrozenDatetime:
        @classmethod
        def now(cls) -> datetime:
            return fixed_now

    monkeypatch.setattr(logger_module, "datetime", _FrozenDatetime)
    handler = TimestampedFileHandler(tmp_path, max_bytes=40, backup_count=5)
    handler.setFormatter(logging.Formatter("%(message)s"))
    try:
        for index in range(4):
            record = logging.LogRecord("file", logging.INFO, __file__, 1, f"payload-{index}-" + ("x" * 45), (), None)
            handler.emit(record)
        files = sorted(path.name for path in tmp_path.glob("app_*.log.jsonl"))
        assert len(files) == 4
        assert files[0] == "app_20261217_010203.log.jsonl"
        assert files[1] == "app_20261217_010203_456789.log.jsonl"
        assert files[2] == "app_20261217_010203_456789_0001.log.jsonl"
        assert files[3] == "app_20261217_010203_456789_0002.log.jsonl"
    finally:
        handler.close()


@pytest.mark.asyncio
async def test_telemetry_single_source_of_truth_and_cas_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = LocalStoreManager(str(tmp_path / "local_store.json"))
    store["deploy_time"] = "2026-12-17T00:00:00+00:00"
    monkeypatch.setattr(remote_module, "local_storage", store)
    monkeypatch.setattr(remote_module.global_config.telemetry, "enable", True)
    monkeypatch.setattr(remote_module, "collect_telemetry_adapters", lambda: [])

    async def fake_connector() -> Any:
        return None

    monkeypatch.setattr(remote_module, "get_tcp_connector", fake_connector)

    reg_calls = 0
    heartbeat_statuses: List[int] = [200]
    seen_heartbeat_uuids: List[str] = []

    class _FakeResponse:
        def __init__(self, status: int, payload: Dict[str, Any] | None = None) -> None:
            self.status = status
            self._payload = payload or {}

        async def __aenter__(self) -> "_FakeResponse":
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def json(self) -> Dict[str, Any]:
            return self._payload

        async def text(self) -> str:
            return json.dumps(self._payload)

    class _FakeClientSession:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        async def __aenter__(self) -> "_FakeClientSession":
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            nonlocal reg_calls
            if url.endswith("/stat/reg_client"):
                reg_calls += 1
                return _FakeResponse(200, {"mmc_uuid": f"uuid-{reg_calls}"})
            if url.endswith("/stat/client_heartbeat"):
                seen_heartbeat_uuids.append(kwargs["headers"]["Client-UUID"])
                status = heartbeat_statuses.pop(0) if heartbeat_statuses else 200
                return _FakeResponse(status)
            return _FakeResponse(200)

    monkeypatch.setattr(remote_module.aiohttp, "ClientSession", _FakeClientSession)

    hb = remote_module.TelemetryHeartBeatTask()
    stats = remote_module.TelemetryStatsUploadTask()
    assert hb.client_uuid is None
    assert stats.client_uuid is None

    # 并发触发注册只发一次请求且双方立即共享 local_storage['mmc_uuid']
    await asyncio.gather(hb.run(), stats._req_uuid())
    assert reg_calls == 1
    assert store["mmc_uuid"] == "uuid-1"
    assert hb.client_uuid == "uuid-1"
    assert stats.client_uuid == "uuid-1"
    assert seen_heartbeat_uuids == ["uuid-1"]

    # 过期请求 uuid-1 返回 403 不得误删已轮换为 uuid-2 的记录
    store["mmc_uuid"] = "uuid-2"
    heartbeat_statuses[:] = [403, 403]
    await hb._send_heartbeat("uuid-1")
    assert store["mmc_uuid"] == "uuid-2"

    # 当前 UUID uuid-2 返回 403 则按 CAS 清理
    await hb._send_heartbeat("uuid-2")
    assert "mmc_uuid" not in store


@pytest.mark.asyncio
async def test_threaded_http_server_early_shutdown_does_not_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SlowAppHTTPServer(http_server_module.HTTPServer):
        def __init__(self, endpoint: str) -> None:
            time.sleep(0.05)
            self.endpoint = endpoint
            self.app = SimpleNamespace()  # type: ignore[assignment]
            self._server = None
            self._watchdog_task = None
            self._serve_task = None
            self._shutdown_requested = False

        async def start(self) -> None:
            if self._shutdown_requested:
                return
            while not self._shutdown_requested:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(http_server_module, "HTTPServer", _SlowAppHTTPServer)
    server = http_server_module.ThreadedHTTPServer("unused-endpoint")
    server.start()
    started_at = time.monotonic()
    await server.shutdown(timeout=2.0)
    elapsed = time.monotonic() - started_at

    assert elapsed < 1.0
    assert not server.is_running


@pytest.mark.asyncio
async def test_enqueue_cross_loop_never_awaits_disconnect_on_foreign_loop() -> None:
    manager = UnifiedWebSocketManager()
    http_loop = asyncio.new_event_loop()
    http_ready = threading.Event()

    def run_http_loop() -> None:
        asyncio.set_event_loop(http_loop)
        http_loop.call_soon(http_ready.set)
        try:
            http_loop.run_forever()
        finally:
            pending = [t for t in asyncio.all_tasks(http_loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                http_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            http_loop.close()

    http_thread = threading.Thread(target=run_http_loop, daemon=True)
    http_thread.start()
    assert http_ready.wait(timeout=2.0)

    ws1 = FakeWebSocket()
    ws2 = FakeWebSocket()
    try:
        async def setup() -> None:
            c1 = await manager.connect("conn1", ws1)  # type: ignore[arg-type]
            await manager.connect("conn2", ws2)  # type: ignore[arg-type]
            manager.subscribe("conn1", "logs", "main")
            manager.subscribe("conn2", "logs", "main")
            assert c1.sender_task is not None
            c1.sender_task.cancel()
            try:
                await c1.sender_task
            except asyncio.CancelledError:
                pass

        asyncio.run_coroutine_threadsafe(setup(), http_loop).result(timeout=2.0)

        # Case 1: sender_task 已退出时跨循环 enqueue 调度到 http_loop 清理，不在主循环 await disconnect
        await manager.enqueue("conn1", {"op": "pong", "ts": 1})

        async def wait_conn1_removed() -> None:
            for _ in range(50):
                if "conn1" not in manager.connections:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("conn1 未在 HTTP 循环被清理")

        asyncio.run_coroutine_threadsafe(wait_conn1_removed(), http_loop).result(timeout=2.0)
        assert ws1.closed is True

        # Case 2: http_loop 关闭后跨循环 enqueue 直接摘除连接与订阅计数，不抛跨循环异常
        http_loop.call_soon_threadsafe(http_loop.stop)
        await asyncio.to_thread(http_thread.join, 2.0)

        assert manager.has_log_subscribers()
        await manager.enqueue("conn2", {"op": "pong", "ts": 2})
        assert "conn2" not in manager.connections
        assert not manager.has_log_subscribers()
    finally:
        if http_thread.is_alive():
            if http_loop.is_running():
                http_loop.call_soon_threadsafe(http_loop.stop)
            http_thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_disconnect_clears_queue_cancels_sender_then_closes_ws_and_cleans_tasks() -> None:
    events: List[str] = []

    class _OrderedWebSocket:
        def __init__(self) -> None:
            self.client_state = WebSocketState.CONNECTED
            self.application_state = WebSocketState.CONNECTED
            self.send_entered = asyncio.Event()

        async def accept(self) -> None:
            return None

        async def send_text(self, text: str) -> None:
            del text
            self.send_entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                events.append("sender_cancelled")
                raise

        async def close(self) -> None:
            events.append("ws_closed")
            self.application_state = WebSocketState.DISCONNECTED

    manager = UnifiedWebSocketManager()
    ws = _OrderedWebSocket()
    conn = await manager.connect("conn", ws)  # type: ignore[arg-type]
    await manager.enqueue("conn", {"op": "pong", "ts": 1})
    await asyncio.wait_for(ws.send_entered.wait(), timeout=1.0)
    await manager.enqueue("conn", {"op": "pong", "ts": 2})
    assert not conn.send_queue.empty()

    await manager.disconnect("conn")
    assert conn.send_queue.empty()
    assert events == ["sender_cancelled", "ws_closed"]

    # _schedule_cleanup 完成后应由 done_callback 自动从 _cleanup_tasks 清除
    ws2 = FakeWebSocket()
    conn2 = await manager.connect("conn2", ws2)  # type: ignore[arg-type]
    assert conn2.sender_task is not None
    conn2.sender_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await conn2.sender_task
    manager._schedule_cleanup("conn2")
    assert "conn2" in manager._cleanup_tasks
    await asyncio.sleep(0.05)
    assert "conn2" not in manager._cleanup_tasks
    assert "conn2" not in manager.connections


@pytest.mark.asyncio
async def test_monitor_replay_yields_and_backpressures_without_kicking_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.maisaka.display import stage_status_board
    from src.maisaka.monitor import event_store
    from src.webui.routers.websocket import unified

    class _AsyncYieldWebSocket(FakeWebSocket):
        async def send_text(self, text: str) -> None:
            await asyncio.sleep(0)
            await super().send_text(text)

    monkeypatch.setattr(ws_manager_module, "_SEND_QUEUE_MAXSIZE", 32)
    manager = UnifiedWebSocketManager()
    websocket = _AsyncYieldWebSocket()
    await manager.connect("conn", websocket)  # type: ignore[arg-type]

    replay_events = [
        {"event": "llm.step", "data": {"session_id": "s", "event_id": i, "seq": i}}
        for i in range(1, 201)
    ]
    page = event_store.MonitorEventPage(
        events=replay_events,
        oldest_event_id=1,
        has_more=False,
    )
    monkeypatch.setattr(unified, "websocket_manager", manager)
    monkeypatch.setattr(event_store, "replay_monitor_events", lambda **kwargs: replay_events)
    monkeypatch.setattr(event_store, "load_session_event_page", lambda **kwargs: page)
    monkeypatch.setattr(stage_status_board, "get_stage_status_snapshot", lambda: [])

    try:
        await unified._handle_maisaka_monitor_subscribe("conn", "sub-1", {"replay_limit": 200})
        await _drain(manager, "conn")
        assert "conn" in manager.connections
        assert websocket.closed is False
        replayed = [msg for msg in websocket.sent if msg.get("event") == "llm.step"]
        assert len(replayed) == 200
        assert [msg["data"]["seq"] for msg in replayed] == list(range(1, 201))

        websocket.sent.clear()
        await unified._handle_maisaka_monitor_call(
            "conn",
            {"id": "hist-1", "method": "history.load", "data": {"session_id": "s", "limit": 200}},
        )
        await _drain(manager, "conn")
        assert "conn" in manager.connections
        assert websocket.closed is False
        hist_replayed = [msg for msg in websocket.sent if msg.get("event") == "llm.step"]
        assert len(hist_replayed) == 200
        assert websocket.sent[-1]["op"] == "response"
        assert websocket.sent[-1]["ok"] is True
    finally:
        await manager.disconnect("conn")


def test_plugin_runtime_closed_http_loop_catches_runtime_error_and_unsubscribes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.plugin_runtime.integration import PluginRuntimeManager
    from src.webui.routers.websocket import plugin_runtime as runtime_ws

    manager = PluginRuntimeManager()
    monkeypatch.setattr(runtime_ws, "get_plugin_runtime_manager", lambda: manager)
    monkeypatch.setattr(runtime_ws.websocket_manager, "send_event", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(runtime_ws.websocket_manager, "send_response", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(runtime_ws.websocket_manager, "subscribe", lambda *a, **k: None)

    http_loop = asyncio.new_event_loop()
    try:
        http_loop.run_until_complete(runtime_ws.subscribe_plugin_runtime("conn-closed", None))
        assert len(manager._status_listeners) == 1
    finally:
        pending = asyncio.all_tasks(http_loop)
        for task in pending:
            task.cancel()
        if pending:
            http_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        http_loop.close()

    # 模拟 HTTP 循环关闭但停机前仍在 _status_listeners 中残留回调，或由外部强制保留
    assert not manager._status_listeners

    # 重新构造仅闭合 loop 的竞态：订阅后立即关闭 loop 不经 finally 清理
    http_loop2 = asyncio.new_event_loop()
    captured: List[Any] = []
    orig_sub = manager.subscribe_status_changes

    def spy_sub(cb: Any) -> Any:
        captured.append(cb)
        return orig_sub(cb)

    monkeypatch.setattr(manager, "subscribe_status_changes", spy_sub)
    http_loop2.run_until_complete(runtime_ws.subscribe_plugin_runtime("conn-race", None))
    http_loop2.close()

    assert len(manager._status_listeners) == 1
    manager._notify_status_changed()
    assert not manager._status_listeners
    runtime_ws._subscriptions.pop("conn-race", None)
