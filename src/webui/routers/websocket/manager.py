"""统一 WebSocket 连接管理器。"""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Set

from fastapi import WebSocket
from starlette.websockets import WebSocketState

import asyncio
import json

from src.common.logger import get_logger
from src.maisaka.monitor.planner_delta import PlannerDeltaEncoder

logger = get_logger("webui.websocket")


_SEND_QUEUE_MAXSIZE = 1024
_DROPPABLE_FRAME_DOMAINS = {"logs", "maisaka_monitor", "plugin_progress"}
_NON_DROPPABLE_EVENTS = {
    "snapshot",
    "planner.reset",
    "planner.finalized",
    "sessions.snapshot",
    "stage.snapshot",
    "subagent.history",
}
_PLUGIN_PROGRESS_TERMINAL_STAGES = {
    "completed",
    "success",
    "failed",
    "error",
    "cancelled",
    "done",
    "idle",
}


class _BoundedSendQueue(asyncio.Queue[Optional[Dict[str, Any]]]):
    """带保序可丢弃帧淘汰的出站队列，不打乱非可丢弃帧的因果顺序。"""

    def drop_oldest_droppable(self) -> bool:
        buf = self._queue  # type: ignore[attr-defined]
        if not buf:
            return False
        if _is_droppable_frame(buf[0]):
            self.get_nowait()
            self.task_done()
            return True
        for idx, item in enumerate(buf):
            if _is_droppable_frame(item):
                del buf[idx]
                self.task_done()
                return True
        return False


def _create_send_queue() -> "asyncio.Queue[Optional[Dict[str, Any]]]":
    """每条连接的出站队列有硬上限，慢客户端不能无限堆积帧。"""

    return _BoundedSendQueue(maxsize=_SEND_QUEUE_MAXSIZE)


def _is_droppable_frame(message: Optional[Dict[str, Any]]) -> bool:
    """只丢弃实时日志和过程态监控帧；响应、心跳、初始快照、重放页、重置与终态帧必须保留。"""

    if not isinstance(message, dict):
        return False
    if message.get("op") in {"response", "pong"}:
        return False
    domain = message.get("domain")
    if domain not in _DROPPABLE_FRAME_DOMAINS:
        return False
    if message.get("event") in _NON_DROPPABLE_EVENTS:
        return False
    data = message.get("data")
    if isinstance(data, dict):
        if data.get("replayed") is True:
            return False
        if domain == "plugin_progress":
            progress = data.get("progress")
            if isinstance(progress, dict) and (
                progress.get("stage") in _PLUGIN_PROGRESS_TERMINAL_STAGES
                or progress.get("error") is not None
                or progress.get("progress") == 100
            ):
                return False
    return True


@dataclass
class WebSocketConnection:
    """统一 WebSocket 连接上下文。"""

    connection_id: str
    websocket: WebSocket
    subscriptions: Set[str] = field(default_factory=set)
    chat_sessions: Dict[str, str] = field(default_factory=dict)
    send_queue: "asyncio.Queue[Optional[Dict[str, Any]]]" = field(default_factory=_create_send_queue)
    sender_task: Optional["asyncio.Task[None]"] = None
    planner_delta_encoder: PlannerDeltaEncoder = field(default_factory=PlannerDeltaEncoder)


class UnifiedWebSocketManager:
    """统一 WebSocket 连接管理器。"""

    def __init__(self) -> None:
        """初始化统一 WebSocket 连接管理器。"""
        self.connections: Dict[str, WebSocketConnection] = {}
        self._cleanup_tasks: Dict[str, "asyncio.Task[None]"] = {}

    def _build_subscription_key(self, domain: str, topic: str) -> str:
        """构建订阅索引键。

        Args:
            domain: 业务域名称。
            topic: 主题名称。

        Returns:
            str: 订阅索引键。
        """
        return f"{domain}:{topic}"

    async def _close_websocket(self, connection: WebSocketConnection) -> None:
        """显式关闭底层 WebSocket 连接。

        某些异常退出路径只会执行清理逻辑，但不会自动向客户端发送关闭帧。
        这里主动关闭底层连接，确保浏览器能够及时感知断线并触发重连。

        Args:
            connection: 目标连接上下文。
        """
        websocket = connection.websocket
        if (
            websocket.client_state == WebSocketState.DISCONNECTED
            or websocket.application_state == WebSocketState.DISCONNECTED
        ):
            return

        await websocket.close()

    async def _sender_loop(self, connection: WebSocketConnection) -> None:
        """串行发送指定连接的出站消息。

        Args:
            connection: 目标连接上下文。
        """
        try:
            while True:
                message = await connection.send_queue.get()
                if message is None:
                    return
                if message.get("domain") == "maisaka_monitor" and message.get("event") == "planner.reset":
                    connection.planner_delta_encoder = PlannerDeltaEncoder()
                # 在连接所属循环按出站顺序编码，避免跨线程广播和历史回放打乱增量基准。
                message = connection.planner_delta_encoder.encode(message)
                try:
                    text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                except (TypeError, ValueError) as exc:
                    # 普通消息序列化失败只丢弃该条；增量消息还须避免破坏后续帧的基准。
                    logger.error(
                        f"统一 WebSocket 消息序列化失败，已丢弃: connection={connection.connection_id}, error={exc}"
                    )
                    if message.get("domain") == "maisaka_monitor" and message.get("event") in {
                        "planner.progress", "planner.finalized", "planner.delta",
                    }:
                        # 增量依赖前一帧，不能跳过坏帧后继续推进基准；关闭连接让订阅从完整快照恢复。
                        raise
                    continue
                await connection.websocket.send_text(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"统一 WebSocket 发送失败: connection={connection.connection_id}, error={exc}")
            # 发送协程退出后连接已无法下行，主动关闭让浏览器立即感知并重连，而不是等心跳超时
            try:
                await self._close_websocket(connection)
            except Exception as close_exc:
                logger.debug(
                    f"发送失败后关闭统一 WebSocket 时出现异常: connection={connection.connection_id}, error={close_exc}"
                )

    async def connect(self, connection_id: str, websocket: WebSocket) -> WebSocketConnection:
        """注册一个新的物理 WebSocket 连接。

        Args:
            connection_id: 连接 ID。
            websocket: FastAPI WebSocket 对象。

        Returns:
            WebSocketConnection: 新建的连接上下文。
        """
        await websocket.accept()
        connection = WebSocketConnection(connection_id=connection_id, websocket=websocket)
        connection.sender_task = asyncio.create_task(self._sender_loop(connection))
        self.connections[connection_id] = connection
        return connection

    async def disconnect(self, connection_id: str) -> None:
        """断开并清理指定连接。

        Args:
            connection_id: 连接 ID。
        """
        connection = self.connections.pop(connection_id, None)
        if connection is None:
            return

        try:
            await self._close_websocket(connection)
        except Exception as exc:
            logger.debug(f"关闭统一 WebSocket 底层连接时出现异常: connection={connection_id}, error={exc}")

        sender_task = connection.sender_task
        if sender_task is not None and not sender_task.done():
            self._offer_nowait(connection, None)
            try:
                await sender_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug(f"等待发送协程退出时出现异常: connection={connection_id}, error={exc}")

    def get_connection(self, connection_id: str) -> Optional[WebSocketConnection]:
        """获取指定连接上下文。

        Args:
            connection_id: 连接 ID。

        Returns:
            Optional[WebSocketConnection]: 找到时返回连接上下文。
        """
        return self.connections.get(connection_id)

    def register_chat_session(self, connection_id: str, client_session_id: str, session_id: str) -> None:
        """登记连接下的逻辑聊天会话。

        Args:
            connection_id: 连接 ID。
            client_session_id: 前端会话 ID。
            session_id: 内部会话 ID。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return
        connection.chat_sessions[client_session_id] = session_id

    def unregister_chat_session(self, connection_id: str, client_session_id: str) -> None:
        """移除连接下的逻辑聊天会话登记。

        Args:
            connection_id: 连接 ID。
            client_session_id: 前端会话 ID。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return
        connection.chat_sessions.pop(client_session_id, None)

    def get_chat_session_id(self, connection_id: str, client_session_id: str) -> Optional[str]:
        """查询连接下的内部聊天会话 ID。

        Args:
            connection_id: 连接 ID。
            client_session_id: 前端会话 ID。

        Returns:
            Optional[str]: 找到时返回内部会话 ID。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return None
        return connection.chat_sessions.get(client_session_id)

    def subscribe(self, connection_id: str, domain: str, topic: str) -> None:
        """登记连接的主题订阅。

        Args:
            connection_id: 连接 ID。
            domain: 业务域名称。
            topic: 主题名称。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return
        connection.subscriptions.add(self._build_subscription_key(domain, topic))

    def unsubscribe(self, connection_id: str, domain: str, topic: str) -> None:
        """移除连接的主题订阅。

        Args:
            connection_id: 连接 ID。
            domain: 业务域名称。
            topic: 主题名称。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return
        connection.subscriptions.discard(self._build_subscription_key(domain, topic))

    def is_subscribed(self, connection_id: str, domain: str, topic: str) -> bool:
        """判断连接是否订阅了指定主题。

        Args:
            connection_id: 连接 ID。
            domain: 业务域名称。
            topic: 主题名称。

        Returns:
            bool: 已订阅时返回 ``True``。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return False
        return self._build_subscription_key(domain, topic) in connection.subscriptions

    def _schedule_cleanup(self, connection_id: str) -> None:
        """发送任务已死或客户端严重积压时，回到连接所在循环清理。"""

        if connection_id not in self.connections:
            return
        existing = self._cleanup_tasks.get(connection_id)
        if existing is not None and not existing.done():
            return
        loop = asyncio.get_running_loop()
        self._cleanup_tasks[connection_id] = loop.create_task(self.disconnect(connection_id))

    def _offer_nowait(self, connection: WebSocketConnection, message: Optional[Dict[str, Any]]) -> None:
        """非阻塞入队。队列满时丢掉最旧的日志/监控帧；重要帧塞不进去就断开慢客户端。"""

        sender_task = connection.sender_task
        if message is not None and (sender_task is None or sender_task.done()):
            self._schedule_cleanup(connection.connection_id)
            return

        queue = connection.send_queue
        while True:
            try:
                queue.put_nowait(message)
                return
            except asyncio.QueueFull:
                if message is None:
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    continue
                if isinstance(queue, _BoundedSendQueue):
                    if queue.drop_oldest_droppable():
                        continue
                    if _is_droppable_frame(message):
                        return
                    self._schedule_cleanup(connection.connection_id)
                    return
                try:
                    oldest = queue.get_nowait()
                except asyncio.QueueEmpty:
                    self._schedule_cleanup(connection.connection_id)
                    return
                if _is_droppable_frame(oldest):
                    continue
                try:
                    queue.put_nowait(oldest)
                except asyncio.QueueFull:
                    pass
                self._schedule_cleanup(connection.connection_id)
                return

    async def enqueue(self, connection_id: str, message: Dict[str, Any]) -> None:
        """向指定连接的发送队列压入消息。

        Args:
            connection_id: 连接 ID。
            message: 待发送的消息。
        """
        connection = self.connections.get(connection_id)
        if connection is None:
            return

        sender_task = connection.sender_task
        if sender_task is None or sender_task.done():
            await self.disconnect(connection_id)
            return

        target_loop = sender_task.get_loop()
        if target_loop.is_closed() or not target_loop.is_running():
            await self.disconnect(connection_id)
            return

        current_loop = asyncio.get_running_loop()
        if target_loop is current_loop:
            self._offer_nowait(connection, message)
            return

        # 跨线程只投递非阻塞入队函数，不为每一帧创建 coroutine。
        try:
            target_loop.call_soon_threadsafe(self._offer_nowait, connection, message)
        except RuntimeError as exc:
            logger.debug(f"统一 WebSocket 跨线程投递失败: connection={connection_id}, error={exc}")

    async def send_response(
        self,
        connection_id: str,
        request_id: Optional[str],
        ok: bool,
        data: Optional[Dict[str, Any]] = None,
        error: Optional[Dict[str, Any]] = None,
    ) -> None:
        """发送统一响应消息。

        Args:
            connection_id: 连接 ID。
            request_id: 请求 ID。
            ok: 请求是否成功。
            data: 成功响应数据。
            error: 失败响应数据。
        """
        response_message: Dict[str, Any] = {
            "op": "response",
            "id": request_id,
            "ok": ok,
        }
        if data is not None:
            response_message["data"] = data
        if error is not None:
            response_message["error"] = error
        await self.enqueue(connection_id, response_message)

    async def send_event(
        self,
        connection_id: str,
        domain: str,
        event: str,
        data: Dict[str, Any],
        session: Optional[str] = None,
        topic: Optional[str] = None,
    ) -> None:
        """发送统一事件消息。

        Args:
            connection_id: 连接 ID。
            domain: 业务域名称。
            event: 事件名称。
            data: 事件数据。
            session: 可选的逻辑会话 ID。
            topic: 可选的主题名称。
        """
        event_message: Dict[str, Any] = {
            "op": "event",
            "domain": domain,
            "event": event,
            "data": data,
        }
        if session is not None:
            event_message["session"] = session
        if topic is not None:
            event_message["topic"] = topic
        await self.enqueue(connection_id, event_message)

    async def send_pong(self, connection_id: str, timestamp: float) -> None:
        """发送心跳响应。

        Args:
            connection_id: 连接 ID。
            timestamp: 当前时间戳。
        """
        await self.enqueue(
            connection_id,
            {
                "op": "pong",
                "ts": timestamp,
            },
        )

    async def broadcast_to_topic(self, domain: str, topic: str, event: str, data: Dict[str, Any]) -> None:
        """向订阅指定主题的全部连接广播事件。

        Args:
            domain: 业务域名称。
            topic: 主题名称。
            event: 事件名称。
            data: 事件数据。
        """
        subscription_key = self._build_subscription_key(domain, topic)
        for connection in list(self.connections.values()):
            if subscription_key in connection.subscriptions:
                await self.send_event(
                    connection.connection_id,
                    domain=domain,
                    event=event,
                    data=data,
                    topic=topic,
                )


websocket_manager = UnifiedWebSocketManager()
