from typing import Optional

import asyncio
import time
import pytest

from src.plugin_runtime.host.rpc_server import RPCServer
from src.plugin_runtime.protocol.codec import MsgPackCodec
from src.plugin_runtime.protocol.envelope import Envelope, HelloResponsePayload, MessageType
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugin_runtime.runner.rpc_client import RPCClient
from src.plugin_runtime.runner.runner_main import PluginRunner
from src.plugin_runtime.transport.base import Connection
from src.plugin_runtime.transport.factory import create_transport_server


@pytest.mark.asyncio
async def test_rpc_client_fails_pending_requests_immediately_on_remote_disconnect() -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="disconnect-test-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "disconnect-test-token")

    request_arrived = asyncio.Event()
    hold_handler = asyncio.Event()

    async def slow_handler(envelope: Envelope) -> Envelope:
        request_arrived.set()
        await hold_handler.wait()
        return envelope.make_response(payload={"ok": True})

    server.register_method("cap.slow", slow_handler)

    await server.start()
    try:
        assert await client.connect_and_handshake()
        assert client.is_connected

        pending_task = asyncio.create_task(client.send_request("cap.slow", timeout_ms=30000))
        await asyncio.wait_for(request_arrived.wait(), timeout=5.0)

        started = time.monotonic()
        await server.stop()

        with pytest.raises(RPCError) as exc_info:
            await asyncio.wait_for(pending_task, timeout=3.0)

        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        assert exc_info.value.code == ErrorCode.E_SHUTTING_DOWN
        assert not client.is_connected
        assert client._pending_requests == {}

        # Repeated disconnect calls must remain idempotent after remote EOF.
        await client.disconnect()
        await client.disconnect()
    finally:
        hold_handler.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_client_delivers_response_received_right_before_remote_close() -> None:
    transport = create_transport_server()
    codec = MsgPackCodec()
    peer_conn_holder: list[Connection] = []

    async def raw_peer_handler(conn: Connection) -> None:
        peer_conn_holder.append(conn)
        hello_raw = await asyncio.wait_for(conn.recv_frame(), timeout=5.0)
        hello_env = codec.decode_envelope(hello_raw)
        hello_resp = hello_env.make_response(
            payload=HelloResponsePayload(accepted=True, host_version="1.4.10").model_dump()
        )
        await conn.send_frame(codec.encode_envelope(hello_resp))

        req_raw = await asyncio.wait_for(conn.recv_frame(), timeout=5.0)
        req_env = codec.decode_envelope(req_raw)
        resp_env = req_env.make_response(payload={"value": 42})
        await conn.send_frame(codec.encode_envelope(resp_env))
        await conn.close()

    await transport.start(raw_peer_handler)
    client = RPCClient(transport.get_address(), "raw-close-token", codec=codec)
    try:
        assert await client.connect_and_handshake()
        response = await asyncio.wait_for(client.send_request("cap.echo", timeout_ms=5000), timeout=3.0)
        assert response.payload == {"value": 42}

        if client._recv_task is not None:
            await asyncio.wait_for(client._recv_task, timeout=3.0)
        assert not client.is_connected
    finally:
        for conn in peer_conn_holder:
            await conn.close()
        await client.disconnect()
        await transport.stop()


@pytest.mark.asyncio
async def test_rpc_client_cleans_up_cancelled_request_and_keeps_connection_usable() -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="cancel-test-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "cancel-test-token")

    blocked_arrived = asyncio.Event()
    release_blocked = asyncio.Event()

    async def blocked_handler(envelope: Envelope) -> Envelope:
        blocked_arrived.set()
        await release_blocked.wait()
        return envelope.make_response(payload={"late": True})

    async def fast_handler(envelope: Envelope) -> Envelope:
        return envelope.make_response(payload={"pong": True})

    server.register_method("cap.blocked", blocked_handler)
    server.register_method("cap.ping", fast_handler)

    await server.start()
    try:
        assert await client.connect_and_handshake()

        cancelled_req = asyncio.create_task(client.send_request("cap.blocked", timeout_ms=30000))
        await asyncio.wait_for(blocked_arrived.wait(), timeout=5.0)
        assert len(client._pending_requests) == 1

        cancelled_req.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_req

        assert client._pending_requests == {}
        release_blocked.set()

        pong = await asyncio.wait_for(client.send_request("cap.ping", timeout_ms=5000), timeout=3.0)
        assert pong.payload == {"pong": True}
        assert client.is_connected
    finally:
        release_blocked.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_plugin_runner_wait_for_shutdown_exits_when_rpc_disconnects() -> None:
    runner = PluginRunner("unused", "token", [])
    disconnected_client: Optional[RPCClient] = runner._rpc_client
    assert disconnected_client is not None
    assert not disconnected_client.is_connected

    await asyncio.wait_for(runner._wait_for_shutdown(), timeout=0.5)


@pytest.mark.asyncio
async def test_rpc_client_times_out_during_blocked_send_frame_and_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="client-send-timeout-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "client-send-timeout-token")
    release_send = asyncio.Event()

    await server.start()
    try:
        assert await client.connect_and_handshake()
        conn = client._connection
        assert conn is not None

        async def stalled_send(_data: bytes) -> None:
            await release_send.wait()

        monkeypatch.setattr(conn, "send_frame", stalled_send)

        started = time.monotonic()
        with pytest.raises(RPCError) as exc_info:
            await asyncio.wait_for(client.send_request("cap.stalled", timeout_ms=60), timeout=1.5)
        elapsed = time.monotonic() - started

        assert elapsed < 0.8
        assert exc_info.value.code == ErrorCode.E_TIMEOUT
        assert conn.is_closed
        assert not client.is_connected
        assert client._pending_requests == {}
    finally:
        release_send.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_server_times_out_during_blocked_send_frame_and_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="server-send-timeout-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "server-send-timeout-token")
    release_send = asyncio.Event()

    await server.start()
    try:
        assert await client.connect_and_handshake()
        conn = server._connection
        assert conn is not None

        async def stalled_send(_data: bytes) -> None:
            await release_send.wait()

        monkeypatch.setattr(conn, "send_frame", stalled_send)

        started = time.monotonic()
        with pytest.raises(RPCError) as exc_info:
            await asyncio.wait_for(server.send_request("plugin.stalled", timeout_ms=60), timeout=1.5)
        elapsed = time.monotonic() - started

        assert elapsed < 0.8
        assert exc_info.value.code == ErrorCode.E_TIMEOUT
        assert conn.is_closed
        assert not server.is_connected
        assert server._pending_requests == {}
        assert server._pending_request_metadata == {}
    finally:
        release_send.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_server_and_client_queue_timeout_preserve_shared_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="queue-timeout-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "queue-timeout-token")

    async def echo_handler(envelope: Envelope) -> Envelope:
        return envelope.make_response(payload={"method": envelope.method})

    server.register_method("cap.slow", echo_handler)
    server.register_method("cap.ping", echo_handler)
    client.register_method("plugin.slow", echo_handler)
    client.register_method("plugin.ping", echo_handler)

    await server.start()
    try:
        assert await client.connect_and_handshake()

        async def _verify_queue_timeout(peer: object, slow_method: str, queued_method: str, ping_method: str) -> None:
            conn = peer._connection  # type: ignore[attr-defined]
            assert conn is not None
            orig_send = conn.send_frame
            in_first_send = asyncio.Event()
            release_first_send = asyncio.Event()
            first = True

            async def gated_send(data: bytes) -> None:
                nonlocal first
                if first:
                    first = False
                    in_first_send.set()
                    await release_first_send.wait()
                await orig_send(data)

            monkeypatch.setattr(conn, "send_frame", gated_send)
            try:
                slow_task = asyncio.create_task(peer.send_request(slow_method, timeout_ms=5000))  # type: ignore[attr-defined]
                await asyncio.wait_for(in_first_send.wait(), timeout=2.0)

                with pytest.raises(RPCError) as exc_info:
                    await peer.send_request(queued_method, timeout_ms=30)  # type: ignore[attr-defined]
                assert exc_info.value.code == ErrorCode.E_TIMEOUT
                assert not conn.is_closed
                assert peer.is_connected  # type: ignore[attr-defined]
            finally:
                release_first_send.set()
                monkeypatch.setattr(conn, "send_frame", orig_send)

            slow_resp = await asyncio.wait_for(slow_task, timeout=2.0)
            assert slow_resp.payload["method"] == slow_method
            ping_resp = await asyncio.wait_for(
                peer.send_request(ping_method, timeout_ms=2000), timeout=2.0  # type: ignore[attr-defined]
            )
            assert ping_resp.payload["method"] == ping_method

        await _verify_queue_timeout(server, "plugin.slow", "plugin.queued", "plugin.ping")
        await _verify_queue_timeout(client, "cap.slow", "cap.queued", "cap.ping")
    finally:
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_server_handshake_does_not_hold_lock_across_recv_and_stop_awaits_tasks() -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="handshake-lock-token", host_version="1.4.10")
    started_recv = asyncio.Event()
    release_recv = asyncio.Event()

    class _SlowHandshakeConn:
        is_closed = False

        async def recv_frame(self) -> bytes:
            started_recv.set()
            await release_recv.wait()
            return b""

        async def send_frame(self, _data: bytes) -> None:
            return None

        async def close(self) -> None:
            self.is_closed = True

    await server.start()
    task = asyncio.create_task(server._handle_handshake(_SlowHandshakeConn()))  # type: ignore[arg-type]
    server._tasks.add(task)
    task.add_done_callback(server._tasks.discard)
    try:
        await asyncio.wait_for(started_recv.wait(), timeout=2.0)
        assert not server._connection_lock.locked()
    finally:
        release_recv.set()
        await server.stop()
        assert server._tasks == set()


@pytest.mark.asyncio
async def test_runner_shutdown_reverse_order_fault_isolation_and_debug_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.plugin_runtime.protocol.envelope import ShutdownPayload
    from src.plugin_runtime.runner.manifest_validator import PluginManifest
    from src.plugin_runtime.runner.plugin_loader import PluginMeta

    runner = PluginRunner("unused", "token", [])
    order: list[str] = []

    manifest_base = {
        "manifest_version": 2,
        "version": "1.0.0",
        "description": "shutdown order test",
        "author": {"name": "MaiBot", "url": "https://example.com"},
        "license": "GPL-v3.0-or-later",
        "urls": {"repository": "https://example.com/repo"},
        "host_application": {"min_version": "1.0.0", "max_version": "9.9.9"},
        "sdk": {"min_version": "2.0.0", "max_version": "9.9.9"},
        "capabilities": [],
        "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    manifest_a = PluginManifest.model_validate({**manifest_base, "id": "plug.a", "name": "A"})
    manifest_b = PluginManifest.model_validate({
        **manifest_base,
        "id": "plug.b",
        "name": "B",
        "dependencies": [{"type": "plugin", "id": "plug.a", "version_spec": ">=1.0.0"}],
    })
    meta_a = PluginMeta("plug.a", "/tmp/a", "mod_a", object(), manifest_a)
    meta_b = PluginMeta("plug.b", "/tmp/b", "mod_b", object(), manifest_b)
    runner._loader.set_loaded_plugin(meta_a)
    runner._loader.set_loaded_plugin(meta_b)

    async def fake_unload(meta: PluginMeta, **_kwargs: object) -> None:
        order.append(meta.plugin_id)
        if meta.plugin_id == "plug.b":
            raise RuntimeError("unload b failed")

    monkeypatch.setattr(runner, "_unload_plugin", fake_unload)
    resp = await runner._handle_shutdown(
        Envelope(
            request_id=1,
            message_type=MessageType.REQUEST,
            method="plugin.shutdown",
            payload=ShutdownPayload(reason="test").model_dump(),
        )
    )
    assert resp.payload == {"acknowledged": True}
    assert order == ["plug.b", "plug.a"]
    assert runner._shutting_down is True
    assert runner._shutdown_event.is_set()

    # 诊断任务使用独立根 Context 并被 _debug_tasks 强引用托管，不污染插件任务代数。
    observed_debug_task_tracked: list[bool] = []

    async def fake_write(_event: str, _payload: dict) -> None:
        current = asyncio.current_task()
        observed_debug_task_tracked.append(current in runner._plugin_tasks._generations["plug.c"].tasks)

    monkeypatch.setenv("MAIBOT_RUNNER_RPC_DEBUG", "1")
    monkeypatch.setattr(runner, "_write_debug_event", fake_write)
    runner._plugin_tasks.activate("plug.c")
    with runner._plugin_tasks.task_factory():
        with runner._plugin_tasks.scope("plug.c"):
            runner._schedule_debug_event("test_event", {"k": "v"})
            pending = list(runner._debug_tasks)
            assert len(pending) == 1
            assert pending[0] not in runner._plugin_tasks._generations["plug.c"].tasks
    await asyncio.gather(*pending)
    assert observed_debug_task_tracked == [False]
    assert runner._debug_tasks == set()
