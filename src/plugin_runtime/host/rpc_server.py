"""Host 端 RPC Server

负责：
1. 监听 Runner 连接
2. 处理握手（runner.hello）
3. 分发调用请求给 Runner / 处理 Runner 的能力调用
4. 请求-响应关联与超时管理
"""

from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Tuple

import asyncio
import contextlib
import re
import secrets
import time

from src.common.logger import get_logger
from src.plugin_runtime import detect_host_application_version
from src.plugin_runtime.protocol.codec import Codec, MsgPackCodec
from src.plugin_runtime.protocol.envelope import (
    Envelope,
    HelloPayload,
    HelloResponsePayload,
    MAX_SDK_VERSION,
    MIN_SDK_VERSION,
    MessageType,
    RequestIdGenerator,
)
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugin_runtime.transport.base import Connection, TransportServer

_DEFAULT_LOGGER_NAME = "plugin_runtime.host.rpc_server"

# RPC 方法处理器类型
MethodHandler = Callable[[Envelope], Coroutine[Any, Any, Envelope]]


class RPCServer:
    """Host 端 RPC 服务器

    管理与 Runner 的 IPC 连接，处理双向 RPC 调用。
    """

    def __init__(
        self,
        transport: TransportServer,
        session_token: Optional[str] = None,
        codec: Optional[Codec] = None,
        send_queue_size: int = 128,
        host_version: str = "",
        logger_name: str = _DEFAULT_LOGGER_NAME,
        connection_lost_callback: Optional[Callable[[], None]] = None,
    ):
        self._transport = transport
        self._session_token = session_token or secrets.token_hex(32)
        self._codec = codec or MsgPackCodec()
        self._send_queue_size = send_queue_size
        self._host_version = host_version or detect_host_application_version()
        self._logger = get_logger(logger_name)
        self._connection_lost_callback = connection_lost_callback

        self._id_gen = RequestIdGenerator()
        self._connection: Optional[Connection] = None  # 当前活跃的 Runner 连接

        # 方法处理器注册表
        self._method_handlers: Dict[str, MethodHandler] = {}

        # 等待响应的 pending 请求: request_id -> Future
        self._pending_requests: Dict[int, asyncio.Future[Envelope]] = {}
        self._pending_request_metadata: Dict[int, Dict[str, Any]] = {}

        # 发送队列（背压控制）
        self._send_queue: Optional[asyncio.Queue[Tuple[Connection, bytes, asyncio.Future[None], Optional[float]]]] = None
        self._send_worker_task: Optional[asyncio.Task[None]] = None

        # 运行状态
        self._running: bool = False
        self._tasks: Set[asyncio.Task[None]] = set()
        self._last_handshake_rejection_reason: str = ""
        self._connection_lock: asyncio.Lock = asyncio.Lock()

    @property
    def session_token(self) -> str:
        return self._session_token

    @property
    def is_connected(self) -> bool:
        return self._connection is not None and not self._connection.is_closed

    @property
    def last_handshake_rejection_reason(self) -> str:
        """返回最近一次握手被拒绝的原因。"""
        return self._last_handshake_rejection_reason

    def clear_handshake_state(self) -> None:
        """清空最近一次握手拒绝状态。"""
        self._last_handshake_rejection_reason = ""

    def register_method(self, method: str, handler: MethodHandler) -> None:
        """注册 RPC 方法处理器"""
        self._method_handlers[method] = handler

    @staticmethod
    def _summarize_payload(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """提取请求 payload 摘要，避免诊断记录写入完整消息内容。"""

        if not isinstance(payload, dict):
            return {}

        summary: Dict[str, Any] = {"payload_keys": sorted(str(key) for key in payload.keys())}
        if component_name := str(payload.get("component_name") or "").strip():
            summary["component_name"] = component_name
        args = payload.get("args")
        if isinstance(args, dict):
            summary["args_keys"] = sorted(str(key) for key in args.keys())
            summary["args_count"] = len(args)
        if client_type := str(payload.get("client_type") or "").strip():
            summary["client_type"] = client_type
        if operation := str(payload.get("operation") or "").strip():
            summary["operation"] = operation
        return summary

    def get_pending_request_snapshot(self, min_duration_ms: int = 0) -> List[Dict[str, Any]]:
        """返回 Host 当前等待 Runner 响应的请求快照。"""

        now_monotonic = time.monotonic()
        snapshot: List[Dict[str, Any]] = []
        for metadata in self._pending_request_metadata.values():
            duration_ms = int((now_monotonic - float(metadata.get("started_at_monotonic", now_monotonic))) * 1000)
            if duration_ms < min_duration_ms:
                continue
            item = dict(metadata)
            item.pop("started_at_monotonic", None)
            item["duration_ms"] = duration_ms
            snapshot.append(item)
        snapshot.sort(key=lambda item: int(item.get("duration_ms", 0)), reverse=True)
        return snapshot

    async def start(self) -> None:
        """启动 RPC 服务器"""
        self._running = True
        self.clear_handshake_state()
        self._send_queue = asyncio.Queue(maxsize=self._send_queue_size)
        self._send_worker_task = asyncio.create_task(self._send_loop())
        await self._transport.start(self._handle_connection)
        self._logger.debug(f"RPC Server 已启动，监听地址: {self._transport.get_address()}")

    async def stop(self) -> None:
        """停止 RPC 服务器"""
        self._running = False
        self.clear_handshake_state()
        self.abort_pending_requests("服务器正在关闭")

        if self._send_worker_task:
            self._send_worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._send_worker_task
            self._send_worker_task = None

        # 取消后台任务
        for task in tuple(self._tasks):
            task.cancel()
        self._tasks.clear()

        # 关闭连接
        if self._connection:
            await self._connection.close()
            self._connection = None

        await self._transport.stop()
        self._logger.debug("RPC Server 已停止")

    def abort_pending_requests(self, message: str = "服务器正在关闭") -> int:
        """中止所有等待 Runner 响应的请求。"""

        failed_pending_count = self._fail_pending_requests(ErrorCode.E_SHUTTING_DOWN, message)
        failed_send_count = self._fail_queued_sends(ErrorCode.E_SHUTTING_DOWN, message)
        return failed_pending_count + failed_send_count

    async def send_request(
        self,
        method: str,
        plugin_id: str = "",
        payload: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 30000,
    ) -> Envelope:
        """向 Runner 发送 RPC 请求并等待响应

        Args:
            method: RPC 方法名
            plugin_id: 目标插件 ID
            payload: 请求数据
            timeout_ms: 超时时间(ms)

        Returns:
            响应 Envelope

        Raises:
            RPCError: 调用失败
        """
        conn = self._connection
        if not conn or conn.is_closed:
            raise RPCError(ErrorCode.E_PLUGIN_CRASHED, "Runner 未连接")
        request_id = await self._id_gen.next()
        envelope = Envelope(
            request_id=request_id,
            message_type=MessageType.REQUEST,
            method=method,
            plugin_id=plugin_id,
            timeout_ms=timeout_ms,
            payload=payload or {},
        )

        # 注册 pending future
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000.0
        future: asyncio.Future[Envelope] = loop.create_future()
        self._pending_requests[request_id] = future
        self._pending_request_metadata[request_id] = {
            "request_id": request_id,
            "method": method,
            "plugin_id": plugin_id,
            "timeout_ms": timeout_ms,
            "started_at_epoch": time.time(),
            "started_at_monotonic": time.monotonic(),
            "payload_summary": self._summarize_payload(payload),
        }
        send_completed = False

        try:
            # 发送请求
            data = self._codec.encode_envelope(envelope)
            await self._enqueue_send(conn, data, deadline=deadline)
            send_completed = True

            # 等待响应
            return await asyncio.wait_for(future, timeout=max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            self._pending_requests.pop(request_id, None)
            self._pending_request_metadata.pop(request_id, None)
            if not send_completed:
                await self._close_timed_out_send_connection(conn, f"请求 {method} 发送超时 ({timeout_ms}ms)")
            raise RPCError(ErrorCode.E_TIMEOUT, f"请求 {method} 超时 ({timeout_ms}ms)") from None
        except Exception as e:
            if isinstance(e, RPCError):
                raise
            raise RPCError(ErrorCode.E_UNKNOWN, str(e)) from e
        finally:
            self._pending_requests.pop(request_id, None)
            self._pending_request_metadata.pop(request_id, None)
            if not future.done():
                future.cancel()

    # ============ 内部方法 ============
    # ========= 发送循环 =========
    async def _send_loop(self) -> None:
        """后台发送循环：串行消费发送队列，统一执行连接写入。"""
        if self._send_queue is None:
            raise RuntimeError("没有消息队列")

        while True:
            try:
                conn, data, send_future, deadline = await self._send_queue.get()
            except asyncio.CancelledError:
                break

            try:
                if send_future.done():
                    continue
                if conn.is_closed:
                    raise RPCError(ErrorCode.E_PLUGIN_CRASHED, "Runner 未连接")
                if deadline is None:
                    await conn.send_frame(data)
                else:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise RPCError(ErrorCode.E_TIMEOUT, "请求在发送排队阶段超时")
                    try:
                        await asyncio.wait_for(conn.send_frame(data), timeout=remaining)
                    except asyncio.TimeoutError:
                        await self._close_timed_out_send_connection(conn, "Runner 发送帧超时，连接已关闭")
                        raise RPCError(ErrorCode.E_TIMEOUT, "请求发送帧超时，连接已关闭") from None
                if not send_future.done():
                    send_future.set_result(None)
            except asyncio.CancelledError:
                if not send_future.done():
                    send_future.set_exception(RPCError(ErrorCode.E_TIMEOUT, "服务器关闭"))
                raise
            except Exception as e:
                send_error = RPCError.from_exception(e, {ConnectionError: ErrorCode.E_PLUGIN_CRASHED})
                if not send_future.done():
                    send_future.set_exception(send_error)
            finally:
                self._send_queue.task_done()

    # ====== 发送循环方法 ======
    async def _handle_connection(self, conn: Connection) -> None:
        """处理新的 Runner 连接"""
        self._logger.debug("收到 Runner 连接")
        try:
            async with self._connection_lock:
                self.clear_handshake_state()
                success = await self._handle_handshake(conn)
                if not success:
                    await conn.close()
                    return
                self._logger.debug("Runner staged 握手成功")
                self._connection = conn
        except Exception as e:
            self._logger.error(f"握手失败: {type(e).__name__}: {e}", exc_info=True)
            await conn.close()
            return

        # 启动消息接收循环
        try:
            await self._recv_loop(conn)
        except Exception as e:
            self._logger.error(f"连接异常断开: {e}")
        finally:
            should_fail_pending_requests = False
            async with self._connection_lock:
                if self._connection is conn:
                    self._connection = None
                    should_fail_pending_requests = True
            if should_fail_pending_requests:
                self._fail_pending_requests(ErrorCode.E_PLUGIN_CRASHED, "Runner 连接已断开")
                if self._connection_lost_callback is not None:
                    self._connection_lost_callback()

    async def _handle_handshake(self, conn: Connection) -> bool:
        """处理 runner.hello 握手"""
        # 接收握手请求
        data = await asyncio.wait_for(conn.recv_frame(), timeout=30.0)
        envelope = self._codec.decode_envelope(data)
        if envelope.method != "runner.hello":
            self._logger.error(f"期望 runner.hello，收到 {envelope.method}")
            self._last_handshake_rejection_reason = "首条消息必须为 runner.hello"
            error_resp = envelope.make_error_response(
                ErrorCode.E_PROTOCOL_MISMATCH.value,
                "首条消息必须为 runner.hello",
            )
            await conn.send_frame(self._codec.encode_envelope(error_resp))
            return False

        # 解析握手 payload
        hello = HelloPayload.model_validate(envelope.payload)
        # 校验会话令牌
        if hello.session_token != self._session_token:
            self._logger.error("会话令牌不匹配")
            self._last_handshake_rejection_reason = "会话令牌无效"
            resp_payload = HelloResponsePayload(accepted=False, reason=self._last_handshake_rejection_reason)
            resp = envelope.make_response(payload=resp_payload.model_dump())
            await conn.send_frame(self._codec.encode_envelope(resp))
            return False

        # 若已有活跃连接，直接拒绝新的握手，避免后来的连接抢占当前通道。
        if self.is_connected:
            self._logger.warning("拒绝新的 Runner 连接：已有活跃连接")
            self._last_handshake_rejection_reason = "已有活跃 Runner 连接，拒绝新的握手"
            resp_payload = HelloResponsePayload(accepted=False, reason=self._last_handshake_rejection_reason)
            resp = envelope.make_response(payload=resp_payload.model_dump())
            await conn.send_frame(self._codec.encode_envelope(resp))
            return False

        # SDK 范围仅作提示，不阻止已经通过身份校验的 Runner 连接。
        if not self._check_sdk_version(hello.sdk_version):
            self._logger.warning(
                f"SDK 版本 {hello.sdk_version} 不在支持范围 [{MIN_SDK_VERSION}, {MAX_SDK_VERSION}]，已放行"
            )

        # 发送响应
        self.clear_handshake_state()
        resp_payload = HelloResponsePayload(accepted=True, host_version=self._host_version)
        resp = envelope.make_response(payload=resp_payload.model_dump())
        await conn.send_frame(self._codec.encode_envelope(resp))
        return True

    def _check_sdk_version(self, sdk_version: str) -> bool:
        """检查 SDK 版本是否在支持范围内"""
        try:
            sdk_parts = _parse_version_tuple(sdk_version)
            min_parts = _parse_version_tuple(MIN_SDK_VERSION)
            max_parts = _parse_version_tuple(MAX_SDK_VERSION)
            return min_parts <= sdk_parts <= max_parts
        except (ValueError, AttributeError):
            return False

    # ========= 接收循环 =========
    async def _recv_loop(self, conn: Connection) -> None:
        """消息接收主循环"""
        while self._running and not conn.is_closed:
            try:
                data = await conn.recv_frame()
            except (asyncio.IncompleteReadError, ConnectionError):
                self._logger.debug("Runner 连接已断开")
                break
            except Exception as e:
                self._logger.error(f"接收帧失败: {e}")
                break

            try:
                envelope = self._codec.decode_envelope(data)
            except Exception as e:
                self._logger.error(f"解码消息失败: {e}")
                continue

            # 分发消息
            if envelope.is_response():
                self._handle_response(envelope)
            elif envelope.is_request():
                # 异步处理请求（Runner 发来的能力调用）
                task = asyncio.create_task(self._handle_request(envelope, conn))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            elif envelope.is_broadcast():
                task = asyncio.create_task(self._handle_broadcast(envelope))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                self._logger.warning(f"未知的消息类型: {envelope.message_type}")
                continue

    # ====== 接收循环内部方法 ======
    def _handle_response(self, envelope: Envelope) -> None:
        """处理来自 Runner 的响应"""
        pending_future = self._pending_requests.pop(envelope.request_id, None)
        self._pending_request_metadata.pop(envelope.request_id, None)
        if pending_future is None:
            return
        if not pending_future.done():
            if envelope.error:
                pending_future.set_exception(RPCError.from_dict(envelope.error))
            else:
                pending_future.set_result(envelope)

    async def _handle_request(self, envelope: Envelope, conn: Connection) -> None:
        """处理来自 Runner 的请求（通常是能力调用 cap.*）"""
        target_method = envelope.method
        handler = self._method_handlers.get(target_method)
        if not handler:
            error_response = envelope.make_error_response(
                ErrorCode.E_METHOD_NOT_ALLOWED.value,
                f"未注册的方法: {envelope.method}",
            )
            await conn.send_frame(self._codec.encode_envelope(error_response))
            return

        try:
            response = await handler(envelope)
            await conn.send_frame(self._codec.encode_envelope(response))
        except RPCError as e:
            error_resp = envelope.make_error_response(e.code.value, e.message, e.details)
            await conn.send_frame(self._codec.encode_envelope(error_resp))
        except Exception as e:
            self._logger.error(f"处理请求 {envelope.method} 异常: {e}", exc_info=True)
            error_resp = envelope.make_error_response(ErrorCode.E_UNKNOWN.value, str(e))
            await conn.send_frame(self._codec.encode_envelope(error_resp))

    async def _handle_broadcast(self, envelope: Envelope) -> None:
        if handler := self._method_handlers.get(envelope.method):
            try:
                result = await handler(envelope)
                # 检查 handler 返回的信封是否包含错误信息
                if result.error:
                    self._logger.warning(f"事件 {envelope.method} handler 返回错误: {result.error.get('message', '')}")
            except Exception as e:
                self._logger.error(f"处理事件 {envelope.method} 异常: {e}", exc_info=True)

    def _fail_pending_requests(self, error_code: ErrorCode, message: str) -> int:
        """失败所有等待中的请求（如连接断开时）"""
        aborted_request_count = 0
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(RPCError(error_code, message))
                aborted_request_count += 1
        self._pending_requests.clear()
        self._pending_request_metadata.clear()
        return aborted_request_count

    def _fail_queued_sends(self, error_code: ErrorCode, message: str) -> int:
        if self._send_queue is None:
            return 0

        failed_count = 0
        while True:
            try:
                _conn, _data, send_future, _deadline = self._send_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            if not send_future.done():
                send_future.set_exception(RPCError(error_code, message))
                failed_count += 1
            self._send_queue.task_done()

        return failed_count

    async def _close_timed_out_send_connection(self, conn: Connection, reason: str) -> None:
        """关闭发送阶段超时的连接，防止半帧残留在流中。"""

        should_notify_lost = False
        async with self._connection_lock:
            if self._connection is conn:
                self._connection = None
                should_notify_lost = True
        with contextlib.suppress(Exception):
            await conn.close()
        if should_notify_lost:
            self._fail_pending_requests(ErrorCode.E_PLUGIN_CRASHED, reason)
            if self._connection_lost_callback is not None:
                self._connection_lost_callback()

    async def _enqueue_send(
        self,
        conn: Connection,
        data: bytes,
        *,
        deadline: Optional[float] = None,
    ) -> None:
        """通过发送队列串行发送消息，提供真实背压与发送超时预算。"""
        if conn.is_closed:
            raise RPCError(ErrorCode.E_PLUGIN_CRASHED, "Runner 未连接")

        if self._send_queue is None:
            if deadline is None:
                await conn.send_frame(data)
                return
            loop = asyncio.get_running_loop()
            await asyncio.wait_for(conn.send_frame(data), timeout=max(0.0, deadline - loop.time()))
            return

        loop = asyncio.get_running_loop()
        send_future: asyncio.Future[None] = loop.create_future()

        try:
            self._send_queue.put_nowait((conn, data, send_future, deadline))
        except asyncio.QueueFull:
            raise RPCError(ErrorCode.E_BACK_PRESSURE, "发送队列已满") from None

        if deadline is None:
            await send_future
            return

        try:
            await asyncio.wait_for(send_future, timeout=max(0.0, deadline - loop.time()))
        except BaseException:
            if not send_future.done():
                send_future.cancel()
            raise


def _parse_version_tuple(version: str) -> Tuple[int, int, int]:
    base_version = re.split(r"[-.](?:snapshot|dev|alpha|beta|rc)", version or "", flags=re.IGNORECASE)[0]
    base_version = base_version.split("+", 1)[0]
    parts = [part for part in base_version.split(".") if part != ""]
    while len(parts) < 3:
        parts.append("0")
    return (int(parts[0]), int(parts[1]), int(parts[2]))
