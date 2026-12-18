from typing import Optional

import asyncio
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
