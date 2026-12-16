"""RPC 共享发送队列辅助模块：提供写隔离、队列背压与排队/写帧超时区分。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Optional

import asyncio

from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugin_runtime.transport.base import Connection, ConnectionClosed


@dataclass
class QueuedSendItem:
    """发送队列中的待发送帧及其发送状态。"""

    connection: Connection
    data: bytes
    future: asyncio.Future[None]
    deadline: Optional[float] = None
    started: bool = False


def consume_future_exception(completed: asyncio.Future[object]) -> None:
    """消费已完成 Future 上的异常，避免取消等待后出现未检索异常告警。"""
    if completed.done() and not completed.cancelled():
        completed.exception()


def fail_queued_sends(
    send_queue: Optional[asyncio.Queue[QueuedSendItem]],
    error_code: ErrorCode,
    message: str,
) -> int:
    """清空并失败发送队列中尚在等待的所有发送请求。"""
    if send_queue is None:
        return 0

    failed_count = 0
    while True:
        try:
            item = send_queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        if not item.future.done():
            item.future.set_exception(RPCError(error_code, message))
            failed_count += 1
        send_queue.task_done()

    return failed_count


async def run_send_loop(
    send_queue: asyncio.Queue[QueuedSendItem],
    *,
    disconnected_code: ErrorCode,
    disconnected_message: str,
    cancel_error_code: ErrorCode,
    cancel_message: str,
    frame_timeout_reason: str,
    on_frame_timeout: Callable[[Connection, str], Awaitable[None]],
    connection_error_code: ErrorCode,
) -> None:
    """后台串行发送循环，统一执行连接写帧并处理写帧超时。"""
    while True:
        try:
            item = await send_queue.get()
        except asyncio.CancelledError:
            break

        try:
            if item.future.done():
                continue
            if item.connection.is_closed:
                raise RPCError(disconnected_code, disconnected_message)
            if item.deadline is None:
                item.started = True
                await item.connection.send_frame(item.data)
            else:
                remaining = item.deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise RPCError(ErrorCode.E_TIMEOUT, "请求在发送排队阶段超时")
                item.started = True
                try:
                    await asyncio.wait_for(item.connection.send_frame(item.data), timeout=remaining)
                except asyncio.TimeoutError:
                    await on_frame_timeout(item.connection, frame_timeout_reason)
                    raise RPCError(ErrorCode.E_TIMEOUT, "请求发送帧超时，连接已关闭") from None
            if not item.future.done():
                item.future.set_result(None)
        except asyncio.CancelledError:
            if not item.future.done():
                item.future.set_exception(RPCError(cancel_error_code, cancel_message))
            raise
        except Exception as exc:
            send_error = RPCError.from_exception(
                exc,
                {ConnectionError: connection_error_code, ConnectionClosed: connection_error_code},
            )
            if not item.future.done():
                item.future.set_exception(send_error)
        finally:
            send_queue.task_done()


async def enqueue_send(
    send_queue: Optional[asyncio.Queue[QueuedSendItem]],
    conn: Connection,
    data: bytes,
    *,
    deadline: Optional[float] = None,
    disconnected_code: ErrorCode,
    disconnected_message: str,
    on_direct_frame_timeout: Callable[[Connection, str], Awaitable[None]],
    direct_timeout_reason: str,
    direct_cancel_reason: str,
) -> None:
    """将帧写入发送队列或直接发送，确保排队超时不关闭底层共享连接。"""
    if conn.is_closed:
        raise RPCError(disconnected_code, disconnected_message)

    if send_queue is None:
        if deadline is None:
            await conn.send_frame(data)
            return
        loop = asyncio.get_running_loop()
        remaining = max(0.0, deadline - loop.time())
        try:
            await asyncio.wait_for(conn.send_frame(data), timeout=remaining)
        except asyncio.TimeoutError:
            await on_direct_frame_timeout(conn, direct_timeout_reason)
            raise RPCError(ErrorCode.E_TIMEOUT, "请求发送帧超时，连接已关闭") from None
        except asyncio.CancelledError:
            try:
                await asyncio.shield(on_direct_frame_timeout(conn, direct_cancel_reason))
            except asyncio.CancelledError:
                pass
            raise
        return

    loop = asyncio.get_running_loop()
    send_future: asyncio.Future[None] = loop.create_future()
    item = QueuedSendItem(connection=conn, data=data, future=send_future, deadline=deadline)

    try:
        send_queue.put_nowait(item)
    except asyncio.QueueFull:
        raise RPCError(ErrorCode.E_BACK_PRESSURE, "发送队列已满") from None

    if deadline is None:
        try:
            await asyncio.shield(send_future)
        except asyncio.CancelledError:
            if not item.started and not send_future.done():
                send_future.cancel()
            elif not send_future.done():
                send_future.add_done_callback(consume_future_exception)
            raise
        return

    try:
        await asyncio.wait_for(asyncio.shield(send_future), timeout=max(0.0, deadline - loop.time()))
    except asyncio.TimeoutError:
        if not item.started:
            # 尚未进入底层写帧阶段，仅放弃当前排队项，保持共享连接继续可用
            if not send_future.done():
                send_future.cancel()
            raise RPCError(ErrorCode.E_TIMEOUT, "请求在发送排队阶段超时") from None
        # 已开始向共享流写入帧数据，必须等待写循环完成超时裁决（必要时关闭受损连接）
        await send_future
    except asyncio.CancelledError:
        if not item.started and not send_future.done():
            send_future.cancel()
        elif not send_future.done():
            send_future.add_done_callback(consume_future_exception)
        raise
