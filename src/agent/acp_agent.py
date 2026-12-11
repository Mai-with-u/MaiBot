"""独立 ACP Agent：按聊天流隔离外部会话、支持并发调度、原生 Plan 追踪与单轮超时保护。"""

from collections import OrderedDict
from contextlib import AsyncExitStack, suppress
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple, Union
from uuid import uuid4

import asyncio
import base64
import hashlib
import json
import os
import time

from src.common.async_work import run_sync_work
from src.common.data_models.message_component_data_model import ImageComponent
from src.common.json_storage import read_json, write_json
from src.common.logger import get_logger
from src.files.provider import FileToolProvider
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextImagePart,
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextTextPart,
    FunctionCallOutputItem,
    ProviderActivityItem,
    ReasoningItem,
    ReasoningRepresentation,
    RoleType,
    SystemMessageItem,
    UserMessageItem,
)

from .acp import (
    ACPConnection,
    ACPRequestError,
    build_mcp_server_mount,
    desktop_manifest,
    resolve_resume_method,
    session_cwd,
)
from .policy import (
    MUTATION_TOOL_KINDS,
    READ_TOOL_KINDS,
    ChangedPaths,
    PermissionDecision,
    auto_allow_decision,
    evaluate_permission_policy,
    extract_changed_paths,
    has_exec_evidence,
    has_write_or_exec_evidence,
    merge_changed_paths,
    pick_permission_option,
    resolve_tool_kind,
    select_permission_option,
)
from .history import AgentHistory
from .mcp_server import ToolMCPServer
from .tracker import (
    DIRECT_SCOPE_KEY,
    SHARED_SCOPE_KEY,
    AgentTaskTracker,
    ScopeActivityState,
    resolve_record_scope,
)

if TYPE_CHECKING:
    from .service import AgentService

logger = get_logger("agent.acp")

_LEGACY_PENDING_KEY = "__legacy__"
_MAX_PERSISTED_TOOL_OUTPUT_BYTES = 16384
_ACP_METHOD_NOT_FOUND_CODE = -32601
_REAL_ACP_CONNECTION = ACPConnection
_MAX_SECURITY_EVIDENCE_IDS = 8192

# 仅真正代表任务推进的 ACP sessionUpdate 才会重置无进展静音看门狗；元数据与未知事件不重置。
ACP_PROMPT_ACTIVITY_UPDATES = frozenset(
    {
        "agent_message",
        "agent_message_chunk",
        "agent_thought",
        "agent_thought_chunk",
        "tool_call",
        "tool_call_update",
        "tool_call_content_chunk",
        "terminal_output_chunk",
        "terminal_update",
        "plan",
        "plan_update",
        "plan_removed",
        "compaction_update",
        "compaction_summary_chunk",
    }
)


def _preview_large_value(value: Any, *, char_budget: int, depth: int = 0) -> Any:
    """在序列化前先对超大文本和深层容器做轻量截断，避免巨型工具输出耗尽序列化内存与 CPU。"""
    if depth >= 6:
        return "[nested]"
    if isinstance(value, str):
        if len(value) <= char_budget:
            return value
        return value[:char_budget] + f"... [truncated {len(value) - char_budget} chars]"
    if isinstance(value, list):
        max_items = 64
        child_budget = max(512, char_budget // max(1, min(len(value), 4)))
        head = [_preview_large_value(item, char_budget=child_budget, depth=depth + 1) for item in value[:max_items]]
        if len(value) > max_items:
            head.append(f"... [truncated {len(value) - max_items} items]")
        return head
    if isinstance(value, dict):
        max_keys = 64
        out: Dict[str, Any] = {}
        items = list(value.items())
        child_budget = max(512, char_budget // max(1, min(len(items), 4)))
        for k, v in items[:max_keys]:
            out[str(k)] = _preview_large_value(v, char_budget=child_budget, depth=depth + 1)
        if len(items) > max_keys:
            out["__truncated_keys__"] = len(items) - max_keys
        return out
    return value


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8", errors="replace")
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _bound_tool_output(raw_value: Any, *, max_bytes: int = _MAX_PERSISTED_TOOL_OUTPUT_BYTES) -> str:
    """按 UTF-8 字节预算限制落盘的工具结果长度（含截断提示与孤立代理字符容错），防止多字节字符或超大对象撑爆历史。"""
    budget = max(64, max_bytes)
    preview = _preview_large_value(raw_value, char_budget=budget)
    serialized = json.dumps(preview, ensure_ascii=False)
    encoded = serialized.encode("utf-8", errors="replace")
    if len(encoded) <= budget:
        return encoded.decode("utf-8", errors="replace")
    omitted_bytes = len(encoded) - budget
    suffix = f"... [truncated {omitted_bytes} bytes]"
    suffix_bytes = len(suffix.encode("utf-8"))
    head_budget = max(0, budget - suffix_bytes)
    prefix = _truncate_utf8_bytes(serialized, head_budget)
    return prefix + suffix


_resolve_record_scope = resolve_record_scope


def select_next_runnable_batch(
    inbox: Sequence[Dict[str, Any]],
    *,
    busy_scopes: Set[str],
    scope_resolver: Callable[[str], str],
    uses_per_chat: Optional[bool] = None,
) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    """选择首个非忙碌会话的连续同 (scope_key, reply_to) 待办批次，避免 WebUI 直连与 IM 传话混批。"""
    start_index: Optional[int] = None
    selected_scope = ""
    selected_origin = ""
    for index, record in enumerate(inbox):
        origin = str(record.get("reply_to", ""))
        scope_key = _resolve_record_scope(record, scope_resolver, uses_per_chat=uses_per_chat)
        if scope_key in busy_scopes:
            continue
        start_index = index
        selected_scope = scope_key
        selected_origin = origin
        break
    if start_index is None:
        return None
    batch: List[Dict[str, Any]] = []
    for record in inbox[start_index:]:
        rec_scope = _resolve_record_scope(record, scope_resolver, uses_per_chat=uses_per_chat)
        if rec_scope != selected_scope or str(record.get("reply_to", "")) != selected_origin:
            break
        batch.append(record)
    return selected_scope, batch


class AgentTurnError(RuntimeError):
    """已结束的单轮失败，保留原始错误及可信传话来源用于回报。"""

    def __init__(self, message: str, batch: Sequence[Dict[str, Any]], *, scope_key: str = "") -> None:
        super().__init__(message)
        self.scope_key = scope_key
        self.reply_targets: Dict[str, List[str]] = {}
        for record in batch:
            if record.get("reply_to"):
                self.reply_targets.setdefault(record["reply_to"], []).append(record["id"])


class AgentCapacityDeferredError(RuntimeError):
    """远端 ACP 会话名额因并发占用暂时满额；任务保持在队内等待释放，不暂停全局队列。"""


class AcpAgent:
    backend = "acp"

    def __init__(self, service: "AgentService") -> None:
        self.service = service
        self.history = AgentHistory(service.root)
        self.tracker = AgentTaskTracker()
        self.inbox: List[Dict[str, Any]] = []
        self.pending_turns: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self.backend_state: Dict[str, Any] = {}
        self._backends: Dict[str, Any] = {}
        self.config = service.config.model_copy(deep=True)
        self.connection: Optional[ACPConnection] = None
        self.mcp: Optional[ToolMCPServer] = None
        self._mount: Optional[Dict[str, Any]] = None
        self._remote_cwd: str = ""
        self.capabilities: Dict[str, Any] = {}
        self._connected_session_id: Optional[str] = None
        self._open_sessions: OrderedDict[str, str] = OrderedDict()
        self._session_to_scope: Dict[str, str] = {}
        self._active_scopes: Set[str] = set()
        self._replaying_sessions: Dict[str, str] = {}
        self._abandoned_sessions: Set[str] = set()
        self._unclosed_remote_sessions: Set[str] = set()
        self._pending_open_slots: Set[str] = set()
        self._pending_open_cleanup_tasks: Set[asyncio.Task[None]] = set()
        self._reaping_saved_sids: Dict[str, asyncio.Task[None]] = {}
        self._scope_turn_tokens: Dict[str, str] = {}
        self._last_scope_turn_tokens: Dict[str, str] = {}
        self._scope_turn_seq: Dict[str, int] = {}
        self._prompt_active_tokens: Dict[str, str] = {}
        self._turn_approval_notified: Set[str] = set()
        self._cancelling_turn_tokens: Set[str] = set()
        self._turn_cancel_tasks: Dict[str, asyncio.Task[bool]] = {}
        self._turn_cancel_results: OrderedDict[str, Tuple[bool, bool]] = OrderedDict()
        self._turn_claimed_task_ids: OrderedDict[str, Set[str]] = OrderedDict()
        self._recycling_task: Optional[asyncio.Task[None]] = None
        self._recycle_pending: bool = False
        self._scope_activity_events: Dict[str, asyncio.Event] = {}
        self._tracked_tool_calls: Dict[str, OrderedDict[str, Dict[str, Any]]] = {}
        self._session_write_exec_calls: Dict[str, Set[str]] = {}
        self._session_exec_calls: Dict[str, Set[str]] = {}
        self._session_evicted_path_calls: Dict[str, Set[str]] = {}
        self._session_security_evicted: Set[str] = set()
        self._raw_session_mode_meta: Dict[str, Dict[str, Any]] = {}
        self._mode_rev_counter: int = 0
        self._scope_channel_revs: Dict[str, Dict[Tuple[str, str], int]] = {}
        self._scope_channel_wire_seqs: Dict[str, Dict[Tuple[str, str], int]] = {}
        self._scope_channel_direct_revs: Dict[str, Dict[Tuple[str, str], int]] = {}
        self._inflight_save_task: Optional[asyncio.Task[None]] = None
        self._save_write_seq: int = 0
        self._permission_waiters: Dict[
            str, Tuple[str, asyncio.Future[Tuple[PermissionDecision, str]], List[Dict[str, Any]]]
        ] = {}

    @property
    def uses_per_chat_sessions(self) -> bool:
        return self.config.connection != "dsh_desktop" and self.config.session_scope == "per_chat"

    @property
    def effective_session_scope(self) -> str:
        return "per_chat" if self.uses_per_chat_sessions else "shared"

    @property
    def effective_max_concurrent_turns(self) -> int:
        if not self.uses_per_chat_sessions:
            return 1
        # 每个并发聊天回合都需要独占一个外部会话，并发上限不能超过最大驻留会话数。
        return min(max(1, self.config.max_concurrent_turns), max(1, self.config.max_chat_sessions))

    @property
    def has_legacy_shared_session(self) -> bool:
        """是否存在升级前遗留的顶层共享 session_id，且当前默认运行于 per_chat 隔离模式。"""
        if not self.uses_per_chat_sessions:
            return False
        legacy_sid = self.backend_state.get("session_id")
        return isinstance(legacy_sid, str) and bool(legacy_sid.strip())

    def register_scope_turn(self, scope_key: str, turn_token: str) -> None:
        """同步登记指定会话的当前回合令牌与单调回合序号。"""
        if self._scope_turn_tokens.get(scope_key) != turn_token:
            self._scope_turn_seq[scope_key] = self._scope_turn_seq.get(scope_key, 0) + 1
        self._scope_turn_tokens[scope_key] = turn_token
        self._last_scope_turn_tokens[scope_key] = turn_token

    def clear_scope_turn(self, scope_key: str, turn_token: Optional[str]) -> None:
        """清理已完成或启动前被取消回合的活跃令牌与取消标记。"""
        if turn_token is None:
            return
        self._cancelling_turn_tokens.discard(turn_token)
        self._turn_approval_notified.discard(turn_token)
        if self._prompt_active_tokens.get(scope_key) == turn_token:
            self._prompt_active_tokens.pop(scope_key, None)
        if self._scope_turn_tokens.get(scope_key) == turn_token:
            self._scope_turn_tokens.pop(scope_key, None)

    def current_turn_token(self, scope_key: str) -> Optional[str]:
        return self._scope_turn_tokens.get(scope_key)

    def last_turn_token(self, scope_key: str) -> Optional[str]:
        return self._last_scope_turn_tokens.get(scope_key)

    def mark_scope_cancelling(self, scope_key: str) -> None:
        """按回合令牌同步标记指定会话进入取消态，不影响同会话后续新回合的审批能力。"""
        token = self._scope_turn_tokens.get(scope_key)
        if token is not None:
            self._cancelling_turn_tokens.add(token)
        self._cancel_scope_permissions(scope_key)

    def _clear_session_tool_state(self, session_id: Optional[str] = None) -> None:
        if session_id is None:
            self._tracked_tool_calls.clear()
            self._session_write_exec_calls.clear()
            self._session_exec_calls.clear()
            self._session_evicted_path_calls.clear()
            self._session_security_evicted.clear()
            return
        self._tracked_tool_calls.pop(session_id, None)
        self._session_write_exec_calls.pop(session_id, None)
        self._session_exec_calls.pop(session_id, None)
        self._session_evicted_path_calls.pop(session_id, None)
        self._session_security_evicted.discard(session_id)

    def _record_turn_cancel_result(
        self,
        turn_token: Optional[str],
        acknowledged: bool,
        *,
        session_detached: bool = False,
    ) -> None:
        if not turn_token:
            return
        self._turn_cancel_results[turn_token] = (acknowledged, session_detached)
        self._turn_cancel_results.move_to_end(turn_token)
        while len(self._turn_cancel_results) > 64:
            self._turn_cancel_results.popitem(last=False)

    def read_turn_cancel_outcome(self, turn_token: Optional[str]) -> Tuple[bool, bool]:
        """幂等读取指定回合的取消结果 (acknowledged, session_detached)，供多个并发取消方共享。"""
        if not turn_token:
            return True, False
        return self._turn_cancel_results.get(turn_token, (True, False))

    def _record_turn_claimed_tasks(self, turn_token: str, task_ids: Sequence[str]) -> None:
        self._turn_claimed_task_ids[turn_token] = {tid for tid in task_ids if isinstance(tid, str) and tid}
        self._turn_claimed_task_ids.move_to_end(turn_token)
        while len(self._turn_claimed_task_ids) > 64:
            self._turn_claimed_task_ids.popitem(last=False)

    def turn_claimed_task_ids(self, turn_token: Optional[str]) -> Set[str]:
        if not turn_token:
            return set()
        return set(self._turn_claimed_task_ids.get(turn_token, ()))

    @property
    def state(self) -> ScopeActivityState:
        return self.tracker.aggregate_state()

    @property
    def pending(self) -> Optional[Dict[str, Any]]:
        if not self.pending_turns:
            return None
        return next(iter(self.pending_turns.values()))

    @property
    def external_session_id(self) -> Optional[str]:
        if self._connected_session_id:
            return self._connected_session_id
        session_id = self.backend_state.get("session_id")
        return session_id if isinstance(session_id, str) and session_id else None

    def scope_key_for(self, reply_to: str) -> str:
        if not self.uses_per_chat_sessions:
            return SHARED_SCOPE_KEY
        return reply_to if reply_to else DIRECT_SCOPE_KEY

    def chat_id_for_scope(self, scope_key: str) -> str:
        if scope_key in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY, _LEGACY_PENDING_KEY}:
            return ""
        return scope_key

    async def load(self) -> None:
        await asyncio.to_thread(self.history.load)
        path = self.history.root / "state.json"
        if await asyncio.to_thread(path.exists):
            state = await asyncio.to_thread(read_json, path)
            self.inbox, self._backends = state["inbox"], state["backends"]
            if self.state_key in self._backends:
                current = self._backends[self.state_key]
                self.backend_state = current["backend_state"]
                raw_pending_turns = current.get("pending_turns")
                if isinstance(raw_pending_turns, dict):
                    self.pending_turns = {
                        str(key): dict(value) for key, value in raw_pending_turns.items() if isinstance(value, dict)
                    }
                legacy_pending = current.get("pending")
                if isinstance(legacy_pending, dict) and not self.pending_turns:
                    self.pending_turns[_LEGACY_PENDING_KEY] = dict(legacy_pending)
        self.tracker.restore_state(
            self.inbox,
            self.backend_state,
            self.scope_key_for,
            uses_per_chat=self.uses_per_chat_sessions,
        )
        if self.has_legacy_shared_session:
            logger.warning(
                "检测到升级前的旧版全局共享 ACP 会话，当前默认使用按聊天流独立会话（per_chat），"
                "各聊天将建立独立会话；如需继续沿用旧共享会话，请将配置 agent.session_scope 改为 shared。"
            )

    async def save(self) -> None:
        async with self._lock:
            # 若上一次写盘被取消但后台写线程仍在落盘，先等待其完成后再写入当前快照，杜绝旧写线程反超覆盖回滚结果。
            if self._inflight_save_task is not None and not self._inflight_save_task.done():
                with suppress(Exception):
                    await asyncio.shield(self._inflight_save_task)
            self._backends[self.state_key] = {
                "pending": deepcopy(self.pending),
                "pending_turns": deepcopy(self.pending_turns),
                "backend_state": deepcopy(self.backend_state),
            }
            state = {"inbox": deepcopy(self.inbox), "backends": deepcopy(self._backends)}
            self._save_write_seq += 1
            write_task: asyncio.Task[None] = asyncio.create_task(
                run_sync_work(write_json, self.history.root / "state.json", state),
                name="agent.acp.save_write",
            )
            self._inflight_save_task = write_task
            try:
                await asyncio.shield(write_task)
            finally:
                if self._inflight_save_task is write_task and write_task.done():
                    self._inflight_save_task = None

    async def _save_rollback_best_effort(self, *, retries: int = 1) -> bool:
        """在回滚或策略弃用路径中将最新内存状态落盘：用独立任务抵御重复取消，并在临时写盘失败时自动重试。"""
        last_exc: Optional[BaseException] = None
        for attempt in range(max(1, retries + 1)):
            save_task: asyncio.Task[None] = asyncio.create_task(self.save(), name="agent.acp.rollback_save")
            while not save_task.done():
                try:
                    await asyncio.shield(save_task)
                except asyncio.CancelledError:
                    continue
                except BaseException as exc:
                    last_exc = exc
                    break
            if save_task.done() and not save_task.cancelled():
                task_exc = save_task.exception()
                if task_exc is None:
                    return True
                last_exc = task_exc
            if attempt >= retries:
                break
        if last_exc is not None:
            logger.warning("ACP 回滚写盘失败: %s", last_exc)
        return False

    async def enqueue(
        self,
        text: str,
        images: Sequence[ImageComponent] = (),
        *,
        kind: Literal["user", "system"] = "user",
        reply_to: str = "",
        scope_key: str = "",
    ) -> str:
        builder = ContextItemBuilder().add_text_content(text)
        for image in images:
            # 接口中的图片已校验、存入工作区；上下文直接带实际图像。
            from io import BytesIO
            from PIL import Image

            def image_format(data: bytes) -> str:
                with Image.open(BytesIO(data)) as decoded:
                    fmt = decoded.format
                    if not isinstance(fmt, str) or not fmt:
                        raise ValueError("无法识别图片格式")
                    return fmt.lower()

            fmt = await asyncio.to_thread(image_format, image.binary_data)
            builder.add_image_content(fmt, base64.b64encode(image.binary_data).decode())
        cleaned_scope = scope_key.strip()
        resolved_scope = (
            cleaned_scope if (cleaned_scope and self.uses_per_chat_sessions) else self.scope_key_for(reply_to)
        )
        record = await self.record(kind, [builder.build()], scope_key=resolved_scope, chat_id=reply_to)
        if reply_to:
            record["reply_to"] = reply_to
        self.inbox.append(record)
        self.tracker.register_queued(record["id"], resolved_scope, reply_to, text)
        await self.save()
        if kind == "user":
            await self.service.resume_after_error()
        self.service._wake.set()
        return record["id"]

    async def record(
        self,
        kind: str,
        items: Sequence[ContextItem],
        *,
        scope_key: str = "",
        chat_id: str = "",
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": uuid4().hex,
            "time": datetime.now().astimezone().isoformat(),
            "kind": kind,
            "items": await asyncio.to_thread(self.history.pack, items),
        }
        if scope_key:
            payload["scope_key"] = scope_key
        if chat_id:
            payload["chat_id"] = chat_id
        return payload

    @property
    def desktop_manifest(self) -> Path:
        return desktop_manifest(self.config)

    @property
    def state_key(self) -> str:
        # 每个 Desktop 桥接文件对应独立 Host，测试实例和正式实例不能共用会话 ID。
        return (
            "acp_desktop:" + os.path.normcase(str(self.desktop_manifest))
            if self.config.connection == "dsh_desktop"
            else self.backend
        )

    def _session_record(self, scope_key: str) -> Dict[str, Any]:
        if scope_key == SHARED_SCOPE_KEY:
            return self.backend_state
        sessions = self.backend_state.setdefault("sessions", {})
        return sessions.setdefault(scope_key, {})

    async def _recycle_transport_locked(self) -> None:
        """在持有 _connect_lock 时通过屏蔽清理任务回收底层连接：关闭完全结束前不释放所有权与容量记录。"""
        if self._recycling_task is not None:
            await asyncio.shield(self._recycling_task)
            return
        connection, mcp = self.connection, self.mcp
        self._cancel_all_permissions()
        for sid in list(self._open_sessions.values()):
            self._abandoned_sessions.add(sid)
            self._unclosed_remote_sessions.add(sid)
        self._open_sessions.clear()
        self._session_to_scope.clear()
        self._replaying_sessions.clear()
        self._scope_channel_wire_seqs.clear()
        self._raw_session_mode_meta.clear()
        self._scope_channel_revs.clear()
        self._scope_channel_direct_revs.clear()
        self._clear_session_tool_state()
        self._connected_session_id = None
        self._mount = None
        if connection is None and mcp is None:
            self._recycle_pending = False
            self._abandoned_sessions.clear()
            self._unclosed_remote_sessions.clear()
            self._pending_open_slots.clear()
            self._reaping_saved_sids.clear()
            return

        self._recycle_pending = True

        async def _finish_recycle() -> None:
            close_error: Optional[Exception] = None
            mcp_closed = mcp is None
            conn_closed = connection is None
            try:
                if mcp is not None:
                    try:
                        await mcp.close()
                        mcp_closed = True
                        if self.mcp is mcp:
                            self.mcp = None
                    except Exception as exc:
                        close_error = exc
                        logger.warning("关闭旧 ACP MCP 服务时出现异常", exc_info=True)
                if connection is not None:
                    try:
                        await connection.close(1)
                    except Exception as exc:
                        close_error = exc
                        logger.warning("关闭旧 ACP 底层连接时出现异常", exc_info=True)
                    else:
                        proc = getattr(connection, "process", None)
                        if proc is not None and proc.returncode is None:
                            close_error = RuntimeError("ACP 旧进程退出未确认，暂不释放连接")
                            logger.warning("%s", close_error)
                        else:
                            conn_closed = True
                if conn_closed and mcp_closed:
                    # 仅在旧进程已确认退出且 MCP 真正关闭后才释放连接所有权与旧容量记录。
                    if self.connection is connection:
                        self.connection = None
                    if self.mcp is mcp:
                        self.mcp = None
                    self._recycle_pending = False
                    self._abandoned_sessions.clear()
                    self._unclosed_remote_sessions.clear()
                    self._pending_open_slots.clear()
                    self._reaping_saved_sids.clear()
                elif close_error is not None:
                    raise close_error
            finally:
                if self._recycling_task is asyncio.current_task():
                    self._recycling_task = None
                self.service._wake.set()

        recycle_task = asyncio.create_task(_finish_recycle(), name="agent.acp.recycle")
        self._recycling_task = recycle_task
        await asyncio.shield(recycle_task)

    def _make_permission_delivery_failure_handler(
        self,
        connection: Any,
        params: Dict[str, Any],
    ) -> Callable[[str], Awaitable[None]]:
        """在收到权限请求当下同步捕获 (connection, session_id, scope_key, turn_token, turn_seq)，防止陈旧回调误伤新回合。"""
        session_id = str(params.get("sessionId") or "").strip()
        captured_scope = self._session_to_scope.get(session_id) if session_id else None
        captured_token = self._scope_turn_tokens.get(captured_scope) if captured_scope is not None else None
        captured_turn_seq = self._scope_turn_seq.get(captured_scope, 0) if captured_scope is not None else 0

        async def _on_failure(reason: str) -> None:
            await self._handle_permission_delivery_failed(
                session_id,
                reason,
                expected_connection=connection,
                expected_scope=captured_scope,
                expected_turn_token=captured_token,
                expected_turn_seq=captured_turn_seq,
                strict_turn_match=True,
            )

        return _on_failure

    async def _handle_permission_delivery_failed(
        self,
        session_id: str,
        reason: str,
        *,
        expected_connection: Any = None,
        expected_scope: Optional[str] = None,
        expected_turn_token: Optional[str] = None,
        expected_turn_seq: Optional[int] = None,
        strict_turn_match: bool = False,
    ) -> None:
        """审批回执因写锁长时间竞争无法送达时，按捕获的连接/作用域/回合序号精确处置，不误伤新回合或已收尾回合。"""
        if expected_connection is not None and self.connection is not expected_connection:
            return
        if not session_id:
            return
        scope_key = self._session_to_scope.get(session_id)
        if scope_key is None:
            return
        if expected_scope is not None and scope_key != expected_scope:
            return
        if self._open_sessions.get(scope_key) != session_id:
            return

        if strict_turn_match:
            if expected_turn_seq is not None and self._scope_turn_seq.get(scope_key, 0) != expected_turn_seq:
                # 捕获之后该作用域已开启后续新回合（无论进行中还是已完成），忽略更早的陈旧失败回调。
                logger.debug(
                    "忽略陈旧审批投递失败回调（会话已进入新回合）: scope=%s session=%s expected_seq=%s current_seq=%s",
                    scope_key,
                    session_id,
                    expected_turn_seq,
                    self._scope_turn_seq.get(scope_key, 0),
                )
                return

        prompt_token = self._prompt_active_tokens.get(scope_key)
        current_turn_token = self._scope_turn_tokens.get(scope_key)
        turn_task = self.service._active_turns.get(scope_key)
        already_cancelling = (
            scope_key in self.service._cancelled_scopes
            or (prompt_token is not None and prompt_token in self._cancelling_turn_tokens)
            or (current_turn_token is not None and current_turn_token in self._cancelling_turn_tokens)
            or (expected_turn_token is not None and expected_turn_token in self._cancelling_turn_tokens)
        )
        if already_cancelling and turn_task is not None and not turn_task.done():
            logger.warning(
                "ACP 审批回执未能送达，受影响回合已在取消收尾中，跳过重复 cancel(): scope=%s session=%s reason=%s",
                scope_key,
                session_id,
                reason,
            )
            self.mark_scope_cancelling(scope_key)
            self.service._cancelled_scopes.add(scope_key)
            return
        # 仅当对应 ACP session/prompt 仍在远端执行中时才取消回合；
        # 若已收到 end_turn 正在落盘或仅剩 history.flush() 收尾，绝不 cancel() 破坏已完成结果，改走摘除 SID。
        prompt_in_flight = (
            prompt_token is not None
            and turn_task is not None
            and not turn_task.done()
            and (not strict_turn_match or expected_turn_token is None or prompt_token == expected_turn_token)
        )
        if prompt_in_flight and turn_task is not None:
            logger.warning(
                "ACP 审批回执未能送达，主动中止受影响会话回合: scope=%s session=%s reason=%s",
                scope_key,
                session_id,
                reason,
            )
            self.mark_scope_cancelling(scope_key)
            self.service._cancelled_scopes.add(scope_key)
            turn_task.cancel()
            return

        # ACP 回合已不在执行中（空闲或仅剩本地收尾）：完整摘除 SID、保留 _unclosed_remote_sessions 计数并有界重试落盘。
        logger.warning(
            "ACP 审批回执未能送达，完整摘除受影响会话并保留远端容量计数: scope=%s session=%s reason=%s",
            scope_key,
            session_id,
            reason,
        )
        self._detach_abandoned_session(scope_key, session_id)
        saved_ok = await self._save_rollback_best_effort(retries=2)
        if not saved_ok:
            logger.warning(
                "摘除审批投递失败的 ACP 会话后落盘失败: scope=%s session=%s",
                scope_key,
                session_id,
            )
        self.service._wake.set()

    def _can_send_permission_outcome(
        self,
        params: Dict[str, Any],
        result: Dict[str, Any],
        *,
        expected_scope: Optional[str] = None,
        expected_turn_token: Optional[str] = None,
    ) -> bool:
        """写锁内最终复核：必须与发起审批时的会话及回合令牌完全一致且未取消，禁止写出陈旧 selected 授权。"""
        outcome = result.get("outcome") if isinstance(result, dict) else None
        if not isinstance(outcome, dict) or outcome.get("outcome") != "selected":
            return True
        session_id = str(params.get("sessionId") or "").strip()
        if not session_id or session_id in self._abandoned_sessions:
            return False
        scope_key = self._session_to_scope.get(session_id)
        if scope_key is None:
            return False
        if expected_scope is not None and scope_key != expected_scope:
            return False
        current_token = self._scope_turn_tokens.get(scope_key)
        if current_token is None or current_token in self._cancelling_turn_tokens:
            return False
        if expected_turn_token is not None and (
            current_token != expected_turn_token or expected_turn_token in self._cancelling_turn_tokens
        ):
            return False
        return True

    def _make_permission_write_guard(self, params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
        """在收到权限请求当下同步捕获 (sessionId, scope_key, turn_token)，供写锁内精确核验。"""
        session_id = str(params.get("sessionId") or "").strip()
        captured_scope = self._session_to_scope.get(session_id) if session_id else None
        captured_token = self._scope_turn_tokens.get(captured_scope) if captured_scope is not None else None

        def _guard(result: Dict[str, Any]) -> bool:
            outcome = result.get("outcome") if isinstance(result, dict) else None
            if not isinstance(outcome, dict) or outcome.get("outcome") != "selected":
                return True
            if captured_scope is None or captured_token is None:
                return False
            return self._can_send_permission_outcome(
                params,
                result,
                expected_scope=captured_scope,
                expected_turn_token=captured_token,
            )

        return _guard

    async def _ensure_transport_locked(self) -> None:
        if self._recycling_task is not None:
            await asyncio.shield(self._recycling_task)
        if self.connection is not None and (self.connection.failure is not None or self._recycle_pending):
            await self._recycle_transport_locked()
        if self.connection is not None:
            return
        cwd = (
            await asyncio.to_thread(Path(self.config.acp_cwd).expanduser().resolve)
            if self.config.acp_cwd
            else self.history.root / "workspace"
        )
        remote_cwd = session_cwd(self.config, cwd)
        await asyncio.to_thread(cwd.mkdir, parents=True, exist_ok=True)
        if self.backend_state.get("cwd", remote_cwd) != remote_cwd:
            raise ValueError("ACP 会话的主机工作目录已改变，请恢复原工作目录再连接。")
        from .provider import AgentToolProvider

        self.mcp = ToolMCPServer(
            [AgentToolProvider(self.service), FileToolProvider()],
            self.service.agent_id,
            self.config.acp_timeout,
            port=self.config.mcp_port,
        )
        connection = ACPConnection(self._update)
        if hasattr(connection, "permission_handler"):
            connection.permission_handler = self._handle_permission_request
        if hasattr(connection, "permission_guard"):
            connection.permission_guard = self._make_permission_write_guard
        if hasattr(connection, "permission_can_send"):
            connection.permission_can_send = self._can_send_permission_outcome
        if hasattr(connection, "permission_delivery_failure_factory"):
            connection.permission_delivery_failure_factory = lambda params, conn=connection: (
                self._make_permission_delivery_failure_handler(conn, params)
            )
        if hasattr(connection, "permission_delivery_failed"):
            connection.permission_delivery_failed = self._handle_permission_delivery_failed
        self.connection = connection
        try:
            self._mount = await self.mcp.start()
            self._remote_cwd = remote_cwd
            self.capabilities = await connection.initialize(
                self.config,
                cwd,
                "maibot-agent",
                mcp_port=self.mcp.port,
            )
        except BaseException:
            await self._recycle_transport_locked()
            raise

    def _unbind_idle_open_sessions_for_recycle(self, *, resumable: bool) -> None:
        if not resumable:
            sessions = self.backend_state.get("sessions")
            if isinstance(sessions, dict):
                for sc in list(self._open_sessions):
                    sessions.pop(sc, None)
        for sc in list(self._open_sessions):
            self.tracker.bind_session(sc, None)

    async def _evict_excess_sessions(self, *, reusing_unclosed_sid: Optional[str] = None) -> None:
        max_sessions = max(1, self.config.max_chat_sessions)
        resumable = resolve_resume_method(self.capabilities) is not None
        supports_close = "close" in self.capabilities.get("sessionCapabilities", {})
        while True:
            other_unclosed = (
                self._unclosed_remote_sessions - {reusing_unclosed_sid}
                if reusing_unclosed_sid
                else self._unclosed_remote_sessions
            )
            if len(self._open_sessions) + len(other_unclosed) + len(self._pending_open_slots) < max_sessions:
                return
            has_active_open_sibling = any(s in self._open_sessions for s in self._active_scopes)
            # 若存在尚未在远端确认关闭或创建结果未决的遗留名额且无活跃兄弟会话，优先回收连接以释放全部远端名额。
            if (other_unclosed or self._pending_open_slots) and not has_active_open_sibling:
                self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                await self._recycle_transport_locked()
                return
            victim_scope: Optional[str] = None
            victim_sid = ""
            for candidate_scope, candidate_sid in self._open_sessions.items():
                if candidate_scope not in self._active_scopes:
                    victim_scope = candidate_scope
                    victim_sid = candidate_sid
                    break
            if victim_scope is None:
                raise AgentCapacityDeferredError(
                    "当前活跃 ACP 会话已达 max_chat_sessions 上限，请等待其他会话回合结束。"
                )
            if supports_close and self.connection is not None and self.connection.failure is None:
                close_conn = self.connection
                try:
                    await close_conn.request(
                        "session/close",
                        {"sessionId": victim_sid},
                        min(self.config.acp_timeout, 2),
                    )
                except asyncio.CancelledError:
                    # 淘汰关闭请求已发出但在等待回执时被取消：远端仍可能执行关闭，
                    # 持锁期间立即将该 SID 迁出活动绑定并加入 _abandoned_sessions / _unclosed_remote_sessions。
                    self._open_sessions.pop(victim_scope, None)
                    self._session_to_scope.pop(victim_sid, None)
                    self._clear_session_tool_state(victim_sid)
                    if self.connection is close_conn:
                        self._abandoned_sessions.add(victim_sid)
                        self._unclosed_remote_sessions.add(victim_sid)
                    if not resumable:
                        sessions = self.backend_state.get("sessions")
                        if isinstance(sessions, dict):
                            sessions.pop(victim_scope, None)
                    self.tracker.bind_session(victim_scope, None)
                    raise
                except Exception as exc:
                    if not has_active_open_sibling:
                        logger.warning("关闭最旧空闲 ACP 会话失败，将回收整条连接以释放远端会话: %s", victim_sid)
                        self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                        await self._recycle_transport_locked()
                        return
                    # 空闲会话远端关闭失败且存在并发回合：将其迁入 _unclosed_remote_sessions 避免后续忙重试，并延期当前入队。
                    logger.warning(
                        "关闭最旧空闲 ACP 会话失败且存在并发回合，转为未关闭占用并延期新会话: %s", victim_sid
                    )
                    self._open_sessions.pop(victim_scope, None)
                    self._session_to_scope.pop(victim_sid, None)
                    self._clear_session_tool_state(victim_sid)
                    self._abandoned_sessions.add(victim_sid)
                    self._unclosed_remote_sessions.add(victim_sid)
                    if not resumable:
                        sessions = self.backend_state.get("sessions")
                        if isinstance(sessions, dict):
                            sessions.pop(victim_scope, None)
                    self.tracker.bind_session(victim_scope, None)
                    raise AgentCapacityDeferredError(
                        f"无法关闭最旧空闲 ACP 会话 {victim_sid}，已阻止超过 max_chat_sessions 上限"
                    ) from exc
            elif not supports_close:
                # 对端未声明 session/close：若无并发活跃兄弟会话则回收整条连接以释放远端驻留会话；否则延期等待排空。
                if not has_active_open_sibling:
                    self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                    await self._recycle_transport_locked()
                    return
                raise AgentCapacityDeferredError(
                    "外部 Agent 未声明 session/close 且存在并发回合，无法在不超限的情况下驱逐空闲会话。"
                )
            self._open_sessions.pop(victim_scope, None)
            self._session_to_scope.pop(victim_sid, None)
            self._clear_session_tool_state(victim_sid)
            # 仅在外部 Agent 不支持恢复时移除持久化映射；支持 resume/load 时保留 session_id 以便后续续接。
            if not resumable:
                sessions = self.backend_state.get("sessions")
                if isinstance(sessions, dict):
                    sessions.pop(victim_scope, None)
            self.tracker.bind_session(victim_scope, None)

    def _schedule_aborted_open_cleanup(
        self,
        connection: ACPConnection,
        open_task: asyncio.Task[Dict[str, Any]],
        slot_id: str,
        *,
        saved_sid: Optional[str],
        reserve_slot: bool = True,
    ) -> None:
        """为被取消或超时的开会话请求保留远端预留；在有界宽限期内回收迟到 SID 并按连接串行化关闭与重绑。"""
        if self.connection is not connection:
            if not open_task.done():
                open_task.cancel()
            return
        if reserve_slot:
            self._pending_open_slots.add(slot_id)
        if saved_sid is not None and self._open_sessions.get(self._session_to_scope.get(saved_sid, "")) != saved_sid:
            self._session_to_scope.pop(saved_sid, None)
        reap_grace = max(5.0, min(float(self.config.acp_timeout), 30.0))

        async def _reap_late_open() -> None:
            try:
                try:
                    session = await asyncio.wait_for(open_task, reap_grace)
                except ACPRequestError:
                    # 对端明确拒绝了开会话请求，未占用远端名额。
                    async with self._connect_lock:
                        if self.connection is connection:
                            self._pending_open_slots.discard(slot_id)
                            self.service._wake.set()
                    return
                except BaseException:
                    # 宽限期满或传输异常：结果不确定，继续保留 slot_id 直至传输回收释放。
                    return

                async with self._connect_lock:
                    if self.connection is not connection:
                        return
                    late_sid = (
                        saved_sid if saved_sid else (session.get("sessionId") if isinstance(session, dict) else None)
                    )
                    if not isinstance(late_sid, str) or not late_sid:
                        return
                    # 若该 SID 已被同连接正常绑定到 _open_sessions，切勿误删。
                    if late_sid in self._open_sessions.values():
                        self._pending_open_slots.discard(slot_id)
                        self.service._wake.set()
                        return
                    if not saved_sid:
                        self._abandoned_sessions.add(late_sid)
                    self._unclosed_remote_sessions.add(late_sid)
                    self._pending_open_slots.discard(slot_id)
                    if connection.failure is None and "close" in self.capabilities.get("sessionCapabilities", {}):
                        try:
                            await connection.request(
                                "session/close",
                                {"sessionId": late_sid},
                                min(self.config.acp_timeout, 2),
                            )
                            if self.connection is connection:
                                self._unclosed_remote_sessions.discard(late_sid)
                                self.service._wake.set()
                        except ACPRequestError:
                            logger.debug("对端明确拒绝关闭迟到 ACP 会话: session=%s", late_sid, exc_info=True)
                        except asyncio.CancelledError:
                            if self.connection is connection:
                                self._abandoned_sessions.add(late_sid)
                            raise
                        except Exception:
                            # 关闭请求已发出但超时或异常，远端可能稍后才执行关闭；禁止同连接重绑，待连接回收后再恢复。
                            if self.connection is connection:
                                self._abandoned_sessions.add(late_sid)
                            logger.debug(
                                "清理迟到 ACP 会话未获确认，禁止同连接重绑并等待连接回收: session=%s",
                                late_sid,
                                exc_info=True,
                            )
            finally:
                if not open_task.done():
                    open_task.cancel()
                    await asyncio.gather(open_task, return_exceptions=True)
                if saved_sid is not None and self._reaping_saved_sids.get(saved_sid) is asyncio.current_task():
                    self._reaping_saved_sids.pop(saved_sid, None)
                    self.service._wake.set()

        reaper = asyncio.create_task(_reap_late_open(), name="agent.acp.reap_open")
        if saved_sid is not None:
            self._reaping_saved_sids[saved_sid] = reaper
        self._pending_open_cleanup_tasks.add(reaper)
        reaper.add_done_callback(self._pending_open_cleanup_tasks.discard)

    def _session_mode_snapshot(self, scope_key: str) -> Dict[str, Any]:
        return deepcopy(self._raw_session_mode_meta.get(scope_key, {}))

    def _next_mode_rev(self) -> int:
        self._mode_rev_counter += 1
        return self._mode_rev_counter

    def _active_wire_update_seq(self) -> int:
        conn = self.connection
        seq = getattr(conn, "_current_update_seq", 0) if conn is not None else 0
        return seq if isinstance(seq, int) and seq > 0 else 0

    def _bump_scope_channel_rev(
        self,
        scope_key: str,
        channels: Sequence[Tuple[str, str]],
        *,
        wire_seq: int = 0,
    ) -> int:
        rev = self._next_mode_rev()
        ch_map = self._scope_channel_revs.setdefault(scope_key, {})
        wire_map = self._scope_channel_wire_seqs.setdefault(scope_key, {})
        direct_map = self._scope_channel_direct_revs.setdefault(scope_key, {})
        for ch in channels:
            ch_map[ch] = rev
            if wire_seq > 0:
                if wire_seq > wire_map.get(ch, 0):
                    wire_map[ch] = wire_seq
            else:
                direct_map[ch] = rev
        return rev

    def _scope_channel_ver(self, scope_key: str, channel: Tuple[str, str]) -> Tuple[int, int, int]:
        return (
            self._scope_channel_wire_seqs.get(scope_key, {}).get(channel, 0),
            self._scope_channel_direct_revs.get(scope_key, {}).get(channel, 0),
            self._scope_channel_revs.get(scope_key, {}).get(channel, 0),
        )

    async def _request_mode_switch_with_seq(
        self,
        connection: Any,
        method: str,
        params: Dict[str, Any],
        timeout: float,
    ) -> Tuple[Any, Optional[int]]:
        """优先通过带传输层接收序的 request_with_seq 发送显式模式/配置切换请求。"""
        if (
            isinstance(connection, _REAL_ACP_CONNECTION)
            and type(connection).request is _REAL_ACP_CONNECTION.request
            and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
        ):
            resp, resp_seq = await connection.request_with_seq(method, params, timeout)
            return resp, (resp_seq if isinstance(resp_seq, int) and resp_seq > 0 else None)
        return await connection.request(method, params, timeout), None

    def _clear_scope_mode_state(self, scope_key: str) -> None:
        self._raw_session_mode_meta.pop(scope_key, None)
        self._scope_channel_revs.pop(scope_key, None)
        self._scope_channel_wire_seqs.pop(scope_key, None)
        self._scope_channel_direct_revs.pop(scope_key, None)
        self.tracker.clear_session_controls(scope_key)

    def _record_raw_mode_state(
        self,
        scope_key: str,
        *,
        modes: Optional[Dict[str, Any]] = None,
        current_mode_id: Optional[str] = None,
        top_current_mode_id: Optional[str] = None,
        config_options: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        meta = self._raw_session_mode_meta.setdefault(scope_key, {})
        if isinstance(modes, dict):
            meta["modes"] = deepcopy(modes)
            reported_mode = str(modes.get("currentModeId") or "").strip()
            if reported_mode:
                meta["currentModeId"] = reported_mode
            elif isinstance(top_current_mode_id, str) and top_current_mode_id.strip():
                meta["currentModeId"] = top_current_mode_id.strip()
        elif isinstance(top_current_mode_id, str) and top_current_mode_id.strip():
            meta["currentModeId"] = top_current_mode_id.strip()
            cur_modes = meta.get("modes")
            if isinstance(cur_modes, dict):
                cur_modes["currentModeId"] = top_current_mode_id.strip()
        if isinstance(current_mode_id, str) and current_mode_id.strip():
            cleaned_mode = current_mode_id.strip()
            cur_modes = meta.get("modes")
            if isinstance(cur_modes, dict):
                cur_modes["currentModeId"] = cleaned_mode
            else:
                meta["modes"] = {"currentModeId": cleaned_mode, "availableModes": []}
            meta["currentModeId"] = cleaned_mode
        if isinstance(config_options, list):
            meta["configOptions"] = deepcopy([opt for opt in config_options if isinstance(opt, dict)])

    def _record_and_sync_modes(
        self,
        scope_key: str,
        modes: Dict[str, Any],
        *,
        top_current_mode_id: Optional[str] = None,
    ) -> None:
        effective_modes = deepcopy(modes)
        if not str(effective_modes.get("currentModeId") or "").strip() and isinstance(top_current_mode_id, str):
            if top_current_mode_id.strip():
                effective_modes["currentModeId"] = top_current_mode_id.strip()
        self.tracker.set_session_modes(scope_key, effective_modes)
        self._record_raw_mode_state(scope_key, modes=effective_modes, top_current_mode_id=top_current_mode_id)

    def _record_and_sync_config_options(
        self,
        scope_key: str,
        raw_options: Sequence[Any],
    ) -> List[Dict[str, Any]]:
        """按 ACP v1 全量语义替换当前配置选项（移除不存在于新列表中的旧选项）。"""
        normalized_raw = [deepcopy(opt) for opt in raw_options if isinstance(opt, dict)]
        self._record_raw_mode_state(scope_key, config_options=normalized_raw)
        return self.tracker.set_session_config_options(scope_key, normalized_raw)

    def _apply_full_config_options_with_freshness(
        self,
        scope_key: str,
        raw_options: Sequence[Any],
        channel_fresh: Optional[Callable[[Tuple[str, str]], bool]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
        """按频道新鲜度应用全量 configOptions，既支持移除旧项也不让迟到回执覆盖更新的通知。"""
        incoming = [deepcopy(opt) for opt in raw_options if isinstance(opt, dict)]
        if channel_fresh is None:
            synced = self._record_and_sync_config_options(scope_key, incoming)
            touched: List[Tuple[str, str]] = [("config_list", "")]
            for opt in incoming:
                opt_id = str(opt.get("id") or "").strip()
                if opt_id:
                    touched.append(("config", opt_id))
            return synced, touched

        if not channel_fresh(("config_list", "")):
            return self.tracker.session_config_options(scope_key), []

        existing_raw = self._raw_session_mode_meta.get(scope_key, {}).get("configOptions")
        existing_by_id: Dict[str, Dict[str, Any]] = {}
        if isinstance(existing_raw, list):
            for opt in existing_raw:
                if isinstance(opt, dict):
                    oid = str(opt.get("id") or "").strip()
                    if oid:
                        existing_by_id[oid] = deepcopy(opt)

        merged_raw: List[Dict[str, Any]] = []
        touched = [("config_list", "")]
        for opt in incoming:
            oid = str(opt.get("id") or "").strip()
            if oid and not channel_fresh(("config", oid)) and oid in existing_by_id:
                merged_raw.append(existing_by_id[oid])
            else:
                merged_raw.append(opt)
                if oid:
                    touched.append(("config", oid))
        synced = self._record_and_sync_config_options(scope_key, merged_raw)
        return synced, touched

    def _apply_scalar_config_update_if_present(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
    ) -> bool:
        """当 session/set_config_option 仅返回标量值时，仅在选项仍存在于当前列表时更新，不复活已移除项。"""
        cleaned_id = config_id.strip()
        if not cleaned_id:
            return False
        raw_opts = self._raw_session_mode_meta.get(scope_key, {}).get("configOptions")
        if not isinstance(raw_opts, list):
            return False
        updated_raw = deepcopy(raw_opts)
        found = False
        for opt in updated_raw:
            if isinstance(opt, dict) and str(opt.get("id") or "").strip() == cleaned_id:
                opt["currentValue"] = value
                found = True
                break
        if not found:
            return False
        self._record_and_sync_config_options(scope_key, updated_raw)
        return True

    async def _close_uncommitted_session_locked(
        self,
        connection: Any,
        resolved_scope: str,
        session_id: str,
        *,
        was_saved: bool = False,
    ) -> None:
        """建连/切换模型或落盘失败时尽量关闭未提交的远端会话，失败则记入未关闭远端占用。"""
        if not session_id:
            return
        if self._open_sessions.get(resolved_scope) != session_id:
            self._session_to_scope.pop(session_id, None)
        if self.connection is connection:
            if not was_saved:
                self._abandoned_sessions.add(session_id)
            self._unclosed_remote_sessions.add(session_id)
        supports_close = "close" in self.capabilities.get("sessionCapabilities", {})
        if supports_close and connection is not None and getattr(connection, "failure", None) is None:
            try:
                await connection.request(
                    "session/close",
                    {"sessionId": session_id},
                    min(self.config.acp_timeout, 2),
                )
                if self.connection is connection:
                    self._unclosed_remote_sessions.discard(session_id)
                    self.service._wake.set()
            except ACPRequestError:
                logger.debug(
                    "放弃临时 ACP 会话时对端明确拒绝关闭: scope=%s session=%s was_saved=%s",
                    resolved_scope,
                    session_id,
                    was_saved,
                    exc_info=True,
                )
            except asyncio.CancelledError:
                if self.connection is connection:
                    self._abandoned_sessions.add(session_id)
                raise
            except Exception:
                if self.connection is connection:
                    self._abandoned_sessions.add(session_id)
                logger.debug(
                    "关闭未提交 ACP 会话失败，已保留远端占用计数: scope=%s session=%s was_saved=%s",
                    resolved_scope,
                    session_id,
                    was_saved,
                    exc_info=True,
                )

    async def connect(self, scope_key: Optional[str] = None) -> str:
        resolved_scope = scope_key if scope_key is not None else self.scope_key_for("")
        while True:
            entry_pre = self._session_record(resolved_scope)
            pre_sid = entry_pre.get("session_id")
            pending_reaper = self._reaping_saved_sids.get(pre_sid) if isinstance(pre_sid, str) and pre_sid else None
            if pending_reaper is not None and not pending_reaper.done():
                await asyncio.shield(pending_reaper)
                continue
            connected = await self._connect_locked(resolved_scope)
            if connected is not None:
                return connected

    async def _connect_locked(self, resolved_scope: str) -> Optional[str]:
        async with self._connect_lock:
            await self._ensure_transport_locked()

            if resolved_scope in self._open_sessions:
                sid = self._open_sessions[resolved_scope]
                self._open_sessions.move_to_end(resolved_scope)
                self._connected_session_id = sid
                return sid

            entry_chk = self._session_record(resolved_scope)
            chk_sid = entry_chk.get("session_id")
            if (
                isinstance(chk_sid, str)
                and chk_sid
                and chk_sid in self._reaping_saved_sids
                and not self._reaping_saved_sids[chk_sid].done()
            ):
                return None

            try:
                entry = self._session_record(resolved_scope)
                saved_sid_raw = entry.get("session_id")
                saved_sid: Optional[str] = saved_sid_raw if isinstance(saved_sid_raw, str) and saved_sid_raw else None
                reusing_unclosed = (
                    saved_sid
                    if saved_sid is not None
                    and saved_sid in self._unclosed_remote_sessions
                    and saved_sid not in self._abandoned_sessions
                    else None
                )
                if self.uses_per_chat_sessions:
                    await self._evict_excess_sessions(reusing_unclosed_sid=reusing_unclosed)
                    if self.connection is None:
                        await self._ensure_transport_locked()
                connection = self.connection
                mount = self._mount
                if connection is None or mount is None:
                    raise RuntimeError("ACP 连接未就绪")

                entry = self._session_record(resolved_scope)
                saved_sid_raw = entry.get("session_id")
                saved_sid = saved_sid_raw if isinstance(saved_sid_raw, str) and saved_sid_raw else None
                if saved_sid is not None and saved_sid in self._abandoned_sessions:
                    if not any(s in self._open_sessions for s in self._active_scopes):
                        resumable_flag = resolve_resume_method(self.capabilities) is not None
                        self._unbind_idle_open_sessions_for_recycle(resumable=resumable_flag)
                        await self._recycle_transport_locked()
                        await self._ensure_transport_locked()
                        connection = self.connection
                        mount = self._mount
                        if connection is None or mount is None:
                            raise RuntimeError("ACP 连接未就绪")
                    else:
                        raise AgentCapacityDeferredError(
                            f"外部 ACP 会话 {saved_sid} 仍在旧连接废弃列表中，等待并发回合排空回收连接后再恢复。"
                        )

                resume_method = resolve_resume_method(self.capabilities)
                if saved_sid and resume_method is None:
                    raise ValueError(
                        "外部 Agent 未声明 session/resume 或 session/load 能力，不能恢复已记录的会话；"
                        "如需重新开始请先重置该会话"
                    )

                effective_mount = build_mcp_server_mount(
                    self.capabilities,
                    mount,
                    remote_cwd=self.config.acp_remote_cwd,
                )
                is_real_acp = isinstance(ACPConnection, type) and isinstance(connection, ACPConnection)
                rpc_timeout: Optional[float] = None if is_real_acp else self.config.acp_timeout

                async def _open_with_load(target_sid: str) -> Dict[str, Any]:
                    # session/load 会先回放历史 session/update；通过 _replaying_sessions 屏蔽回放避免污染历史。
                    self._replaying_sessions[target_sid] = resolved_scope
                    try:
                        return await connection.open_session(
                            self._remote_cwd,
                            effective_mount,
                            target_sid,
                            rpc_timeout,
                            resume_method="load",
                        )
                    finally:
                        self._replaying_sessions.pop(target_sid, None)

                async def _perform_open() -> Dict[str, Any]:
                    if saved_sid is None:
                        return await connection.open_session(
                            self._remote_cwd,
                            effective_mount,
                            None,
                            rpc_timeout,
                        )
                    if resume_method == "load":
                        return await _open_with_load(saved_sid)
                    try:
                        return await connection.open_session(
                            self._remote_cwd,
                            effective_mount,
                            saved_sid,
                            rpc_timeout,
                        )
                    except ACPRequestError as exc:
                        if (
                            exc.error.get("code") == _ACP_METHOD_NOT_FOUND_CODE
                            and self.capabilities.get("loadSession") is True
                        ):
                            return await _open_with_load(saved_sid)
                        raise

                open_slot_id = f"open:{uuid4().hex}"
                open_task: asyncio.Task[Dict[str, Any]] = asyncio.create_task(
                    _perform_open(),
                    name=f"agent.acp.open.{resolved_scope[:12]}",
                )
                try:
                    if is_real_acp:
                        session = await asyncio.wait_for(asyncio.shield(open_task), self.config.acp_timeout)
                    else:
                        session = await asyncio.shield(open_task)
                except ACPRequestError:
                    raise
                except BaseException:
                    self._schedule_aborted_open_cleanup(
                        connection,
                        open_task,
                        open_slot_id,
                        saved_sid=saved_sid,
                        reserve_slot=reusing_unclosed is None,
                    )
                    raise

                if not isinstance(session, dict):
                    if saved_sid is not None:
                        await self._close_uncommitted_session_locked(
                            connection, resolved_scope, saved_sid, was_saved=True
                        )
                    raise ValueError("ACP 会话响应格式无效")

                connected_session_id = saved_sid if saved_sid else session.get("sessionId")
                if not isinstance(connected_session_id, str) or not connected_session_id:
                    raise ValueError("ACP 会话未返回 sessionId")

                model_result: Optional[Dict[str, Any]] = None
                if self.config.acp_model:
                    try:
                        model_result = await connection.select_model(self.config, session, connected_session_id)
                    except BaseException:
                        await self._close_uncommitted_session_locked(
                            connection, resolved_scope, connected_session_id, was_saved=bool(saved_sid)
                        )
                        raise

                prev_entry_snapshot = deepcopy(entry)
                prev_shared_sid_present = "session_id" in self.backend_state
                prev_shared_sid_val = self.backend_state.get("session_id")
                prev_cwd_present = "cwd" in self.backend_state
                prev_cwd_val = self.backend_state.get("cwd")
                prev_connected_sid = self._connected_session_id
                prev_raw_mode = deepcopy(self._raw_session_mode_meta.get(resolved_scope))
                prev_ch_revs = deepcopy(self._scope_channel_revs.get(resolved_scope))
                prev_ch_wires = deepcopy(self._scope_channel_wire_seqs.get(resolved_scope))
                prev_ch_directs = deepcopy(self._scope_channel_direct_revs.get(resolved_scope))
                pre_save_write_seq = self._save_write_seq
                save_attempted = False
                saved_once = False

                try:
                    self._unclosed_remote_sessions.discard(connected_session_id)
                    self._abandoned_sessions.discard(connected_session_id)
                    self._connected_session_id = connected_session_id
                    self._open_sessions[resolved_scope] = connected_session_id
                    self._session_to_scope[connected_session_id] = resolved_scope
                    self.tracker.bind_session(
                        resolved_scope,
                        connected_session_id,
                        chat_id=self.chat_id_for_scope(resolved_scope),
                    )
                    # 同步外部 Agent 声明的原生 modes 与 configOptions（仅展示与供用户在 WebUI 手动切换，绝不自动篡改）。
                    session_top_mode = (
                        session["currentModeId"].strip()
                        if isinstance(session.get("currentModeId"), str) and session["currentModeId"].strip()
                        else None
                    )
                    if isinstance(session.get("modes"), dict):
                        self._record_and_sync_modes(
                            resolved_scope, session["modes"], top_current_mode_id=session_top_mode
                        )
                    elif session_top_mode is not None:
                        self.tracker.update_current_mode(resolved_scope, session_top_mode)
                        self._record_raw_mode_state(resolved_scope, top_current_mode_id=session_top_mode)
                    if isinstance(session.get("configOptions"), list):
                        self._record_and_sync_config_options(resolved_scope, session["configOptions"])
                    if isinstance(model_result, dict):
                        m_top_mode = (
                            model_result["currentModeId"].strip()
                            if isinstance(model_result.get("currentModeId"), str)
                            and model_result["currentModeId"].strip()
                            else None
                        )
                        if isinstance(model_result.get("modes"), dict):
                            self._record_and_sync_modes(
                                resolved_scope, model_result["modes"], top_current_mode_id=m_top_mode
                            )
                        elif m_top_mode is not None:
                            self.tracker.update_current_mode(resolved_scope, m_top_mode)
                            self._record_raw_mode_state(resolved_scope, top_current_mode_id=m_top_mode)
                        if isinstance(model_result.get("configOptions"), list):
                            self._record_and_sync_config_options(resolved_scope, model_result["configOptions"])

                    if resolve_resume_method(self.capabilities) is not None:
                        entry["session_id"] = connected_session_id
                        if resolved_scope == SHARED_SCOPE_KEY:
                            self.backend_state["session_id"] = connected_session_id
                    else:
                        entry.pop("session_id", None)
                        if resolved_scope == SHARED_SCOPE_KEY:
                            self.backend_state.pop("session_id", None)
                    entry["updated_at"] = time.time()
                    self.backend_state["cwd"] = self._remote_cwd
                    save_attempted = True
                    await self.save()
                    saved_once = True
                except BaseException as commit_exc:
                    if self._open_sessions.get(resolved_scope) == connected_session_id:
                        self._open_sessions.pop(resolved_scope, None)
                    if self._session_to_scope.get(connected_session_id) == resolved_scope:
                        self._session_to_scope.pop(connected_session_id, None)
                    self._connected_session_id = prev_connected_sid
                    entry.clear()
                    entry.update(prev_entry_snapshot)
                    if prev_shared_sid_present:
                        self.backend_state["session_id"] = prev_shared_sid_val
                    else:
                        self.backend_state.pop("session_id", None)
                    if prev_cwd_present:
                        self.backend_state["cwd"] = prev_cwd_val
                    else:
                        self.backend_state.pop("cwd", None)
                    if prev_raw_mode is not None:
                        self._raw_session_mode_meta[resolved_scope] = prev_raw_mode
                    else:
                        self._raw_session_mode_meta.pop(resolved_scope, None)
                    if prev_ch_revs is not None:
                        self._scope_channel_revs[resolved_scope] = prev_ch_revs
                    else:
                        self._scope_channel_revs.pop(resolved_scope, None)
                    if prev_ch_wires is not None:
                        self._scope_channel_wire_seqs[resolved_scope] = prev_ch_wires
                    else:
                        self._scope_channel_wire_seqs.pop(resolved_scope, None)
                    if prev_ch_directs is not None:
                        self._scope_channel_direct_revs[resolved_scope] = prev_ch_directs
                    else:
                        self._scope_channel_direct_revs.pop(resolved_scope, None)
                    self.tracker.clear_session_controls(resolved_scope)
                    need_disk_rollback = saved_once or (
                        save_attempted
                        and (
                            self._save_write_seq != pre_save_write_seq
                            or isinstance(commit_exc, asyncio.CancelledError)
                            or self._inflight_save_task is not None
                        )
                    )
                    if need_disk_rollback:
                        await self._save_rollback_best_effort(retries=1)
                    await self._close_uncommitted_session_locked(
                        connection, resolved_scope, connected_session_id, was_saved=bool(saved_sid)
                    )
                    raise
                return connected_session_id
            except BaseException:
                if not self._open_sessions and not any(s != resolved_scope for s in self._active_scopes):
                    await self._recycle_transport_locked()
                raise

    def _pulse_prompt_activity(self, scope_key: str) -> None:
        event = self._scope_activity_events.get(scope_key)
        if event is not None:
            event.set()

    async def _record_plan_change(
        self,
        scope_key: str,
        session_id: str,
        chat_id: str,
        changed_plan: List[Dict[str, Any]],
    ) -> None:
        completed_count = sum(1 for entry in changed_plan if entry["status"] == "completed")
        summary = f"{completed_count}/{len(changed_plan)}"
        item = ProviderActivityItem(
            meta=ContextItemMeta.create(logical_turn_id=session_id),
            action_type="plan",
            call_id=f"plan:{session_id}",
            display_summary=summary,
            provider_type="acp",
            status="completed" if changed_plan and completed_count == len(changed_plan) else "in_progress",
        )
        record = await self.record("step", [item], scope_key=scope_key, chat_id=chat_id)
        raw = record["items"][0]
        raw["display_kind"] = "plan"
        raw["plan_entries"] = changed_plan
        await self.history.append(record)

    @staticmethod
    def _extract_block_text(content: Any) -> str:
        if isinstance(content, dict) and content.get("type") == "text":
            text = content.get("text")
            return text if isinstance(text, str) else ""
        if isinstance(content, list):
            parts = [
                block["text"]
                for block in content
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            ]
            return "".join(parts)
        return ""

    def _record_tracked_tool_call(self, session_id: str, update: Dict[str, Any]) -> Dict[str, Any]:
        tool_call_id = update.get("toolCallId")
        if not isinstance(tool_call_id, str) or not tool_call_id:
            return dict(update)
        bucket = self._tracked_tool_calls.setdefault(session_id, OrderedDict())
        existing = bucket.get(tool_call_id)
        merged: Dict[str, Any] = dict(existing) if existing is not None else {"toolCallId": tool_call_id}
        for key in ("kind", "title", "name", "status", "locations", "content", "rawInput"):
            val = update.get(key)
            if val is not None:
                merged[key] = val
        prev_paths: Optional[ChangedPaths] = merged.get("_changed_paths")
        update_paths = extract_changed_paths(update)
        merged["_changed_paths"] = merge_changed_paths(prev_paths, update_paths)
        explicit_kind = update.get("kind")
        normalized_explicit_kind = explicit_kind.strip().lower() if isinstance(explicit_kind, str) else ""
        explicit_non_read = bool(normalized_explicit_kind) and normalized_explicit_kind not in READ_TOOL_KINDS
        explicit_non_mutation = bool(normalized_explicit_kind) and normalized_explicit_kind not in (
            READ_TOOL_KINDS | MUTATION_TOOL_KINDS
        )
        has_write_exec = (
            bool(merged.get("_has_write_or_exec"))
            or explicit_non_read
            or has_write_or_exec_evidence(update, None, update_paths)
        )
        has_exec = bool(merged.get("_has_exec")) or explicit_non_mutation or has_exec_evidence(update, None)
        merged["_has_write_or_exec"] = has_write_exec
        merged["_has_exec"] = has_exec
        if has_write_exec:
            write_set = self._session_write_exec_calls.setdefault(session_id, set())
            if tool_call_id not in write_set:
                if len(write_set) >= _MAX_SECURITY_EVIDENCE_IDS:
                    self._session_security_evicted.add(session_id)
                else:
                    write_set.add(tool_call_id)
        if has_exec:
            exec_set = self._session_exec_calls.setdefault(session_id, set())
            if tool_call_id not in exec_set:
                if len(exec_set) >= _MAX_SECURITY_EVIDENCE_IDS:
                    self._session_security_evicted.add(session_id)
                else:
                    exec_set.add(tool_call_id)
        bucket[tool_call_id] = merged
        bucket.move_to_end(tool_call_id)
        while len(bucket) > 256:
            evicted_id, evicted_data = bucket.popitem(last=False)
            evicted_paths = evicted_data.get("_changed_paths")
            if evicted_paths == "unknown" or (isinstance(evicted_paths, list) and len(evicted_paths) > 0):
                path_set = self._session_evicted_path_calls.setdefault(session_id, set())
                if evicted_id not in path_set:
                    if len(path_set) >= _MAX_SECURITY_EVIDENCE_IDS:
                        self._session_security_evicted.add(session_id)
                    else:
                        path_set.add(evicted_id)
        return merged

    def _enrich_permission_tool_call(
        self,
        session_id: str,
        tool_call: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], ChangedPaths, bool, bool]:
        enriched = dict(tool_call)
        raw_call_id = enriched.get("toolCallId")
        call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
        tracked = self._tracked_tool_calls.get(session_id, {}).get(call_id) if call_id is not None else None
        tracked_paths: Optional[ChangedPaths] = None
        prior_write_exec = False
        prior_exec = False
        if isinstance(tracked, dict):
            for key in ("kind", "title", "name", "locations", "content", "rawInput"):
                if enriched.get(key) is None and tracked.get(key) is not None:
                    enriched[key] = tracked[key]
            tracked_paths = tracked.get("_changed_paths")
            prior_write_exec = bool(tracked.get("_has_write_or_exec"))
            prior_exec = bool(tracked.get("_has_exec"))
        if call_id is not None:
            if call_id in self._session_write_exec_calls.get(session_id, ()):
                prior_write_exec = True
            if call_id in self._session_exec_calls.get(session_id, ()):
                prior_exec = True
            if call_id in self._session_evicted_path_calls.get(session_id, ()):
                tracked_paths = "unknown"
        if session_id in self._session_security_evicted:
            # 一旦该会话出现过安全证据集合溢出，无论显示缓存是否再次出现该 toolCallId，持续保守判定。
            prior_write_exec = True
            prior_exec = True
            tracked_paths = "unknown"
        request_paths = extract_changed_paths(enriched)
        return enriched, merge_changed_paths(tracked_paths, request_paths), prior_write_exec, prior_exec

    @staticmethod
    def _format_permission_detail(tool_call: Dict[str, Any], params: Dict[str, Any]) -> str:
        description = params.get("description")
        if isinstance(description, str) and description.strip():
            return description.strip()[:500]
        raw_input = tool_call.get("rawInput")
        if isinstance(raw_input, dict):
            for key in ("command", "cmd", "script", "path", "filePath", "file_path", "url"):
                val = raw_input.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:500]
            serialized = json.dumps(raw_input, ensure_ascii=False)
            return serialized[:500] if serialized != "{}" else ""
        if isinstance(raw_input, str) and raw_input.strip():
            return raw_input.strip()[:500]
        return ""

    def _is_permission_stale(self, session_id: str, scope_key: str, captured_turn_token: str) -> bool:
        return (
            session_id in self._abandoned_sessions
            or self._session_to_scope.get(session_id) != scope_key
            or self._scope_turn_tokens.get(scope_key) != captured_turn_token
            or captured_turn_token in self._cancelling_turn_tokens
        )

    async def _handle_permission_request(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session_id = str(params.get("sessionId") or "").strip()
        # 缺失 sessionId、已摘除、未知会话或缺少有效在途回合的权限请求一律 fail-closed 返回 cancelled。
        if not session_id or session_id in self._abandoned_sessions:
            return {"outcome": {"outcome": "cancelled"}}
        mapped_scope = self._session_to_scope.get(session_id)
        if mapped_scope is None:
            return {"outcome": {"outcome": "cancelled"}}
        scope_key = mapped_scope
        captured_turn_token = self._scope_turn_tokens.get(scope_key)
        if captured_turn_token is None or captured_turn_token in self._cancelling_turn_tokens:
            return {"outcome": {"outcome": "cancelled"}}

        options_raw = params.get("options")
        options: List[Dict[str, Any]] = (
            [opt for opt in options_raw if isinstance(opt, dict)] if isinstance(options_raw, list) else []
        )
        raw_tool_call = params.get("toolCall")
        tool_call_dict = raw_tool_call if isinstance(raw_tool_call, dict) else {}
        raw_subject = params.get("subject")
        subject_dict = raw_subject if isinstance(raw_subject, dict) else None

        enriched_call, changed_paths, prior_write_exec, prior_exec = self._enrich_permission_tool_call(
            session_id, tool_call_dict
        )
        pending_turn = self.pending_turns.get(scope_key)
        reply_chat_id = str((pending_turn or {}).get("chat_id") or "").strip()
        if not reply_chat_id:
            active_chats = self.service._active_turn_chats.get(scope_key) or ()
            reply_chat_id = next((str(cid).strip() for cid in active_chats if str(cid).strip()), "")
        cwd = self._remote_cwd or str(self.service.workspace)
        policy = self.service.config.acp_permission_policy

        disposition, within_ws = await asyncio.to_thread(
            evaluate_permission_policy,
            policy,
            deepcopy(enriched_call),
            subject=deepcopy(subject_dict) if subject_dict is not None else None,
            changed_paths=list(changed_paths) if isinstance(changed_paths, list) else changed_paths,
            cwd=cwd,
            remote_workspace=bool(self.config.acp_remote_cwd),
            has_prior_write_exec=prior_write_exec,
            has_prior_exec=prior_exec,
        )
        if self._is_permission_stale(session_id, scope_key, captured_turn_token):
            return {"outcome": {"outcome": "cancelled"}}
        if disposition == "allow":
            # 自动放行始终使用 allow_once，绝不静默向外部 CLI 写入持久授权。
            response, _matched_kind = select_permission_option(options, auto_allow_decision(policy))
            return response
        if disposition == "deny":
            return pick_permission_option(options, "reject_once")

        request_id = uuid4().hex
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[Tuple[PermissionDecision, str]] = loop.create_future()
        self._permission_waiters[request_id] = (scope_key, waiter, options)
        title = str(
            enriched_call.get("title")
            or enriched_call.get("name")
            or enriched_call.get("toolName")
            or enriched_call.get("kind")
            or "外部工具调用"
        )
        self.tracker.add_pending_permission(
            request_id=request_id,
            scope_key=scope_key,
            chat_id=reply_chat_id,
            session_id=session_id,
            tool_call_id=str(enriched_call.get("toolCallId") or ""),
            tool_kind=resolve_tool_kind(enriched_call, subject=subject_dict),
            title=title,
            detail=self._format_permission_detail(enriched_call, params),
            changed_paths=changed_paths if isinstance(changed_paths, list) else [],
            paths_unknown=changed_paths == "unknown",
            within_workspace=within_ws,
            options=options,
        )
        # 立即唤醒看门狗进入“等待审批暂停态”（同时暂停 acp_turn_timeout 与 acp_idle_timeout）。
        self._pulse_prompt_activity(scope_key)
        # 若该回合源自 IM 聊天，每轮主动提醒一次避免用户在聊天端无感知干等。
        if reply_chat_id and captured_turn_token not in self._turn_approval_notified:
            self._turn_approval_notified.add(captured_turn_token)

            async def _notify_im_approval_pending(target_chat: str, op_title: str) -> None:
                try:
                    from .messaging import report_approval_pending

                    await report_approval_pending(self.service, target_chat, op_title)
                except Exception:
                    logger.debug("发送 IM 待审批提示失败: chat=%s", target_chat, exc_info=True)

            asyncio.create_task(
                _notify_im_approval_pending(reply_chat_id, title),
                name=f"agent.acp.notify_approval.{request_id[:8]}",
            )

        try:
            decision, chosen_option_id = await waiter
        except asyncio.CancelledError:
            return {"outcome": {"outcome": "cancelled"}}
        finally:
            self._permission_waiters.pop(request_id, None)
            self.tracker.remove_pending_permission(request_id)
            self._pulse_prompt_activity(scope_key)

        # 审批 Future 已完成但协程恢复前若触发了取消、会话摘除或回合结束，绝不发回放行决定。
        if self._is_permission_stale(session_id, scope_key, captured_turn_token):
            return {"outcome": {"outcome": "cancelled"}}

        if chosen_option_id:
            return {"outcome": {"outcome": "selected", "optionId": chosen_option_id}}
        response, _matched_kind = select_permission_option(options, decision)
        return response

    def resolve_permission(
        self,
        request_id: str,
        decision: PermissionDecision,
        *,
        option_id: str = "",
    ) -> Dict[str, Any]:
        """响应一条挂起的 ACP 工具权限请求（保留原始 optionId 且严格校验其 kind 与 decision 一致）。"""
        entry = self._permission_waiters.get(request_id)
        if entry is None:
            raise ValueError("该权限审批请求不存在或已处理。")
        scope_key, future, options = entry
        if future.done():
            raise ValueError("该权限审批请求已完成。")
        if option_id != "":
            matched_opt = next(
                (opt for opt in options if isinstance(opt, dict) and opt.get("optionId") == option_id),
                None,
            )
            if matched_opt is None:
                raise ValueError(f"权限审批选项不存在于当前请求：{option_id}")
            opt_kind = matched_opt.get("kind")
            if opt_kind != decision:
                raise ValueError(f"权限审批选项 {option_id} 的类型（{opt_kind}）与提交决策 {decision} 不一致。")
        future.set_result((decision, option_id))
        self.tracker.remove_pending_permission(request_id)
        if not self.tracker.has_pending_permissions(scope_key):
            active_token = self._scope_turn_tokens.get(scope_key)
            if active_token is not None:
                self._turn_approval_notified.discard(active_token)
        self._pulse_prompt_activity(scope_key)
        return {
            "resolved": True,
            "request_id": request_id,
            "decision": decision,
            "option_id": option_id,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
        }

    def _cancel_scope_permissions(self, scope_key: str) -> None:
        for req_id, (req_scope, future, _options) in list(self._permission_waiters.items()):
            if req_scope != scope_key:
                continue
            self._permission_waiters.pop(req_id, None)
            if not future.done():
                future.cancel()
        self.tracker.clear_scope_permissions(scope_key)
        self._pulse_prompt_activity(scope_key)

    def _cancel_all_permissions(self) -> None:
        affected_scopes: Set[str] = set()
        for req_id, (req_scope, future, _options) in list(self._permission_waiters.items()):
            affected_scopes.add(req_scope)
            self._permission_waiters.pop(req_id, None)
            if not future.done():
                future.cancel()
            self.tracker.remove_pending_permission(req_id)
        for req_scope in affected_scopes:
            self._pulse_prompt_activity(req_scope)

    async def set_session_mode(self, scope_key: str, mode_id: str) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_mode 并按传输层接收序刷新模式与配置状态。"""
        connection = self.connection
        session_id = self._open_sessions.get(scope_key)
        if connection is None or connection.failure is not None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        pre_direct_revs = dict(self._scope_channel_direct_revs.get(scope_key, {}))
        resp, resp_wire_seq = await self._request_mode_switch_with_seq(
            connection,
            "session/set_mode",
            {"sessionId": session_id, "modeId": mode_id},
            self.config.acp_timeout,
        )
        if self.connection is not connection or self._open_sessions.get(scope_key) != session_id:
            raise ValueError("目标 ACP 会话在切换期间已变更或重置，请刷新后重试。")

        def _is_channel_fresh(ch_key: Tuple[str, str]) -> bool:
            if resp_wire_seq is None:
                return True
            live_wire, live_direct, _live_total = self._scope_channel_ver(scope_key, ch_key)
            return live_wire <= resp_wire_seq and live_direct == pre_direct_revs.get(ch_key, 0)

        mode_fresh = _is_channel_fresh(("mode", ""))
        actual_mode = mode_id
        mode_touched: List[Tuple[str, str]] = []
        if mode_fresh:
            mode_touched.append(("mode", ""))
            if isinstance(resp, dict):
                resp_top_mode = (
                    resp["currentModeId"].strip()
                    if isinstance(resp.get("currentModeId"), str) and resp["currentModeId"].strip()
                    else None
                )
                if isinstance(resp.get("modes"), dict):
                    self._record_and_sync_modes(scope_key, resp["modes"], top_current_mode_id=resp_top_mode)
                    reported = str(resp["modes"].get("currentModeId") or "").strip()
                    if reported:
                        actual_mode = reported
                    elif resp_top_mode:
                        actual_mode = resp_top_mode
                elif resp_top_mode is not None:
                    actual_mode = resp_top_mode
                    self.tracker.update_current_mode(scope_key, actual_mode)
                    self._record_raw_mode_state(scope_key, top_current_mode_id=actual_mode)
                else:
                    self.tracker.update_current_mode(scope_key, mode_id)
                    self._record_raw_mode_state(scope_key, current_mode_id=mode_id)
            else:
                self.tracker.update_current_mode(scope_key, mode_id)
                self._record_raw_mode_state(scope_key, current_mode_id=mode_id)
        if isinstance(resp, dict) and isinstance(resp.get("configOptions"), list):
            _synced_opts, cfg_touched_from_mode = self._apply_full_config_options_with_freshness(
                scope_key,
                resp["configOptions"],
                _is_channel_fresh,
            )
            mode_touched.extend(cfg_touched_from_mode)
        if mode_touched:
            self._bump_scope_channel_rev(scope_key, mode_touched, wire_seq=resp_wire_seq or 0)

        mode_result: Dict[str, Any] = {
            "updated": True,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
            "session_id": session_id,
            "mode_id": actual_mode,
        }
        if self._open_sessions.get(scope_key) == session_id:
            live_snap = self._session_mode_snapshot(scope_key)
            live_modes = live_snap.get("modes")
            if isinstance(live_modes, dict) and str(live_modes.get("currentModeId") or "").strip():
                mode_result["mode_id"] = str(live_modes["currentModeId"]).strip()
            elif isinstance(live_snap.get("currentModeId"), str) and live_snap["currentModeId"].strip():
                mode_result["mode_id"] = live_snap["currentModeId"].strip()
            mode_result["config_options"] = self.tracker.session_config_options(scope_key)
        return mode_result

    async def set_session_config(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
    ) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_config_option 并按传输层接收序刷新配置选项状态。"""
        connection = self.connection
        session_id = self._open_sessions.get(scope_key)
        if connection is None or connection.failure is not None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        cfg_id_clean = config_id.strip()
        payload: Dict[str, Any] = {
            "sessionId": session_id,
            "configId": config_id,
            "value": value,
        }
        if isinstance(value, bool):
            payload["type"] = "boolean"
        pre_direct_revs = dict(self._scope_channel_direct_revs.get(scope_key, {}))
        resp, resp_wire_seq = await self._request_mode_switch_with_seq(
            connection,
            "session/set_config_option",
            payload,
            self.config.acp_timeout,
        )
        if self.connection is not connection or self._open_sessions.get(scope_key) != session_id:
            raise ValueError("目标 ACP 会话在切换期间已变更或重置，请刷新后重试。")

        def _is_channel_fresh(ch_key: Tuple[str, str]) -> bool:
            if resp_wire_seq is None:
                return True
            live_wire, live_direct, _live_total = self._scope_channel_ver(scope_key, ch_key)
            return live_wire <= resp_wire_seq and live_direct == pre_direct_revs.get(ch_key, 0)

        target_fresh = _is_channel_fresh(("config", cfg_id_clean))
        mode_fresh = _is_channel_fresh(("mode", ""))
        cfg_touched: List[Tuple[str, str]] = []
        if isinstance(resp, dict) and mode_fresh:
            resp_top_mode = (
                resp["currentModeId"].strip()
                if isinstance(resp.get("currentModeId"), str) and resp["currentModeId"].strip()
                else None
            )
            if isinstance(resp.get("modes"), dict):
                self._record_and_sync_modes(scope_key, resp["modes"], top_current_mode_id=resp_top_mode)
                cfg_touched.append(("mode", ""))
            elif resp_top_mode is not None:
                self.tracker.update_current_mode(scope_key, resp_top_mode)
                self._record_raw_mode_state(scope_key, top_current_mode_id=resp_top_mode)
                cfg_touched.append(("mode", ""))
        updated_options: Optional[List[Dict[str, Any]]] = None
        actual_value: Union[str, bool] = value
        if isinstance(resp, dict) and isinstance(resp.get("configOptions"), list):
            updated_options, full_touched = self._apply_full_config_options_with_freshness(
                scope_key,
                resp["configOptions"],
                _is_channel_fresh,
            )
            cfg_touched.extend(full_touched)
        elif target_fresh:
            if isinstance(resp, dict) and ("currentValue" in resp or "value" in resp):
                raw_v = resp.get("currentValue") if "currentValue" in resp else resp.get("value")
                eff_val: Union[str, bool] = raw_v if isinstance(raw_v, (str, bool)) else value
            else:
                eff_val = value
            if self._apply_scalar_config_update_if_present(scope_key, config_id, eff_val):
                actual_value = eff_val
                cfg_touched.append(("config", cfg_id_clean))
        if cfg_touched:
            self._bump_scope_channel_rev(scope_key, cfg_touched, wire_seq=resp_wire_seq or 0)

        live_mode_id: Optional[str] = None
        if self._open_sessions.get(scope_key) == session_id:
            updated_options = self.tracker.session_config_options(scope_key)
            live_snap = self._session_mode_snapshot(scope_key)
            live_modes = live_snap.get("modes")
            if isinstance(live_modes, dict) and str(live_modes.get("currentModeId") or "").strip():
                live_mode_id = str(live_modes["currentModeId"]).strip()
            elif isinstance(live_snap.get("currentModeId"), str) and live_snap["currentModeId"].strip():
                live_mode_id = live_snap["currentModeId"].strip()
            for opt in updated_options:
                if str(opt.get("id") or "").strip() == cfg_id_clean and "current_value" in opt:
                    raw_live_v = opt["current_value"]
                    if isinstance(raw_live_v, (str, bool)):
                        actual_value = raw_live_v
                        break
        result_payload: Dict[str, Any] = {
            "updated": True,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
            "session_id": session_id,
            "config_id": config_id,
            "value": actual_value,
        }
        if updated_options is not None:
            result_payload["config_options"] = updated_options
        if live_mode_id is not None:
            result_payload["mode_id"] = live_mode_id
        return result_payload

    async def _update(self, params: Dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if not isinstance(kind, str):
            return

        meta = params.get("_meta")
        replay_scope = self._replaying_sessions.get(session_id)
        is_replay = (isinstance(meta, dict) and meta.get("isReplay") is True) or (replay_scope is not None)

        # 标准 ACP v1 中 plan_update 的 planId 位于 update.plan.planId，plan_removed 位于 update.planId。
        plan_obj_for_id = update.get("plan")
        nested_plan_id = plan_obj_for_id.get("planId") if isinstance(plan_obj_for_id, dict) else None
        top_plan_id = update.get("planId")
        plan_id = (
            nested_plan_id
            if isinstance(nested_plan_id, str) and nested_plan_id.strip()
            else (top_plan_id if isinstance(top_plan_id, str) and top_plan_id.strip() else None)
        )

        if session_id in self._abandoned_sessions:
            return
        scope_key = self._session_to_scope.get(session_id) or (replay_scope if is_replay else None)
        if scope_key is None:
            return
        chat_id = self.chat_id_for_scope(scope_key)

        # 回放期间屏蔽历史消息/思考/工具流，防止 session/load 重复写入 rollout 或干扰在途计时；
        # 但仍允许静默刷新 plan 与 usage 状态。
        if is_replay:
            if kind == "plan" and isinstance(update.get("entries"), list):
                self.tracker.update_plan(scope_key, update["entries"], plan_id=plan_id)
            elif kind == "plan_update":
                plan_obj = update.get("plan")
                if isinstance(plan_obj, dict):
                    if plan_obj.get("type") == "items" and isinstance(plan_obj.get("entries"), list):
                        self.tracker.update_plan(scope_key, plan_obj["entries"], plan_id=plan_id)
                    elif plan_obj.get("type") == "markdown" and isinstance(plan_obj.get("content"), str):
                        self.tracker.update_plan_markdown(scope_key, plan_obj["content"], plan_id=plan_id)
            elif kind == "plan_removed":
                self.tracker.clear_plan(scope_key, plan_id=plan_id)
            elif kind == "usage_update":
                self.tracker.note_usage(scope_key, update)
            elif kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
                self.tracker.update_current_mode(scope_key, update["currentModeId"])
                self._record_raw_mode_state(scope_key, current_mode_id=update["currentModeId"])
                self._bump_scope_channel_rev(scope_key, [("mode", "")], wire_seq=self._active_wire_update_seq())
            elif kind == "config_option_update" and isinstance(update.get("configOptions"), list):
                _replay_opts, upd_chans = self._apply_full_config_options_with_freshness(
                    scope_key, update["configOptions"]
                )
                self._bump_scope_channel_rev(scope_key, upd_chans, wire_seq=self._active_wire_update_seq())
            return

        if kind in {"agent_message_chunk", "agent_thought_chunk", "agent_message", "agent_thought"}:
            content = update.get("content")
            is_thought = kind in {"agent_thought_chunk", "agent_thought"}
            text_value = self._extract_block_text(content)
            if text_value:
                self.tracker.note_activity(scope_key)
                self._pulse_prompt_activity(scope_key)
                if is_thought:
                    self.tracker.note_thought(scope_key, text_value)
                meta_item = ContextItemMeta.create(logical_turn_id=str(update.get("messageId", session_id)))
                # 流式片段必须原样保存；完整响应的归一化会吞掉片段间的空格和换行。
                items: List[ContextItem] = [
                    ReasoningItem(
                        meta=meta_item,
                        text_parts=(text_value,),
                        representation=ReasoningRepresentation.RAW_TEXT,
                    )
                    if is_thought
                    else AssistantMessageItem(meta=meta_item, parts=(ContextTextPart(text_value),))
                ]
            elif isinstance(content, dict) and content.get("type") == "image":
                self.tracker.note_activity(scope_key)
                self._pulse_prompt_activity(scope_key)
                items = [
                    ContextItemBuilder()
                    .set_role(RoleType.Assistant)
                    .add_image_content(content["mimeType"].split("/")[-1], content["data"])
                    .build()
                ]
            else:
                return
            record = await self.record("step", items, scope_key=scope_key, chat_id=chat_id)
            if text_value:
                stream_kind = "agent_thought_chunk" if is_thought else "agent_message_chunk"
                message_key = f"{scope_key}:{stream_kind}:{update.get('messageId') or session_id}"
                await self.history.append(record, stream_key=message_key)
            else:
                await self.history.append(record)
        elif kind in {"tool_call", "tool_call_update"}:
            self._pulse_prompt_activity(scope_key)
            merged_tool = self._record_tracked_tool_call(session_id, update)
            call_id = str(update.get("toolCallId") or merged_tool.get("toolCallId") or "")
            status = str(merged_tool.get("status") or "pending")
            title = str(merged_tool.get("title") or call_id)
            self.tracker.note_tool_update(scope_key, title=title, status=status, call_id=call_id)
            item = ProviderActivityItem(
                meta=ContextItemMeta.create(),
                action_type="tool",
                call_id=call_id,
                display_summary=title,
                provider_type="acp",
                status=status,
            )
            record = await self.record("step", [item], scope_key=scope_key, chat_id=chat_id)
            raw = record["items"][0]
            if kind == "tool_call":
                raw["tool_call"] = {"func_name": title, "args": update.get("rawInput", {})}
            else:
                raw.update(
                    tool_name=title,
                    success=status != "failed",
                    output=_bound_tool_output(update.get("rawOutput", update.get("content", update))),
                )
                # 使用现有 WebUI 的结果卡片，但不把外部协议事件误当成本体函数调用。
                raw["display_kind"] = "tool_result"
            await self.history.append(record)
        elif kind == "plan":
            raw_entries = update.get("entries")
            if not isinstance(raw_entries, list):
                return
            changed_plan = self.tracker.update_plan(scope_key, raw_entries, plan_id=plan_id)
            if changed_plan is None:
                return
            self._pulse_prompt_activity(scope_key)
            await self._record_plan_change(scope_key, session_id, chat_id, changed_plan)
        elif kind == "plan_update":
            plan_obj = update.get("plan")
            if not isinstance(plan_obj, dict):
                return
            changed_plan = None
            if plan_obj.get("type") == "items" and isinstance(plan_obj.get("entries"), list):
                changed_plan = self.tracker.update_plan(scope_key, plan_obj["entries"], plan_id=plan_id)
            elif plan_obj.get("type") == "markdown" and isinstance(plan_obj.get("content"), str):
                changed_plan = self.tracker.update_plan_markdown(scope_key, plan_obj["content"], plan_id=plan_id)
            if changed_plan is None:
                return
            self._pulse_prompt_activity(scope_key)
            await self._record_plan_change(scope_key, session_id, chat_id, changed_plan)
        elif kind == "plan_removed":
            if self.tracker.clear_plan(scope_key, plan_id=plan_id):
                self._pulse_prompt_activity(scope_key)
                await self._record_plan_change(scope_key, session_id, chat_id, [])
        elif kind == "usage_update":
            # usage_update 属于统计元数据，不重置无进展看门狗。
            self.tracker.note_usage(scope_key, update)
        elif kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
            new_mode = update["currentModeId"]
            self.tracker.update_current_mode(scope_key, new_mode)
            self._record_raw_mode_state(scope_key, current_mode_id=new_mode)
            self._bump_scope_channel_rev(scope_key, [("mode", "")], wire_seq=self._active_wire_update_seq())
        elif kind == "config_option_update" and isinstance(update.get("configOptions"), list):
            _live_opts, live_cfg_chans = self._apply_full_config_options_with_freshness(
                scope_key, update["configOptions"]
            )
            self._bump_scope_channel_rev(scope_key, live_cfg_chans, wire_seq=self._active_wire_update_seq())
        elif kind in ACP_PROMPT_ACTIVITY_UPDATES:
            self.tracker.note_activity(scope_key)
            self._pulse_prompt_activity(scope_key)

    @staticmethod
    async def _await_prompt_with_watchdogs(
        task: asyncio.Task[Any],
        *,
        activity_event: asyncio.Event,
        turn_timeout: float,
        idle_timeout: float,
        idle_paused: Optional[Callable[[], bool]] = None,
        approval_timeout: float = 0,
    ) -> Tuple[Any, Optional[str]]:
        """等待单轮 session/prompt 完成，同时监测执行总超时、无进展超时与人工审批等待超时。"""
        if turn_timeout <= 0 and idle_timeout <= 0 and approval_timeout <= 0:
            return await asyncio.shield(task), None
        loop = asyncio.get_running_loop()
        remaining_turn: Optional[float] = float(turn_timeout) if turn_timeout > 0 else None
        remaining_idle: Optional[float] = float(idle_timeout) if idle_timeout > 0 else None
        remaining_approval: Optional[float] = float(approval_timeout) if approval_timeout > 0 else None
        while not task.done():
            paused_before = bool(idle_paused is not None and idle_paused())
            if paused_before:
                if remaining_approval is not None and remaining_approval <= 0:
                    return None, "approval"
                if remaining_idle is not None:
                    remaining_idle = float(idle_timeout)
                step_timeout: Optional[float] = (
                    min(0.5, max(0.0, remaining_approval)) if remaining_approval is not None else 0.5
                )
            else:
                if remaining_turn is not None and remaining_turn <= 0:
                    return None, "turn"
                if remaining_idle is not None and remaining_idle <= 0:
                    return None, "idle"
                waits: List[float] = []
                if remaining_turn is not None:
                    waits.append(max(0.0, remaining_turn))
                if remaining_idle is not None:
                    waits.append(max(0.0, remaining_idle))
                step_timeout = min(waits) if waits else 0.5

            wait_started = loop.time()
            activity_event.clear()
            activity_waiter = asyncio.create_task(activity_event.wait())
            try:
                done, _pending = await asyncio.wait(
                    {task, activity_waiter},
                    timeout=step_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not activity_waiter.done():
                    activity_waiter.cancel()
                await asyncio.gather(activity_waiter, return_exceptions=True)

            if task in done:
                return task.result(), None

            elapsed = max(0.0, loop.time() - wait_started)
            paused_after = bool(idle_paused is not None and idle_paused())
            if not paused_before:
                if remaining_turn is not None:
                    remaining_turn -= elapsed
                if paused_after:
                    if remaining_idle is not None:
                        remaining_idle = float(idle_timeout)
                elif remaining_idle is not None:
                    remaining_idle -= elapsed
            else:
                if remaining_approval is not None:
                    remaining_approval -= elapsed
                if remaining_idle is not None:
                    remaining_idle = float(idle_timeout)

            if paused_before and remaining_approval is not None and remaining_approval <= 0:
                return None, "approval"

            if not paused_before and remaining_turn is not None and remaining_turn <= 0:
                return None, "turn"

            if activity_waiter in done and remaining_idle is not None:
                remaining_idle = float(idle_timeout)
                continue

            if not paused_after:
                if remaining_turn is not None and remaining_turn <= 0:
                    return None, "turn"
                if remaining_idle is not None and remaining_idle <= 0:
                    return None, "idle"
        return task.result(), None

    def _detach_abandoned_session(self, scope_key: str, session_id: str) -> None:
        """彻底摘除未确认取消的失控会话（内存映射与持久化 session_id），禁止后续回合复用并继续计入远端容量。"""
        self._abandoned_sessions.add(session_id)
        self._unclosed_remote_sessions.add(session_id)
        self._open_sessions.pop(scope_key, None)
        self._session_to_scope.pop(session_id, None)
        self._clear_session_tool_state(session_id)
        if self._connected_session_id == session_id:
            self._connected_session_id = next(reversed(self._open_sessions.values()), None)
        if scope_key == SHARED_SCOPE_KEY:
            if self.backend_state.get("session_id") == session_id:
                self.backend_state.pop("session_id", None)
                self.backend_state.pop("policy", None)
                self.backend_state.pop("auto_mode_negotiated", None)
                self.backend_state.pop("persistent_allow_policy", None)
        else:
            sessions = self.backend_state.get("sessions")
            if isinstance(sessions, dict):
                entry = sessions.get(scope_key)
                if isinstance(entry, dict) and entry.get("session_id") == session_id:
                    entry.pop("session_id", None)
                    entry.pop("policy", None)
                    entry.pop("auto_mode_negotiated", None)
                    entry.pop("persistent_allow_policy", None)
        self._clear_scope_mode_state(scope_key)
        self.tracker.bind_session(scope_key, None)

    async def _run_cancel_prompt(
        self,
        scope_key: str,
        session_id: str,
        prompt: asyncio.Task[Any],
        *,
        turn_token: Optional[str] = None,
    ) -> bool:
        if turn_token is not None:
            self._cancelling_turn_tokens.add(turn_token)
        self._cancel_scope_permissions(scope_key)
        connection = self.connection
        if connection is None:
            self._detach_abandoned_session(scope_key, session_id)
            self._record_turn_cancel_result(turn_token, False, session_detached=True)
            await self.save()
            return False
        grace = min(self.config.acp_timeout, 2) if self.service._closing else self.config.acp_timeout
        try:
            cancel_send_timeout = min(max(grace, 0.2), 2.0)
            if isinstance(ACPConnection, type) and isinstance(connection, ACPConnection):
                await connection.notify("session/cancel", {"sessionId": session_id}, timeout=cancel_send_timeout)
            else:
                await asyncio.wait_for(
                    connection.notify("session/cancel", {"sessionId": session_id}),
                    cancel_send_timeout,
                )
            prompt_result = await asyncio.wait_for(asyncio.shield(prompt), grace)
            # 依据 ACP v1，仅当对端明确返回 stopReason == 'cancelled' 时计作取消已确认。
            acknowledged = isinstance(prompt_result, dict) and prompt_result.get("stopReason") == "cancelled"
            self._record_turn_cancel_result(turn_token, acknowledged, session_detached=False)
            return acknowledged
        except ACPRequestError:
            self._record_turn_cancel_result(turn_token, False, session_detached=False)
            return False
        except (asyncio.TimeoutError, ConnectionError, RuntimeError):
            self._record_turn_cancel_result(turn_token, False, session_detached=True)
            self._detach_abandoned_session(scope_key, session_id)
            async with self._connect_lock:
                other_active = any(s != scope_key for s in self._active_scopes)
                if self.connection is connection and (not other_active or self.service._closing):
                    resumable = resolve_resume_method(self.capabilities) is not None
                    self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                    await self._recycle_transport_locked()
            await self.save()
            logger.warning(
                "ACP 会话未在 %.1fs 内确认取消，已摘除会话绑定且保持全局队列可用: scope=%s session=%s",
                grace,
                scope_key,
                session_id,
            )
            return False

    async def _cancel_prompt(
        self,
        scope_key: str,
        session_id: str,
        prompt: asyncio.Task[Any],
        *,
        turn_token: Optional[str] = None,
    ) -> bool:
        """同一回合的看门狗与手动取消共用单次清理协程与同一份确认结果，避免二次取消打断清理。"""
        if not turn_token:
            return await self._run_cancel_prompt(scope_key, session_id, prompt, turn_token=None)
        cancel_task = self._turn_cancel_tasks.get(turn_token)
        if cancel_task is None:
            cancel_task = asyncio.create_task(
                self._run_cancel_prompt(scope_key, session_id, prompt, turn_token=turn_token),
                name=f"agent.acp.cancel.{scope_key[:12]}",
            )
            self._turn_cancel_tasks[turn_token] = cancel_task
        return await asyncio.shield(cancel_task)

    async def _drain_uncertain_pending(self, scope_key: str) -> Set[str]:
        """清理上次进程中断遗留的同会话在途标记，防止重发不确定结果的历史任务。"""
        drained_ids: Set[str] = set()
        keys_to_clear = [key for key in (scope_key, _LEGACY_PENDING_KEY) if key in self.pending_turns]
        if not keys_to_clear:
            return drained_ids
        for key in keys_to_clear:
            entry = self.pending_turns.pop(key)
            for item_id in entry.get("input_ids", []):
                if isinstance(item_id, str):
                    drained_ids.add(item_id)
        if drained_ids:
            self.inbox = [record for record in self.inbox if record["id"] not in drained_ids]
        warning = (
            ContextItemBuilder()
            .add_text_content(
                "上次 ACP 回合在进程中断前未确认结束，执行结果未知，未重发原任务。请检查外部会话及原桌面操作 ID。",
            )
            .build()
        )
        await self.history.append(
            await self.record("step", [warning], scope_key=scope_key, chat_id=self.chat_id_for_scope(scope_key))
        )
        await self.save()
        return drained_ids

    def _can_schedule_scope(self, scope_key: str, busy_scopes: Set[str]) -> bool:
        """检查在当前远端会话占用与已准入待建名额下是否能安全调度 scope_key，避免超收或暂停全局队列。"""
        if not self.uses_per_chat_sessions:
            return True
        if self._recycling_task is not None:
            return False
        all_busy = set(busy_scopes) | self._active_scopes
        active_open = {s for s in self._open_sessions if s in all_busy}
        pending_new = {s for s in all_busy if s not in self._open_sessions}
        if self.connection is not None and self.connection.failure is not None:
            return not active_open and not pending_new
        if scope_key in self._open_sessions:
            return True
        max_sessions = max(1, self.config.max_chat_sessions)
        saved_entry = (
            self.backend_state.get("sessions", {}).get(scope_key)
            if scope_key != SHARED_SCOPE_KEY
            else self.backend_state
        )
        saved_sid = saved_entry.get("session_id") if isinstance(saved_entry, dict) else None
        if isinstance(saved_sid, str) and saved_sid:
            reaper = self._reaping_saved_sids.get(saved_sid)
            if reaper is not None and not reaper.done():
                # 该 SID 仍有未决的迟到恢复/关闭收尾在进行，等待关闭完成后再允许调度重绑。
                return False
            if saved_sid in self._abandoned_sessions:
                # 该作用域保存的 SID 在当前连接已被标记放弃：仅在无活跃兄弟可回收连接时准入。
                return not active_open and not pending_new
        reusing_unclosed = (
            isinstance(saved_sid, str)
            and bool(saved_sid)
            and saved_sid in self._unclosed_remote_sessions
            and saved_sid not in self._abandoned_sessions
        )
        unclosed_other_count = len(self._unclosed_remote_sessions) - (1 if reusing_unclosed else 0)
        unaccounted_remote = unclosed_other_count + len(self._pending_open_slots)
        occupied = len(self._open_sessions) + unaccounted_remote + len(pending_new)
        if occupied < max_sessions:
            return True
        if not active_open and not pending_new:
            # 无活跃兄弟或已准入新会话：可安全驱逐空闲会话或回收连接。
            return True
        if self.connection is None:
            return False
        supports_close = "close" in self.capabilities.get("sessionCapabilities", {})
        if not supports_close:
            # 对端不支持 session/close 且存在活跃兄弟会话，无法安全释放远端名额；保持排队等待。
            return False
        idle_count = len(self._open_sessions) - len(active_open)
        non_evictable = len(active_open) + len(pending_new) + unaccounted_remote
        return idle_count > 0 and non_evictable < max_sessions

    def _scope_needs_drain_barrier(self, scope_key: str, busy_scopes: Set[str]) -> bool:
        """若较早排队的会话因活跃兄弟占槽/待回收连接而被阻塞，激活排空栅栏阻止后来消息插队造成饥饿。"""
        if not self.uses_per_chat_sessions or self._recycling_task is not None:
            return False
        all_busy = set(busy_scopes) | self._active_scopes
        if scope_key in all_busy:
            return False
        return bool(all_busy) and not self._can_schedule_scope(scope_key, busy_scopes)

    def select_next_runnable_batch(
        self,
        *,
        busy_scopes: Set[str],
        excluded_scopes: Optional[Set[str]] = None,
    ) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        skipped = set(excluded_scopes) if excluded_scopes else set()
        if not self.uses_per_chat_sessions:
            return select_next_runnable_batch(
                self.inbox,
                busy_scopes=set(busy_scopes) | skipped,
                scope_resolver=self.scope_key_for,
                uses_per_chat=False,
            )
        effective_busy = set(busy_scopes) | skipped
        seen_scopes: Set[str] = set()
        for rec in self.inbox:
            candidate_scope = _resolve_record_scope(rec, self.scope_key_for, uses_per_chat=True)
            if candidate_scope in seen_scopes:
                continue
            seen_scopes.add(candidate_scope)
            if candidate_scope in effective_busy or candidate_scope in self._active_scopes:
                effective_busy.add(candidate_scope)
                continue
            if not self._can_schedule_scope(candidate_scope, busy_scopes):
                if self._scope_needs_drain_barrier(candidate_scope, busy_scopes):
                    # 存在更早排队的会话等待当前活跃回合排空以回收连接或腾出名额：拒绝后续已打开会话插队。
                    return None
                effective_busy.add(candidate_scope)
                continue
            break
        return select_next_runnable_batch(
            self.inbox,
            busy_scopes=effective_busy,
            scope_resolver=self.scope_key_for,
            uses_per_chat=True,
        )

    async def run_turn(self) -> None:
        selected = self.select_next_runnable_batch(busy_scopes=set(self._active_scopes))
        if selected is None:
            return
        scope_key, batch = selected
        await self.run_batch(scope_key, batch)

    async def run_batch(
        self,
        scope_key: str,
        batch: List[Dict[str, Any]],
        *,
        turn_token: Optional[str] = None,
    ) -> None:
        resolved_token = turn_token or self._scope_turn_tokens.get(scope_key) or uuid4().hex
        self._active_scopes.add(scope_key)
        self.register_scope_turn(scope_key, resolved_token)
        task_ids: List[str] = []
        finished_recorded = False
        try:
            drained = await self._drain_uncertain_pending(scope_key)
            if drained:
                batch = [record for record in batch if record["id"] not in drained]
            if not batch:
                return
            origin = str(batch[0].get("reply_to", ""))
            session_id = await self.connect(scope_key)
            entry = self._session_record(scope_key)
            policy = await asyncio.to_thread(self.service.policy)
            policy_key = hashlib.sha256(policy.encode()).hexdigest()

            while True:
                live_inbox_ids = {rec["id"] for rec in self.inbox}
                batch = [rec for rec in batch if rec["id"] in live_inbox_ids]
                if not batch:
                    return
                origin = str(batch[0].get("reply_to", ""))
                items = await asyncio.to_thread(
                    self.history.unpack, [item for record in batch for item in record["items"]]
                )
                context_text = await self.service.context()
                # 异步准备完成后先原子复核 inbox，再校验图片能力并认领，防止已取消的图片任务触发全局暂停。
                current_inbox_ids = {rec["id"] for rec in self.inbox}
                remaining = [rec for rec in batch if rec["id"] in current_inbox_ids]
                if len(remaining) != len(batch):
                    batch = remaining
                    if not batch:
                        return
                    continue

                prompt: List[Dict[str, Any]] = []
                # ACP prompt 传递接入说明，不冒充外部 harness 的系统消息。
                # 按会话分别记录内容哈希，确保新会话和资料变更后都能收到最新说明。
                if entry.get("policy") != policy_key:
                    prompt.append({"type": "text", "text": policy})
                prompt.append({"type": "text", "text": context_text})
                for item in items:
                    if not isinstance(
                        item, (SystemMessageItem, UserMessageItem, AssistantMessageItem, FunctionCallOutputItem)
                    ):
                        raise TypeError(f"ACP 输入不支持的上下文项: {type(item).__name__}")
                    for part in item.parts:
                        if isinstance(part, ContextImagePart):
                            if not self.capabilities.get("promptCapabilities", {}).get("image", False):
                                raise ValueError("ACP 当前模型路由未声明图片输入能力，任务保留在队列中")
                            prompt.append(
                                {"type": "image", "data": part.image_base64, "mimeType": "image/" + part.image_format}
                            )
                        elif isinstance(part, ContextTextPart):
                            prompt.append({"type": "text", "text": part.text})

                task_ids = [record["id"] for record in batch]
                claimed_ids = set(task_ids)
                self.inbox = [rec for rec in self.inbox if rec["id"] not in claimed_ids]
                self._record_turn_claimed_tasks(resolved_token, task_ids)
                self.pending_turns[scope_key] = {"input_ids": list(task_ids), "chat_id": origin}
                self.tracker.mark_running(scope_key, origin, task_ids, session_id)
                break

            try:
                await self.save()
                for record in batch:
                    if "scope_key" not in record:
                        record["scope_key"] = scope_key
                    if origin and "chat_id" not in record:
                        record["chat_id"] = origin
                    await self.history.append(record)

                connection = self.connection
                if connection is None:
                    raise RuntimeError("ACP 连接未就绪")
            except asyncio.CancelledError:
                # 批次已从 inbox 认领但尚未发出 session/prompt：清理 pending 并按 cancelled 收口，不留脏状态。
                self.backend_state["stop_reason"] = "cancelled"
                self.pending_turns.pop(scope_key, None)
                self.tracker.mark_finished(
                    scope_key,
                    task_ids,
                    status="cancelled",
                    stop_reason="cancelled",
                    error="任务已取消",
                )
                finished_recorded = True
                await self.save()
                raise
            turn_timeout = self.config.acp_turn_timeout
            idle_timeout = self.config.acp_idle_timeout
            approval_timeout = self.config.acp_approval_timeout
            activity_event = asyncio.Event()
            self._scope_activity_events[scope_key] = activity_event
            task = asyncio.create_task(
                connection.request("session/prompt", {"sessionId": session_id, "prompt": prompt}),
                name=f"agent.acp.prompt.{scope_key[:12]}",
            )
            self._prompt_active_tokens[scope_key] = resolved_token
            try:
                result, timeout_reason = await self._await_prompt_with_watchdogs(
                    task,
                    activity_event=activity_event,
                    turn_timeout=turn_timeout,
                    idle_timeout=idle_timeout,
                    idle_paused=lambda sk=scope_key: self.tracker.has_pending_permissions(sk),
                    approval_timeout=approval_timeout,
                )
                if timeout_reason is not None:
                    try:
                        await self._cancel_prompt(scope_key, session_id, task, turn_token=resolved_token)
                    except Exception:
                        logger.warning(
                            "ACP 超时后取消未确认: scope=%s reason=%s", scope_key, timeout_reason, exc_info=True
                        )
                    _ack, detached = self.read_turn_cancel_outcome(resolved_token)
                    if not detached:
                        entry["policy"] = policy_key
                    self.backend_state["stop_reason"] = "timeout"
                    self.pending_turns.pop(scope_key, None)
                    if timeout_reason == "approval":
                        timeout_error = (
                            f"等待 WebUI 权限审批超过 {approval_timeout:g}s 超时，"
                            "已发送 session/cancel 中止本轮任务并释放队列槽位"
                        )
                    elif timeout_reason == "idle":
                        timeout_error = (
                            f"外接 Agent 连续无真实进展超过 {idle_timeout:g}s，已发送 session/cancel 中止本轮任务"
                        )
                    else:
                        timeout_error = (
                            f"外接 Agent 单轮执行超过 {turn_timeout:g}s 超时，已发送 session/cancel 中止本轮任务"
                        )
                    self.tracker.mark_finished(
                        scope_key,
                        task_ids,
                        status="timed_out",
                        stop_reason="timeout",
                        error=timeout_error,
                    )
                    finished_recorded = True
                    await self.save()
                    raise AgentTurnError(timeout_error, batch, scope_key=scope_key)
            except ACPRequestError as exc:
                # 对端已明确结束此请求；保留部分输出，不把失败回合当作在途任务重放。
                self.backend_state["stop_reason"] = "error"
                self.pending_turns.pop(scope_key, None)
                self.tracker.mark_finished(scope_key, task_ids, status="failed", stop_reason="error", error=str(exc))
                finished_recorded = True
                await self.save()
                raise AgentTurnError(str(exc), batch, scope_key=scope_key) from exc
            except asyncio.CancelledError:
                await self._cancel_prompt(scope_key, session_id, task, turn_token=resolved_token)
                _ack, detached = self.read_turn_cancel_outcome(resolved_token)
                if not detached:
                    entry["policy"] = policy_key
                self.backend_state["stop_reason"] = "cancelled"
                self.pending_turns.pop(scope_key, None)
                self.tracker.mark_finished(
                    scope_key,
                    task_ids,
                    status="cancelled",
                    stop_reason="cancelled",
                    error="任务已取消",
                )
                finished_recorded = True
                await self.save()
                raise
            finally:
                if self._prompt_active_tokens.get(scope_key) == resolved_token:
                    self._prompt_active_tokens.pop(scope_key, None)
                self._scope_activity_events.pop(scope_key, None)
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            entry["policy"] = policy_key
            entry["updated_at"] = time.time()
            self.backend_state["stop_reason"] = result["stopReason"]
            self.pending_turns.pop(scope_key, None)
            await self.save()
            if result["stopReason"] != "end_turn":
                # 已收到最终回执，保留输出并清除在途标记；报告单轮失败，不重发原任务。
                stop_error = f"外接 Agent 未正常完成：{result['stopReason']}，已有输出已保留，原任务不会自动重发"
                self.tracker.mark_finished(
                    scope_key,
                    task_ids,
                    status="failed",
                    stop_reason=result["stopReason"],
                    error=stop_error,
                )
                finished_recorded = True
                raise AgentTurnError(stop_error, batch, scope_key=scope_key)
            self.tracker.mark_finished(scope_key, task_ids, status="completed", stop_reason="end_turn")
            finished_recorded = True
        except BaseException as exc:
            if task_ids and not finished_recorded:
                self.tracker.mark_finished(scope_key, task_ids, status="failed", error=str(exc))
            raise
        finally:
            self._active_scopes.discard(scope_key)
            cancel_task = self._turn_cancel_tasks.pop(resolved_token, None)
            if cancel_task is not None and not cancel_task.done():
                await asyncio.gather(cancel_task, return_exceptions=True)
            self.clear_scope_turn(scope_key, resolved_token)
            await self.history.flush()

    def remove_unclaimed_batch(self, task_ids: Sequence[str]) -> List[str]:
        """同步移除显式取消回合尚未从 inbox 认领的原批次任务并标为 cancelled，保留后来新入队任务。"""
        target_ids = {tid for tid in task_ids if isinstance(tid, str) and tid}
        if not target_ids:
            return []
        removed: List[str] = []
        remaining: List[Dict[str, Any]] = []
        for record in self.inbox:
            rec_id = str(record.get("id") or "")
            if rec_id in target_ids:
                removed.append(rec_id)
                self.tracker.mark_queued_cancelled(rec_id)
            else:
                remaining.append(record)
        if removed:
            self.inbox = remaining
        return removed

    def pop_queued_task(self, task_id: str, *, chat_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """同步从待处理队列移除单条任务并标为 cancelled（不含异步落盘，供调用方原子更新批次索引后再 save）。"""
        target_record: Optional[Dict[str, Any]] = None
        for record in self.inbox:
            if record.get("id") == task_id:
                target_record = record
                break
        if target_record is None:
            return None
        origin = str(target_record.get("reply_to", ""))
        resolved_scope = _resolve_record_scope(
            target_record, self.scope_key_for, uses_per_chat=self.uses_per_chat_sessions
        )
        if chat_id is not None and origin != chat_id:
            raise PermissionError("普通聊天只能取消当前聊天发起的任务。")
        self.inbox.remove(target_record)
        self.tracker.mark_queued_cancelled(task_id)
        return {
            "cancelled": True,
            "stage": "queued",
            "task_id": task_id,
            "scope_key": resolved_scope,
            "chat_id": origin,
        }

    async def cancel_queued(self, task_id: str, *, chat_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """从待处理队列中移除指定任务并记录取消状态。"""
        result = self.pop_queued_task(task_id, chat_id=chat_id)
        if result is not None:
            await self.save()
        return result

    async def reset_scope(self, scope_key: str) -> Dict[str, Any]:
        """显式重置指定会话的外部 ACP 绑定，使下一轮任务开启全新外部会话。"""
        async with self._connect_lock:
            previous_sid = self._open_sessions.pop(scope_key, None)
            was_open_on_connection = previous_sid is not None
            if previous_sid is not None:
                self._session_to_scope.pop(previous_sid, None)
                if self._connected_session_id == previous_sid:
                    self._connected_session_id = next(reversed(self._open_sessions.values()), None)
            if scope_key == SHARED_SCOPE_KEY:
                stored = self.backend_state.pop("session_id", None)
                if previous_sid is None and isinstance(stored, str):
                    previous_sid = stored
                self.backend_state.pop("policy", None)
                self.backend_state.pop("auto_mode_negotiated", None)
            else:
                sessions = self.backend_state.get("sessions")
                if isinstance(sessions, dict):
                    removed = sessions.pop(scope_key, None)
                    if previous_sid is None and isinstance(removed, dict):
                        stored = removed.get("session_id")
                        if isinstance(stored, str):
                            previous_sid = stored
            self._cancel_scope_permissions(scope_key)
            if previous_sid is not None:
                self._replaying_sessions.pop(previous_sid, None)
                self._abandoned_sessions.add(previous_sid)
                self._clear_session_tool_state(previous_sid)
                if was_open_on_connection and self.connection is not None:
                    # 移出 _open_sessions 的当下即先计入未关闭远端占用，即使 session/close 中途被取消也不丢失容量会计。
                    self._unclosed_remote_sessions.add(previous_sid)
            self._last_scope_turn_tokens.pop(scope_key, None)
            self._prompt_active_tokens.pop(scope_key, None)
            self.pending_turns.pop(scope_key, None)
            self._clear_scope_mode_state(scope_key)
            self.tracker.clear_scope(scope_key)
            connection = self.connection
            if (
                previous_sid is not None
                and connection is not None
                and connection.failure is None
                and "close" in self.capabilities.get("sessionCapabilities", {})
            ):
                try:
                    await connection.request(
                        "session/close",
                        {"sessionId": previous_sid},
                        min(self.config.acp_timeout, 2),
                    )
                    if self.connection is connection:
                        self._unclosed_remote_sessions.discard(previous_sid)
                        self.service._wake.set()
                except Exception:
                    logger.debug("重置会话时关闭外部 ACP 会话失败: session=%s", previous_sid, exc_info=True)
            await self.save()
            self.service._wake.set()
            return {
                "reset": True,
                "scope_key": scope_key,
                "chat_id": self.chat_id_for_scope(scope_key),
                "previous_session_id": previous_sid,
            }

    async def close(self) -> None:
        try:
            await self.history.flush()
        finally:
            if self._recycling_task is not None:
                with suppress(Exception):
                    await asyncio.shield(self._recycling_task)
            for reaper in list(self._pending_open_cleanup_tasks):
                reaper.cancel()
            if self._pending_open_cleanup_tasks:
                await asyncio.gather(*list(self._pending_open_cleanup_tasks), return_exceptions=True)
                self._pending_open_cleanup_tasks.clear()
            connection, mcp = self.connection, self.mcp
            open_sids = list(self._open_sessions.values())
            if self._connected_session_id and self._connected_session_id not in open_sids:
                open_sids.append(self._connected_session_id)
            self._cancel_all_permissions()
            self._open_sessions.clear()
            self._session_to_scope.clear()
            self._active_scopes.clear()
            self._replaying_sessions.clear()
            self._abandoned_sessions.clear()
            self._unclosed_remote_sessions.clear()
            self._pending_open_slots.clear()
            self._reaping_saved_sids.clear()
            self._scope_turn_tokens.clear()
            self._last_scope_turn_tokens.clear()
            self._scope_turn_seq.clear()
            self._prompt_active_tokens.clear()
            self._turn_approval_notified.clear()
            self._cancelling_turn_tokens.clear()
            self._raw_session_mode_meta.clear()
            self._scope_channel_revs.clear()
            self._scope_channel_wire_seqs.clear()
            self._scope_channel_direct_revs.clear()
            self._clear_session_tool_state()
            self._connected_session_id = None
            self._mount = None
            self._recycle_pending = connection is not None

            async def _close_mcp_owned() -> None:
                assert mcp is not None
                await mcp.close()
                if self.mcp is mcp:
                    self.mcp = None

            async def _close_connection_owned() -> None:
                assert connection is not None
                await connection.close(1)
                proc = getattr(connection, "process", None)
                if proc is not None and proc.returncode is None:
                    raise RuntimeError("ACP 旧进程退出未确认，暂不释放连接")
                if self.connection is connection:
                    self.connection = None
                self._recycle_pending = False

            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(self.save)
                if mcp is not None:
                    cleanup.push_async_callback(_close_mcp_owned)
                if connection is not None:
                    cleanup.push_async_callback(_close_connection_owned)
                    if connection.failure is None and "close" in self.capabilities.get("sessionCapabilities", {}):
                        for session_id in open_sids:
                            try:
                                await connection.request(
                                    "session/close",
                                    {"sessionId": session_id},
                                    min(self.config.acp_timeout, 2),
                                )
                            except Exception:
                                logger.debug("关闭 ACP 会话失败: session=%s", session_id, exc_info=True)
