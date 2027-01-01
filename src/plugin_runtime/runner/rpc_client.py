"""Runner 端 RPC 客户端。"""

from dataclasses import dataclass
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


@dataclass(slots=True)
class _QueuedSend:
    """待由单写协程发送的帧及其完成状态。"""

    connection: Connection
    data: bytes
    future: asyncio.Future[None]
    deadline: Optional[float] = None
    started: bool = False


class RPCClient:
    """Runner 端 RPC 客户端。"""

    def __init__(
        self,
        host_address: str,
        session_token: str,
        codec: Optional[MsgPackCodec] = None,
    ) -> None:
        """初始化 RPC 客户端。

        Args:
            host_address: Host 的 IPC 地址。
            session_token: 握手用会话令牌。
            codec: 可选的编解码器实现。
        """
        self._host_address: str = host_address
        self._session_token: str = session_token
        self._codec: MsgPackCodec = codec or MsgPackCodec()

        self._id_gen = RequestIdGenerator()
        self._connection: Optional[Connection] = None
        self._runner_id: str = str(uuid.uuid4())
        self._method_handlers: Dict[str, MethodHandler] = {}
        self._pending_requests: Dict[int, asyncio.Future[Envelope]] = {}
        self._running: bool = False
        self._send_queue: Optional[asyncio.Queue[_QueuedSend]] = None
        self._send_task: Optional[asyncio.Task[None]] = None
        self._recv_task: Optional[asyncio.Task[None]] = None
        self._background_tasks: Set[asyncio.Task[Any]] = set()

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

        with diagnostic_stage("runner.send_hello"):
            await connection.send_frame(self._codec.encode_envelope(envelope))

        with diagnostic_stage("runner.wait_hello_response:timeout=30s"):
            resp_data = await asyncio.wait_for(connection.recv_frame(), timeout=30.0)
        response = self._codec.decode_envelope(resp_data)
        resp_payload = HelloResponsePayload.model_validate(response.payload)

        if not resp_payload.accepted:
            logger.error(f"握手被拒绝: {resp_payload.reason}")
            await self.disconnect()
            return False

        logger.info(f"握手成功: host_version={resp_payload.host_version}")
        self._running = True
        self._send_queue = asyncio.Queue()
        self._send_task = asyncio.create_task(self._send_loop(), name="RPCClient.send")
        self._recv_task = asyncio.create_task(self._recv_loop(), name="RPCClient.recv")
        return True

    def _fail_pending_requests(self, code: ErrorCode, message: str) -> None:
        """失败并清空全部未完成的等待请求。"""
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(RPCError(code, message))
        self._pending_requests.clear()

    def _fail_queued_sends(self, code: ErrorCode, message: str) -> None:
        """失败并清空尚未开始发送的排队帧。"""
        if self._send_queue is None:
            return
        while True:
            try:
                queued = self._send_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not queued.future.done():
                queued.future.set_exception(RPCError(code, message))
            self._send_queue.task_done()

    async def _close_broken_connection(self, connection: Connection, reason: str) -> None:
        """关闭发送超时或已损坏的连接，并立即失败所有未完成请求。"""
        if self._connection is connection:
            self._running = False
            self._connection = None
        self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, reason)
        self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, reason)
        with contextlib.suppress(Exception):
            await connection.close()

    async def disconnect(self) -> None:
        """断开与 Host 的连接并清理状态。"""
        self._running = False
        connection = self._connection
        self._connection = None

        self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, "连接已关闭")
        self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, "连接已关闭")

        send_task = self._send_task
        self._send_task = None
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
        send_completed = False

        try:
            await self._enqueue_send(connection, encoded, deadline=deadline)
            send_completed = True
            return await asyncio.wait_for(
                future,
                timeout=max(0.0, deadline - loop.time()),
            )
        except asyncio.TimeoutError:
            self._pending_requests.pop(request_id, None)
            if not send_completed and self._send_queue is None:
                await self._close_broken_connection(
                    connection,
                    f"Host 发送超时，连接已关闭 ({timeout_ms}ms)",
                )
            raise RPCError(ErrorCode.E_TIMEOUT, f"请求 {method} 超时 ({timeout_ms}ms)") from None
        except asyncio.CancelledError:
            # 帧写入由 _send_loop 独立保护或跳过，取消单个调用方不再关闭整条连接。
            raise
        except (ConnectionError, ConnectionClosed) as exc:
            await self._close_broken_connection(connection, "Host 连接已断开")
            raise RPCError(ErrorCode.E_SHUTTING_DOWN, f"Host 连接已断开: {exc}") from exc
        except Exception as exc:
            if isinstance(exc, RPCError):
                raise
            raise RPCError(ErrorCode.E_UNKNOWN, str(exc)) from exc
        finally:
            # 卸载或业务协程取消时必须回收等待表；若发送阶段提前失败，消费响应 Future 上已设置的异常避免未检索告警。
            self._pending_requests.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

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
        """后台单写协程：串行写帧，隔离调用方取消与底层流帧边界。"""
        send_queue = self._send_queue
        if send_queue is None:
            return

        while True:
            try:
                queued = await send_queue.get()
            except asyncio.CancelledError:
                break

            connection = queued.connection
            send_future = queued.future
            try:
                if send_future.done():
                    continue
                if connection.is_closed or self._connection is not connection:
                    raise ConnectionClosed("连接已关闭")
                queued.started = True
                if queued.deadline is None:
                    await connection.send_frame(queued.data)
                else:
                    remaining = queued.deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        # 尚未开始写帧就已在排队阶段超时：只失败当前请求，不关闭健康连接。
                        send_future.set_exception(RPCError(ErrorCode.E_TIMEOUT, "请求在发送排队阶段超时"))
                        continue
                    try:
                        await asyncio.wait_for(connection.send_frame(queued.data), timeout=remaining)
                    except asyncio.TimeoutError:
                        await self._close_broken_connection(connection, "Host 发送超时，连接已关闭")
                        if not send_future.done():
                            send_future.set_exception(RPCError(ErrorCode.E_TIMEOUT, "Host 发送超时，连接已关闭"))
                        break
                if not send_future.done():
                    send_future.set_result(None)
            except asyncio.CancelledError:
                if not send_future.done():
                    send_future.set_exception(RPCError(ErrorCode.E_SHUTTING_DOWN, "连接已关闭"))
                raise
            except (ConnectionError, ConnectionClosed) as exc:
                await self._close_broken_connection(connection, "Host 连接已断开")
                if not send_future.done():
                    send_future.set_exception(RPCError(ErrorCode.E_SHUTTING_DOWN, f"Host 连接已断开: {exc}"))
                break
            except Exception as exc:
                if not send_future.done():
                    send_future.set_exception(
                        exc if isinstance(exc, RPCError) else RPCError(ErrorCode.E_UNKNOWN, str(exc))
                    )
            finally:
                send_queue.task_done()

    async def _enqueue_send(
        self,
        connection: Connection,
        data: bytes,
        *,
        deadline: Optional[float] = None,
    ) -> None:
        """将待发送帧入队并等待发送完成；调用方取消不影响底层完整写帧。"""
        if connection.is_closed or self._connection is not connection:
            raise ConnectionClosed("连接已关闭")

        send_queue = self._send_queue
        send_task = self._send_task
        if send_queue is None or send_task is None or send_task.done():
            if deadline is None:
                await connection.send_frame(data)
                return
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(connection.send_frame(data), timeout=max(0.0, deadline - loop.time()))
            return

        loop = asyncio.get_running_loop()
        send_future: asyncio.Future[None] = loop.create_future()
        queued = _QueuedSend(connection=connection, data=data, future=send_future, deadline=deadline)
        send_queue.put_nowait(queued)

        if deadline is None:
            try:
                await send_future
            except BaseException:
                if not send_future.done():
                    send_future.cancel()
                raise
            return

        try:
            await asyncio.wait_for(asyncio.shield(send_future), timeout=max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            if queued.started:
                # 帧已进入 _send_loop 的 send_frame，等待其自身超时分支完成关连接与异常设置，避免竞态。
                await send_future
                return
            # 仍在排队尚未写入，只取消自身条目，不关闭健康连接。
            if not send_future.done():
                send_future.cancel()
            raise
        except BaseException:
            if not send_future.done():
                send_future.cancel()
            raise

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
            owns_connection = self._connection is connection
            if owns_connection:
                self._running = False
                self._connection = None
            self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, disconnect_reason)
            self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, disconnect_reason)
            if owns_connection:
                send_task = self._send_task
                self._send_task = None
                if send_task is not None and send_task is not asyncio.current_task():
                    send_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await send_task
                self._send_queue = None
            if connection is not None:
                with contextlib.suppress(Exception):
                    await connection.close()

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
        with contextlib.suppress(ConnectionError, ConnectionClosed, RPCError):
            await self._enqueue_send(connection, self._codec.encode_envelope(response))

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
