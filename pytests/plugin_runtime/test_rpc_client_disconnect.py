from typing import Any, Dict, Optional

import asyncio
import gc
import time

import pytest

from src.plugin_runtime.host.rpc_server import RPCServer
from src.plugin_runtime.protocol.codec import MsgPackCodec
from src.plugin_runtime.protocol.envelope import Envelope, HelloResponsePayload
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
async def test_rpc_client_cancel_during_send_frame_keeps_connection_and_other_requests_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="cancel-mid-send-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "cancel-mid-send-token")

    slow_arrived = asyncio.Event()
    release_slow = asyncio.Event()
    send_entered = asyncio.Event()
    release_send = asyncio.Event()

    async def slow_handler(envelope: Envelope) -> Envelope:
        if len(envelope.payload or {}) == 0 and slow_arrived.is_set():
            return envelope.make_response(payload={"late": True})
        slow_arrived.set()
        await release_slow.wait()
        return envelope.make_response(payload={"ok": True})

    async def ping_handler(envelope: Envelope) -> Envelope:
        return envelope.make_response(payload={"pong": True})

    server.register_method("cap.slow", slow_handler)
    server.register_method("cap.ping", ping_handler)

    await server.start()
    try:
        assert await client.connect_and_handshake()
        conn = client._connection
        assert conn is not None

        in_flight = asyncio.create_task(client.send_request("cap.slow", timeout_ms=30000))
        await asyncio.wait_for(slow_arrived.wait(), timeout=5.0)

        orig_send_frame = conn.send_frame
        intercepted = False

        async def blocked_once(data: bytes) -> None:
            nonlocal intercepted
            if not intercepted:
                intercepted = True
                send_entered.set()
                await release_send.wait()
            await orig_send_frame(data)

        monkeypatch.setattr(conn, "send_frame", blocked_once)

        cancelled_req = asyncio.create_task(
            client.send_request("cap.slow", payload={"tag": "cancel"}, timeout_ms=30000)
        )
        await asyncio.wait_for(send_entered.wait(), timeout=5.0)

        cancelled_req.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled_req, timeout=1.0)

        assert client.is_connected
        assert not conn.is_closed
        assert len(client._pending_requests) == 1

        release_send.set()
        release_slow.set()

        in_flight_resp = await asyncio.wait_for(in_flight, timeout=3.0)
        assert in_flight_resp.payload == {"ok": True}

        pong = await asyncio.wait_for(client.send_request("cap.ping", timeout_ms=5000), timeout=3.0)
        assert pong.payload == {"pong": True}
    finally:
        release_send.set()
        release_slow.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_client_cancel_queued_request_behind_slow_send_does_not_disconnect_or_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="cancel-queued-send-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "cancel-queued-send-token")

    first_sending = asyncio.Event()
    release_first = asyncio.Event()
    second_calls = 0

    async def first_handler(envelope: Envelope) -> Envelope:
        return envelope.make_response(payload={"first": True})

    async def second_handler(envelope: Envelope) -> Envelope:
        nonlocal second_calls
        second_calls += 1
        return envelope.make_response(payload={"second": True})

    async def ping_handler(envelope: Envelope) -> Envelope:
        return envelope.make_response(payload={"pong": True})

    server.register_method("cap.first", first_handler)
    server.register_method("cap.second", second_handler)
    server.register_method("cap.ping", ping_handler)

    await server.start()
    try:
        assert await client.connect_and_handshake()
        conn = client._connection
        assert conn is not None

        orig_send_frame = conn.send_frame
        intercepted = False

        async def slow_first_send(data: bytes) -> None:
            nonlocal intercepted
            if not intercepted:
                intercepted = True
                first_sending.set()
                await release_first.wait()
            await orig_send_frame(data)

        monkeypatch.setattr(conn, "send_frame", slow_first_send)

        first_task = asyncio.create_task(client.send_request("cap.first", timeout_ms=30000))
        await asyncio.wait_for(first_sending.wait(), timeout=5.0)

        second_task = asyncio.create_task(client.send_request("cap.second", timeout_ms=30000))
        await asyncio.sleep(0)
        assert client._send_queue is not None and client._send_queue.qsize() == 1

        second_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(second_task, timeout=1.0)

        assert client.is_connected
        assert not conn.is_closed

        release_first.set()
        first_resp = await asyncio.wait_for(first_task, timeout=3.0)
        assert first_resp.payload == {"first": True}

        pong = await asyncio.wait_for(client.send_request("cap.ping", timeout_ms=5000), timeout=3.0)
        assert pong.payload == {"pong": True}
        assert second_calls == 0
    finally:
        release_first.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_client_short_timeout_in_send_queue_does_not_close_healthy_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="queue-timeout-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "queue-timeout-token")

    first_sending = asyncio.Event()
    release_first = asyncio.Event()

    async def ok_handler(envelope: Envelope) -> Envelope:
        return envelope.make_response(payload={"ok": True})

    server.register_method("cap.first", ok_handler)
    server.register_method("cap.short", ok_handler)

    await server.start()
    try:
        assert await client.connect_and_handshake()
        conn = client._connection
        assert conn is not None

        orig_send_frame = conn.send_frame
        intercepted = False

        async def slow_first_send(data: bytes) -> None:
            nonlocal intercepted
            if not intercepted:
                intercepted = True
                first_sending.set()
                await release_first.wait()
            await orig_send_frame(data)

        monkeypatch.setattr(conn, "send_frame", slow_first_send)

        long_task = asyncio.create_task(client.send_request("cap.first", timeout_ms=5000))
        await asyncio.wait_for(first_sending.wait(), timeout=5.0)

        short_task = asyncio.create_task(client.send_request("cap.short", timeout_ms=40))
        with pytest.raises(RPCError) as exc_info:
            await asyncio.wait_for(short_task, timeout=1.0)

        assert exc_info.value.code == ErrorCode.E_TIMEOUT
        assert client.is_connected
        assert not conn.is_closed

        release_first.set()
        long_resp = await asyncio.wait_for(long_task, timeout=3.0)
        assert long_resp.payload == {"ok": True}
    finally:
        release_first.set()
        await client.disconnect()
        await server.stop()


@pytest.mark.asyncio
async def test_rpc_client_send_failure_after_caller_cancel_closes_connection_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = create_transport_server()
    server = RPCServer(transport, session_token="send-fail-after-cancel-token", host_version="1.4.10")
    client = RPCClient(transport.get_address(), "send-fail-after-cancel-token")

    slow_arrived = asyncio.Event()
    release_slow = asyncio.Event()
    send_entered = asyncio.Event()
    trigger_failure = asyncio.Event()

    async def slow_handler(envelope: Envelope) -> Envelope:
        slow_arrived.set()
        await release_slow.wait()
        return envelope.make_response(payload={"ok": True})

    server.register_method("cap.slow", slow_handler)

    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_exceptions: list[Dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: loop_exceptions.append(context))

    await server.start()
    try:
        assert await client.connect_and_handshake()
        conn = client._connection
        assert conn is not None

        pending_task = asyncio.create_task(client.send_request("cap.slow", timeout_ms=30000))
        await asyncio.wait_for(slow_arrived.wait(), timeout=5.0)

        async def failing_send(_data: bytes) -> None:
            send_entered.set()
            await trigger_failure.wait()
            raise ConnectionResetError("Connection lost")

        monkeypatch.setattr(conn, "send_frame", failing_send)

        cancelled_task = asyncio.create_task(client.send_request("cap.slow", timeout_ms=30000))
        await asyncio.wait_for(send_entered.wait(), timeout=5.0)

        cancelled_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled_task, timeout=1.0)

        assert client.is_connected

        trigger_failure.set()
        with pytest.raises(RPCError) as exc_info:
            await asyncio.wait_for(pending_task, timeout=3.0)

        assert exc_info.value.code == ErrorCode.E_SHUTTING_DOWN
        assert not client.is_connected
        assert conn.is_closed
        assert client._pending_requests == {}

        await asyncio.sleep(0)
        gc.collect()
        assert loop_exceptions == []
    finally:
        loop.set_exception_handler(previous_handler)
        trigger_failure.set()
        release_slow.set()
        await client.disconnect()
        await server.stop()
