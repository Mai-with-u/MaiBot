"""Runner 端 RPC 客户端。"""

from importlib.metadata import version
from typing import Any, Awaitable, Callable, Dict, Optional, Set, cast

import asyncio
import contextlib
import uuid

from src.common.logger import get_logger
from src.common.startup_diagnostics import diagnostic_stage
from src.plugin_runtime.local_sdk import read_local_sdk_version
from src.plugin_runtime.protocol.codec import MsgPackCodec
from src.plugin_runtime.protocol.envelope import (
    Envelope,
    HelloPayload,
    HelloResponsePayload,
    MessageType,
    RequestIdGenerator,
)
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugin_runtime.protocol.send_queue import (
    QueuedSendItem,
    consume_future_exception,
    enqueue_send,
    fail_queued_sends,
    run_send_loop,
)
from src.plugin_runtime.transport.base import Connection, ConnectionClosed
from src.plugin_runtime.transport.factory import create_transport_client

logger = get_logger("plugin_runtime.runner.rpc_client")

MethodHandler = Callable[[Envelope], Awaitable[Envelope]]


def _get_sdk_version() -> str:
    """读取 SDK 版本号。

    Returns:
        str: 本地开发 SDK 或已安装 SDK 的真实版本；读取失败时保留原始异常。
    """
    local_sdk_version = read_local_sdk_version()
    if local_sdk_version:
        return local_sdk_version

    return version("maibot-plugin-sdk")


SDK_VERSION = _get_sdk_version()


class RPCClient:
    """Runner 端 RPC 客户端。"""

    def __init__(
        self,
        host_address: str,
        session_token: str,
        codec: Optional[MsgPackCodec] = None,
        send_queue_size: int = 128,
        disconnect_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        """初始化 RPC 客户端。

        Args:
            host_address: Host 的 IPC 地址。
            session_token: 握手用会话令牌。
            codec: 可选的编解码器实现。
            send_queue_size: 有界发送队列容量。
            disconnect_callback: 连接断开时的通知回调。
        """
        self._host_address: str = host_address
        self._session_token: str = session_token
        self._codec: MsgPackCodec = codec or MsgPackCodec()
        self._send_queue_size: int = send_queue_size
        self._disconnect_callback: Optional[Callable[[], None]] = disconnect_callback

        self._id_gen = RequestIdGenerator()
        self._connection: Optional[Connection] = None
        self._connection_lock: asyncio.Lock = asyncio.Lock()
        self._runner_id: str = str(uuid.uuid4())
        self._method_handlers: Dict[str, MethodHandler] = {}
        self._pending_requests: Dict[int, asyncio.Future[Envelope]] = {}
        self._send_queue: Optional[asyncio.Queue[QueuedSendItem]] = None
        self._send_worker_task: Optional[asyncio.Task[None]] = None
        self._running: bool = False
        self._recv_task: Optional[asyncio.Task[None]] = None
        self._background_tasks: Set[asyncio.Task[Any]] = set()

    def set_disconnect_callback(self, callback: Optional[Callable[[], None]]) -> None:
        """设置或替换连接断开时的通知回调。"""
        self._disconnect_callback = callback

    def _notify_disconnect(self) -> None:
        """触发连接断开通知回调。"""
        if self._disconnect_callback is not None:
            self._disconnect_callback()

    @property
    def is_connected(self) -> bool:
        """返回当前连接是否可用。"""
        return self._connection is not None and not self._connection.is_closed

    def register_method(self, method: str, handler: MethodHandler) -> None:
        """注册 Host -> Runner 的 RPC 处理器。

        Args:
            method: RPC 方法名。
            handler: 方法处理函数。
        """
        self._method_handlers[method] = handler

    def _require_connection(self) -> Connection:
        """返回当前可用连接。

        Returns:
            Connection: 当前连接对象。

        Raises:
            RPCError: 当前未连接到 Host。
        """
        connection = self._connection
        if connection is None or connection.is_closed:
            raise RPCError(ErrorCode.E_UNKNOWN, "未连接到 Host")
        return cast(Connection, connection)

    async def connect_and_handshake(self) -> bool:
        """连接 Host 并完成握手。

        Returns:
            bool: 是否握手成功。
        """
        client = create_transport_client(self._host_address)
        with diagnostic_stage("runner.ipc_connect"):
            self._connection = await client.connect()
        connection = self._require_connection()

        hello = HelloPayload(
            runner_id=self._runner_id,
            sdk_version=SDK_VERSION,
            session_token=self._session_token,
        )
        request_id = self._id_gen.next()
        envelope = Envelope(
            request_id=request_id,
            message_type=MessageType.REQUEST,
            method="runner.hello",
            payload=hello.model_dump(),
        )

        try:
            with diagnostic_stage("runner.send_hello"):
                await connection.send_frame(self._codec.encode_envelope(envelope))

            with diagnostic_stage("runner.wait_hello_response:timeout=30s"):
                resp_data = await asyncio.wait_for(connection.recv_frame(), timeout=30.0)
            response = self._codec.decode_envelope(resp_data)
            resp_payload = HelloResponsePayload.model_validate(response.payload)
        except Exception:
            await self.disconnect()
            raise

        if not resp_payload.accepted:
            logger.error(f"握手被拒绝: {resp_payload.reason}")
            await self.disconnect()
            return False

        logger.info(f"握手成功: host_version={resp_payload.host_version}")
        self._running = True
        self._send_queue = asyncio.Queue(maxsize=self._send_queue_size)
        self._send_worker_task = asyncio.create_task(self._send_loop(), name="RPCClient.send")
        self._recv_task = asyncio.create_task(self._recv_loop(), name="RPCClient.recv")
        return True

    def _fail_pending_requests(self, code: ErrorCode, message: str) -> None:
        """失败并清空全部未完成的等待请求。"""
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(RPCError(code, message))
        self._pending_requests.clear()

    def _fail_queued_sends(self, code: ErrorCode, message: str) -> int:
        """失败并清空发送队列中的待发送请求。"""
        return fail_queued_sends(self._send_queue, code, message)

    async def disconnect(self) -> None:
        """断开与 Host 的连接并清理状态。"""
        async with self._connection_lock:
            self._running = False
            connection = self._connection
            self._connection = None

        self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, "连接已关闭")
        self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, "连接已关闭")

        send_task = self._send_worker_task
        self._send_worker_task = None
        if send_task is not None and send_task is not asyncio.current_task():
            send_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await send_task
        self._send_queue = None

        recv_task = self._recv_task
        self._recv_task = None
        if recv_task is not None and recv_task is not asyncio.current_task():
            recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await recv_task

        current_task = asyncio.current_task()
        pending_tasks = [task for task in self._background_tasks if task is not current_task]
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._background_tasks.clear()

        if connection is not None:
            with contextlib.suppress(Exception):
                await connection.close()
        self._notify_disconnect()

    async def send_request(
        self,
        method: str,
        plugin_id: str = "",
        payload: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 30000,
    ) -> Envelope:
        """向 Host 发送 RPC 请求并等待响应。

        Args:
            method: RPC 方法名。
            plugin_id: 目标插件 ID。
            payload: 请求载荷。
            timeout_ms: 超时时间，单位毫秒。

        Returns:
            Envelope: Host 返回的响应信封。

        Raises:
            RPCError: 发送失败、超时或连接异常。
        """
        connection = self._require_connection()
        request_id = self._id_gen.next()
        envelope = Envelope(
            request_id=request_id,
            message_type=MessageType.REQUEST,
            method=method,
            plugin_id=plugin_id,
            timeout_ms=timeout_ms,
            payload=payload or {},
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000.0
        encoded = self._codec.encode_envelope(envelope)
        future: asyncio.Future[Envelope] = loop.create_future()
        self._pending_requests[request_id] = future

        try:
            await self._enqueue_send(connection, encoded, deadline=deadline)
            return await asyncio.wait_for(
                future,
                timeout=max(0.0, deadline - loop.time()),
            )
        except asyncio.TimeoutError:
            self._pending_requests.pop(request_id, None)
            raise RPCError(ErrorCode.E_TIMEOUT, f"请求 {method} 超时 ({timeout_ms}ms)") from None
        except (ConnectionError, ConnectionClosed) as exc:
            self._pending_requests.pop(request_id, None)
            await self._close_timed_out_send_connection(connection, "Host 连接已断开")
            raise RPCError(ErrorCode.E_SHUTTING_DOWN, f"Host 连接已断开: {exc}") from exc
        except Exception as exc:
            if isinstance(exc, RPCError):
                raise
            raise RPCError(ErrorCode.E_UNKNOWN, str(exc)) from exc
        finally:
            # 卸载取消业务协程时也必须回收等待表，迟到响应不再持有失效 Future。
            self._pending_requests.pop(request_id, None)
            if not future.done():
                future.cancel()
            else:
                consume_future_exception(future)

    async def send_event(
        self,
        method: str,
        plugin_id: str = "",
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        """向 Host 发送单向广播消息。

        Args:
            method: RPC 方法名。
            plugin_id: 目标插件 ID。
            payload: 广播载荷。
        """
        if not self.is_connected:
            return

        connection = self._require_connection()
        request_id = self._id_gen.next()
        envelope = Envelope(
            request_id=request_id,
            message_type=MessageType.BROADCAST,
            method=method,
            plugin_id=plugin_id,
            payload=payload or {},
        )
        await self._enqueue_send(connection, self._codec.encode_envelope(envelope))

    async def _send_loop(self) -> None:
        """后台发送循环：串行消费发送队列，隔离各插件发送写锁与超时。"""
        if self._send_queue is None:
            raise RuntimeError("没有消息队列")

        await run_send_loop(
            self._send_queue,
            disconnected_code=ErrorCode.E_SHUTTING_DOWN,
            disconnected_message="未连接到 Host",
            cancel_error_code=ErrorCode.E_SHUTTING_DOWN,
            cancel_message="连接已关闭",
            frame_timeout_reason="Host 发送帧超时，连接已关闭",
            on_frame_timeout=self._close_timed_out_send_connection,
            connection_error_code=ErrorCode.E_SHUTTING_DOWN,
        )

    async def _close_timed_out_send_connection(self, connection: Connection, reason: str) -> None:
        """关闭发送帧超时或已损坏的连接，防止半帧残留在流中。"""
        should_notify = False
        async with self._connection_lock:
            if self._connection is connection:
                self._running = False
                self._connection = None
                should_notify = True
        if should_notify:
            self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, reason)
            self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, reason)
        with contextlib.suppress(Exception):
            await connection.close()
        if should_notify:
            self._notify_disconnect()

    async def _enqueue_send(
        self,
        connection: Connection,
        data: bytes,
        *,
        deadline: Optional[float] = None,
    ) -> None:
        """通过有界发送队列串行发送帧，确保单条排队超时或取消不拆共享连接。"""
        await enqueue_send(
            self._send_queue,
            connection,
            data,
            deadline=deadline,
            disconnected_code=ErrorCode.E_SHUTTING_DOWN,
            disconnected_message="未连接到 Host",
            on_direct_frame_timeout=self._close_timed_out_send_connection,
            direct_timeout_reason="Host 发送帧超时，连接已关闭",
            direct_cancel_reason="请求发送阶段被取消，连接已关闭",
        )

    async def _recv_loop(self) -> None:
        """持续接收 Host 发来的消息并分发。"""
        connection = self._connection
        disconnect_reason = "Host 连接已断开"
        try:
            while self._running and connection is not None and not connection.is_closed:
                try:
                    data = await connection.recv_frame()
                except (asyncio.IncompleteReadError, ConnectionError, ConnectionClosed):
                    logger.info("Host 连接已断开")
                    break
                except asyncio.CancelledError:
                    disconnect_reason = "连接已关闭"
                    break
                except Exception as exc:
                    disconnect_reason = f"接收帧失败: {exc}"
                    logger.error(disconnect_reason)
                    break

                try:
                    envelope = self._codec.decode_envelope(data)
                except Exception as exc:
                    logger.error(f"解码消息失败: {exc}")
                    continue

                if envelope.is_response():
                    self._handle_response(envelope)
                elif envelope.is_request():
                    self._track_background_task(asyncio.create_task(self._handle_request(envelope)))
                elif envelope.is_broadcast():
                    self._track_background_task(asyncio.create_task(self._handle_broadcast(envelope)))
        finally:
            should_fail_pending = False
            async with self._connection_lock:
                if self._connection is connection:
                    self._running = False
                    self._connection = None
                    should_fail_pending = True
            if should_fail_pending:
                self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, disconnect_reason)
                self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, disconnect_reason)
            if connection is not None:
                with contextlib.suppress(Exception):
                    await connection.close()
            self._notify_disconnect()

    def _handle_response(self, envelope: Envelope) -> None:
        """处理 Host 返回的响应。

        Args:
            envelope: 响应信封。
        """
        future = self._pending_requests.pop(envelope.request_id, None)
        if future is None or future.done():
            return
        if envelope.error:
            future.set_exception(RPCError.from_dict(envelope.error))
        else:
            future.set_result(envelope)

    async def _send_response_safely(self, connection: Connection, response: Envelope) -> None:
        """在连接仍可用时发送响应，对端已断开时静默跳过。"""
        if connection.is_closed:
            return
        try:
            await self._enqueue_send(connection, self._codec.encode_envelope(response))
        except (ConnectionError, ConnectionClosed):
            return
        except RPCError as exc:
            if exc.code in {ErrorCode.E_SHUTTING_DOWN, ErrorCode.E_PLUGIN_CRASHED}:
                return
            logger.warning(f"发送 RPC 响应失败 ({response.method}): {exc}")

    async def _handle_request(self, envelope: Envelope) -> None:
        """处理 Host 发来的请求。

        Args:
            envelope: 请求信封。
        """
        connection = self._connection
        if connection is None or connection.is_closed:
            logger.warning(f"处理请求 {envelope.method} 时连接已关闭，跳过响应")
            return

        handler = self._method_handlers.get(envelope.method)
        if handler is None:
            error_resp = envelope.make_error_response(
                ErrorCode.E_METHOD_NOT_ALLOWED.value,
                f"未注册的方法: {envelope.method}",
            )
            await self._send_response_safely(connection, error_resp)
            return

        try:
            response = await handler(envelope)
            await self._send_response_safely(connection, response)
        except RPCError as exc:
            error_resp = envelope.make_error_response(exc.code.value, exc.message, exc.details)
            await self._send_response_safely(connection, error_resp)
        except Exception as exc:
            logger.error(f"处理请求 {envelope.method} 异常: {exc}", exc_info=True)
            error_resp = envelope.make_error_response(ErrorCode.E_UNKNOWN.value, str(exc))
            await self._send_response_safely(connection, error_resp)

    async def _handle_broadcast(self, envelope: Envelope) -> None:
        """处理 Host 发来的广播事件。

        Args:
            envelope: 广播信封。
        """
        handler = self._method_handlers.get(envelope.method)
        if handler is None:
            return

        try:
            await handler(envelope)
        except Exception as exc:
            logger.error(f"处理广播 {envelope.method} 异常: {exc}", exc_info=True)

    def _track_background_task(self, task: asyncio.Task[Any]) -> None:
        """持有后台任务强引用直到其结束。

        Args:
            task: 后台任务。
        """
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
