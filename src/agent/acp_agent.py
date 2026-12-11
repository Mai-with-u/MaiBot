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
    PermissionPolicyMode,
    auto_allow_decision,
    describe_all_permissive_channels,
    extract_tracked_permissive_records,
    evaluate_permission_policy,
    extract_changed_paths,
    find_auto_session_mode,
    find_supervised_exit_targets,
    has_conflicting_payload_mode_ids,
    has_exec_evidence,
    has_write_or_exec_evidence,
    higher_permission_policy,
    is_channel_confirmed_supervised,
    is_permissive_session_mode,
    is_persistent_allow_downgraded,
    is_session_confirmed_supervised,
    is_session_in_permissive_mode,
    merge_changed_paths,
    merge_tracked_permissive_records,
    normalize_permission_policy,
    pick_permission_option,
    resolve_tool_kind,
    select_permission_option,
    verify_mode_switch_response,
)
from .history import AgentHistory
from .mcp_server import ToolMCPServer
from .tracker import (
    DIRECT_SCOPE_KEY,
    SHARED_SCOPE_KEY,
    AgentTaskTracker,
    ScopeActivityState,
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


def select_next_runnable_batch(
    inbox: Sequence[Dict[str, Any]],
    *,
    busy_scopes: Set[str],
    scope_resolver: Callable[[str], str],
) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    """选择首个非忙碌会话的连续同来源待办批次，避免不同群聊与私聊混入同一轮 prompt。"""
    start_index: Optional[int] = None
    selected_scope = ""
    selected_origin = ""
    for index, record in enumerate(inbox):
        origin = str(record.get("reply_to", ""))
        scope_key = scope_resolver(origin)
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
        if str(record.get("reply_to", "")) != selected_origin:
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
        self._replaying_sessions: Set[str] = set()
        self._abandoned_sessions: Set[str] = set()
        self._unclosed_remote_sessions: Set[str] = set()
        self._pending_open_slots: Set[str] = set()
        self._pending_open_cleanup_tasks: Set[asyncio.Task[None]] = set()
        self._reaping_saved_sids: Dict[str, asyncio.Task[None]] = {}
        self._scope_turn_tokens: Dict[str, str] = {}
        self._last_scope_turn_tokens: Dict[str, str] = {}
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
        self._scope_any_mode_rev: Dict[str, int] = {}
        self._scope_known_config_meta: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._negotiating_sessions: Dict[str, Dict[str, Any]] = {}
        self._in_flight_new_session_opens: int = 0
        self._unclaimed_mode_updates: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._unclaimed_sid_overflowed: bool = False
        self._inflight_save_task: Optional[asyncio.Task[None]] = None
        self._save_write_seq: int = 0
        self._persistent_allow_lock = asyncio.Lock()
        self._persisted_allow_policies: Dict[str, PermissionPolicyMode] = {}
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

    def register_scope_turn(self, scope_key: str, turn_token: str) -> None:
        """同步登记指定会话的当前回合令牌（含最近一次令牌以便刷盘期间读取取消结果）。"""
        self._scope_turn_tokens[scope_key] = turn_token
        self._last_scope_turn_tokens[scope_key] = turn_token

    def clear_scope_turn(self, scope_key: str, turn_token: Optional[str]) -> None:
        """清理已完成或启动前被取消回合的活跃令牌与取消标记。"""
        if turn_token is None:
            return
        self._cancelling_turn_tokens.discard(turn_token)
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
        self._persisted_allow_policies.clear()
        shared_pol = normalize_permission_policy(self.backend_state.get("persistent_allow_policy"))
        if shared_pol in {"approval_required", "auto_accept_edits", "auto", "full_access"}:
            self._persisted_allow_policies[SHARED_SCOPE_KEY] = shared_pol
        sessions_map = self.backend_state.get("sessions")
        if isinstance(sessions_map, dict):
            for sk, rec in sessions_map.items():
                if isinstance(rec, dict):
                    rec_pol = normalize_permission_policy(rec.get("persistent_allow_policy"))
                    if rec_pol in {"approval_required", "auto_accept_edits", "auto", "full_access"}:
                        self._persisted_allow_policies[str(sk)] = rec_pol
        self.tracker.restore_state(self.inbox, self.backend_state, self.scope_key_for)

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
        scope_key = self.scope_key_for(reply_to)
        record = await self.record(kind, [builder.build()], scope_key=scope_key, chat_id=reply_to)
        if reply_to:
            record["reply_to"] = reply_to
        self.inbox.append(record)
        self.tracker.register_queued(record["id"], scope_key, reply_to, text)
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
        self._negotiating_sessions.clear()
        self._unclaimed_mode_updates.clear()
        self._unclaimed_sid_overflowed = False
        self._scope_channel_wire_seqs.clear()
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
        """在收到权限请求当下同步捕获 (connection, session_id, scope_key, turn_token)，防止陈旧失败回调误伤新回合。"""
        session_id = str(params.get("sessionId") or "").strip()
        captured_scope = self._session_to_scope.get(session_id) if session_id else None
        captured_token = self._scope_turn_tokens.get(captured_scope) if captured_scope is not None else None

        async def _on_failure(reason: str) -> None:
            await self._handle_permission_delivery_failed(
                session_id,
                reason,
                expected_connection=connection,
                expected_scope=captured_scope,
                expected_turn_token=captured_token,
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
        strict_turn_match: bool = False,
    ) -> None:
        """审批回执因写锁长时间竞争无法送达时，按捕获的连接/作用域/回合令牌精确处置，不误伤新回合也不丢容量计数。"""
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

        current_token = self._scope_turn_tokens.get(scope_key)
        active_turn_token = self.service._active_turn_tokens.get(scope_key)
        turn_task = self.service._active_turns.get(scope_key)
        has_active_turn = (
            current_token is not None
            or scope_key in self._active_scopes
            or (turn_task is not None and not turn_task.done())
        )

        if strict_turn_match:
            if expected_turn_token is not None:
                last_token = self._last_scope_turn_tokens.get(scope_key)
                if has_active_turn:
                    if current_token != expected_turn_token or (
                        active_turn_token is not None and active_turn_token != expected_turn_token
                    ):
                        # 同一 SID 已切换到后续新回合，忽略上一回合陈旧的审批投递失败回调。
                        logger.debug(
                            "忽略旧回合陈旧审批投递失败回调: scope=%s session=%s expected_token=%s current_token=%s",
                            scope_key,
                            session_id,
                            expected_turn_token,
                            current_token,
                        )
                        return
                elif last_token is not None and last_token != expected_turn_token:
                    # 后续新回合已在同一 SID 上完成，说明该会话未被旧回合审批卡死，忽略更早回合的陈旧回调。
                    return
            elif has_active_turn:
                # 收到权限请求时无活跃回合，如今已有新回合在跑，绝不误取消或摘除该会话。
                return

        if has_active_turn and turn_task is not None and not turn_task.done():
            already_cancelling = (
                scope_key in self.service._cancelled_scopes
                or (current_token is not None and current_token in self._cancelling_turn_tokens)
                or (expected_turn_token is not None and expected_turn_token in self._cancelling_turn_tokens)
            )
            logger.warning(
                "ACP 审批回执未能送达，主动中止受影响会话回合: scope=%s session=%s already_cancelling=%s reason=%s",
                scope_key,
                session_id,
                already_cancelling,
                reason,
            )
            self.mark_scope_cancelling(scope_key)
            self.service._cancelled_scopes.add(scope_key)
            if not already_cancelling:
                # 幂等取消：若原回合已在等待远端取消收尾，绝不二次 cancel() 打断清理与 pending_turns 落盘。
                turn_task.cancel()
            return

        # 无活跃回合时复用完整摘除逻辑，继续将未确认关闭的远端会话计入 _unclosed_remote_sessions。
        logger.warning(
            "ACP 审批回执未能送达，完整摘除受影响空闲会话并保留远端容量计数: scope=%s session=%s reason=%s",
            scope_key,
            session_id,
            reason,
        )
        self._detach_abandoned_session(scope_key, session_id)
        with suppress(Exception):
            await self.save()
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
            connection.permission_delivery_failure_factory = (
                lambda params, conn=connection: self._make_permission_delivery_failure_handler(conn, params)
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
        """合并原始协议模式元数据（含 modes、顶层 currentModeId 与 configOptions）与 tracker 状态。"""
        merged = self.tracker.session_mode_metadata(scope_key)
        raw = self._raw_session_mode_meta.get(scope_key)
        if isinstance(raw, dict):
            if "modes" in raw:
                merged["modes"] = deepcopy(raw["modes"])
            if "currentModeId" in raw:
                merged["currentModeId"] = raw["currentModeId"]
            if "configOptions" in raw:
                merged["configOptions"] = deepcopy(raw["configOptions"])
        return merged

    def _next_mode_rev(self) -> int:
        self._mode_rev_counter += 1
        return self._mode_rev_counter

    def _active_wire_update_seq(self) -> int:
        conn = self.connection
        raw_seq = getattr(conn, "_active_update_seq", 0) if conn is not None else 0
        return raw_seq if isinstance(raw_seq, int) and raw_seq > 0 else 0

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
        for ch_kind, ch_id in channels:
            key = (ch_kind, "" if ch_kind == "mode" else ch_id.strip())
            ch_map[key] = rev
            if wire_seq > 0:
                if wire_seq > wire_map.get(key, 0):
                    wire_map[key] = wire_seq
            else:
                direct_map[key] = rev
        self._scope_any_mode_rev[scope_key] = rev
        return rev

    def _scope_channel_ver(self, scope_key: str, channel: Tuple[str, str]) -> Tuple[int, int, int]:
        ch_kind, ch_id = channel
        key = (ch_kind, "" if ch_kind == "mode" else ch_id.strip())
        return (
            self._scope_channel_wire_seqs.get(scope_key, {}).get(key, 0),
            self._scope_channel_direct_revs.get(scope_key, {}).get(key, 0),
            self._scope_channel_revs.get(scope_key, {}).get(key, 0),
        )

    @staticmethod
    def _is_channel_confirmation_fresh(info: Dict[str, Any], current_ver: Tuple[int, int, int]) -> bool:
        cur_wire, cur_direct, cur_total = current_ver
        resp_wire = info.get("wire_seq")
        if isinstance(resp_wire, int) and resp_wire > 0:
            return cur_wire <= resp_wire and cur_direct == int(info.get("direct_rev", 0))
        return cur_total == int(info.get("rev", 0))

    @staticmethod
    def _is_config_list_snapshot_fresh(snap: Dict[str, Any], current_list_ver: Tuple[int, int, int]) -> bool:
        cur_wire, cur_direct, cur_total = current_list_ver
        resp_wire = snap.get("wire_seq")
        if isinstance(resp_wire, int) and resp_wire > 0:
            return cur_wire <= resp_wire and cur_direct == int(snap.get("list_direct_rev", 0))
        return cur_total == int(snap.get("list_rev", 0))

    @classmethod
    def _is_channel_confirmation_still_valid(
        cls,
        info: Dict[str, Any],
        current_ver: Tuple[int, int, int],
        current_list_ver: Tuple[int, int, int],
    ) -> bool:
        if not cls._is_channel_confirmation_fresh(info, current_ver):
            return False
        if info.get("kind") == "config":
            return cls._is_config_list_snapshot_fresh(info, current_list_ver)
        return True

    @staticmethod
    async def _request_mode_switch_with_seq(
        connection: Any,
        method: str,
        params: Dict[str, Any],
        timeout: float,
        *,
        on_response: Optional[Callable[[int, Any], None]] = None,
    ) -> Tuple[Any, Optional[int]]:
        if (
            isinstance(connection, _REAL_ACP_CONNECTION)
            and type(connection).request is _REAL_ACP_CONNECTION.request
            and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
        ):
            resp, resp_seq = await connection.request_with_seq(method, params, timeout, on_response=on_response)
            return resp, (resp_seq if resp_seq > 0 else None)
        resp = await connection.request(method, params, timeout)
        return resp, None

    def _clear_scope_mode_state(self, scope_key: str) -> None:
        self._raw_session_mode_meta.pop(scope_key, None)
        self._scope_channel_revs.pop(scope_key, None)
        self._scope_channel_wire_seqs.pop(scope_key, None)
        self._scope_channel_direct_revs.pop(scope_key, None)
        self._scope_any_mode_rev.pop(scope_key, None)
        self._scope_known_config_meta.pop(scope_key, None)
        self.tracker.clear_session_controls(scope_key)

    @staticmethod
    def _merge_config_options(
        existing: Any,
        incoming: Any,
        *,
        known_meta: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """按 id 合并 configOptions，保留未被本次回执提及的通道以及已有 category/options 元数据。"""
        merged: List[Dict[str, Any]] = []
        index_by_id: Dict[str, int] = {}
        if isinstance(existing, list):
            for opt in existing:
                if not isinstance(opt, dict):
                    continue
                opt_copy = deepcopy(opt)
                oid = str(opt_copy.get("id") or "").strip()
                if oid:
                    index_by_id[oid] = len(merged)
                merged.append(opt_copy)
        if isinstance(incoming, list):
            for opt in incoming:
                if not isinstance(opt, dict):
                    continue
                inc_copy = deepcopy(opt)
                oid = str(inc_copy.get("id") or "").strip()
                if not oid:
                    merged.append(inc_copy)
                    continue
                base_meta = known_meta.get(oid) if isinstance(known_meta, dict) else None
                if oid in index_by_id:
                    prev_opt = merged[index_by_id[oid]]
                    combined = dict(prev_opt)
                    combined.update(inc_copy)
                    inc_has_choices = isinstance(inc_copy.get("options"), list) and bool(inc_copy["options"])
                    if inc_has_choices and not inc_copy.get("type") and combined.get("type") == "boolean":
                        combined["type"] = "select"
                    for field in ("category", "name", "description", "type"):
                        if not inc_copy.get(field):
                            val = (base_meta.get(field) if isinstance(base_meta, dict) else None) or prev_opt.get(field)
                            if field == "type" and inc_has_choices and val == "boolean":
                                val = "select"
                            if val:
                                combined[field] = val
                    if not isinstance(inc_copy.get("options"), list) or not inc_copy.get("options"):
                        meta_opts = (
                            base_meta.get("options")
                            if isinstance(base_meta, dict)
                            and isinstance(base_meta.get("options"), list)
                            and base_meta["options"]
                            else None
                        )
                        if meta_opts is not None:
                            combined["options"] = deepcopy(meta_opts)
                        elif isinstance(prev_opt.get("options"), list) and prev_opt["options"]:
                            combined["options"] = deepcopy(prev_opt["options"])
                    merged[index_by_id[oid]] = combined
                else:
                    inc_has_choices = isinstance(inc_copy.get("options"), list) and bool(inc_copy["options"])
                    if isinstance(base_meta, dict):
                        for field in ("category", "name", "description", "type"):
                            if not inc_copy.get(field) and base_meta.get(field):
                                val = base_meta[field]
                                if field == "type" and inc_has_choices and val == "boolean":
                                    val = "select"
                                inc_copy[field] = val
                        if (
                            not isinstance(inc_copy.get("options"), list) or not inc_copy.get("options")
                        ) and isinstance(base_meta.get("options"), list):
                            inc_copy["options"] = deepcopy(base_meta["options"])
                    index_by_id[oid] = len(merged)
                    merged.append(inc_copy)
        return merged

    @staticmethod
    def _strip_channel_from_meta(meta: Dict[str, Any], channel_key: Tuple[str, str]) -> None:
        ch_kind, ch_id = channel_key
        if ch_kind == "mode":
            meta.pop("modes", None)
            meta.pop("currentModeId", None)
            return
        ch_id_clean = ch_id.strip()
        if not ch_id_clean:
            return
        opts = meta.get("configOptions")
        if isinstance(opts, list):
            meta["configOptions"] = [
                opt for opt in opts if not (isinstance(opt, dict) and str(opt.get("id") or "").strip() == ch_id_clean)
            ]

    @staticmethod
    def _seed_known_config_meta(
        target: Dict[str, Dict[str, Any]],
        config_options: Any,
        *,
        overwrite: bool = True,
    ) -> None:
        if not isinstance(config_options, list):
            return
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or "").strip()
            if not oid:
                continue
            slot = target.setdefault(oid, {})
            for field in ("category", "name", "description", "type"):
                val = opt.get(field)
                if val and (overwrite or not slot.get(field)):
                    slot[field] = val
            has_choices = isinstance(opt.get("options"), list) and bool(opt["options"])
            if has_choices:
                if overwrite or not isinstance(slot.get("options"), list) or not slot["options"]:
                    slot["options"] = deepcopy(opt["options"])
            if not opt.get("type") and (has_choices or isinstance(opt.get("currentValue"), str)):
                if overwrite or not slot.get("type"):
                    slot["type"] = "select"

    @staticmethod
    def _new_negotiating_state(scope_key: str) -> Dict[str, Any]:
        return {
            "scope_key": scope_key,
            "raw_meta": {},
            "channel_revs": {},
            "channel_wire_seqs": {},
            "channel_direct_revs": {},
            "any_rev": 0,
            "permissive_revs": {},
            "known_config_meta": {},
            "latest_channel_updates": {},
            "config_list_history": [],
            "pinned_config_list_snapshots": [],
            "overflowed": False,
        }

    def _begin_negotiating_session(self, session_id: str, scope_key: str) -> Dict[str, Any]:
        claimed = self._unclaimed_mode_updates.pop(session_id, None)
        if claimed is not None:
            claimed["scope_key"] = scope_key
            neg_state = claimed
        else:
            neg_state = self._new_negotiating_state(scope_key)
        self._negotiating_sessions[session_id] = neg_state
        return neg_state

    def _apply_mode_update_to_neg_state(
        self,
        neg: Dict[str, Any],
        update: Dict[str, Any],
        *,
        max_distinct_config_channels: int = 128,
    ) -> None:
        kind = update.get("sessionUpdate")
        raw_meta: Dict[str, Any] = neg["raw_meta"]
        channel_revs: Dict[Tuple[str, str], int] = neg["channel_revs"]
        channel_wire_seqs: Dict[Tuple[str, str], int] = neg["channel_wire_seqs"]
        channel_direct_revs: Dict[Tuple[str, str], int] = neg["channel_direct_revs"]
        permissive_revs: Dict[Tuple[str, str], Tuple[int, int, int, Dict[str, Any]]] = neg["permissive_revs"]
        known_cfg_meta: Dict[str, Dict[str, Any]] = neg["known_config_meta"]
        latest_updates: Dict[Tuple[str, str], Tuple[int, int, Dict[str, Any]]] = neg["latest_channel_updates"]
        wire_seq = self._active_wire_update_seq()
        if kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
            new_mode = update["currentModeId"].strip()
            if not new_mode:
                return
            rev = self._next_mode_rev()
            cur_modes = dict(raw_meta["modes"]) if isinstance(raw_meta.get("modes"), dict) else {}
            cur_modes["currentModeId"] = new_mode
            raw_meta["modes"] = cur_modes
            raw_meta.pop("currentModeId", None)
            ch_key = ("mode", "")
            channel_revs[ch_key] = rev
            if wire_seq > 0:
                if wire_seq > channel_wire_seqs.get(ch_key, 0):
                    channel_wire_seqs[ch_key] = wire_seq
            else:
                channel_direct_revs[ch_key] = rev
            neg["any_rev"] = rev
            latest_updates[ch_key] = (
                rev,
                wire_seq,
                {"sessionUpdate": "current_mode_update", "currentModeId": new_mode},
            )
            for rec in describe_all_permissive_channels({"modes": {"currentModeId": new_mode}}):
                permissive_revs[(str(rec["kind"]), str(rec["id"]))] = (
                    rev,
                    channel_wire_seqs.get(ch_key, 0),
                    channel_direct_revs.get(ch_key, 0),
                    rec,
                )
        elif kind == "config_option_update" and isinstance(update.get("configOptions"), list):
            incoming_opts = update["configOptions"]
            existing_cfg_ids = {cid for ck, cid in channel_revs if ck == "config"}
            existing_cfg_ids.update(known_cfg_meta.keys())
            accepted_opts: List[Dict[str, Any]] = []
            for opt in incoming_opts:
                if not isinstance(opt, dict):
                    continue
                oid = str(opt.get("id") or "").strip()
                if not oid:
                    continue
                if oid not in existing_cfg_ids and len(existing_cfg_ids) >= max_distinct_config_channels:
                    neg["overflowed"] = True
                    continue
                existing_cfg_ids.add(oid)
                accepted_opts.append(opt)
            if incoming_opts and not accepted_opts:
                return
            prev_raw_cfg = raw_meta.get("configOptions")
            prev_raw_ids = {
                str(opt.get("id") or "").strip()
                for opt in (prev_raw_cfg if isinstance(prev_raw_cfg, list) else [])
                if isinstance(opt, dict) and str(opt.get("id") or "").strip()
            }
            self._seed_known_config_meta(known_cfg_meta, accepted_opts)
            next_opts = self._merge_config_options([], accepted_opts, known_meta=known_cfg_meta)
            raw_meta["configOptions"] = next_opts
            rev = self._next_mode_rev()
            neg["any_rev"] = rev
            list_key: Tuple[str, str] = ("config_list", "")
            channel_revs[list_key] = rev
            if wire_seq > 0:
                if wire_seq > channel_wire_seqs.get(list_key, 0):
                    channel_wire_seqs[list_key] = wire_seq
            else:
                channel_direct_revs[list_key] = rev
            updated_ids: Set[str] = set()
            next_by_id = {
                str(opt.get("id") or "").strip(): opt
                for opt in next_opts
                if isinstance(opt, dict) and str(opt.get("id") or "").strip()
            }
            for opt in accepted_opts:
                oid = str(opt.get("id") or "").strip()
                if not oid:
                    continue
                ch_key = ("config", oid)
                channel_revs[ch_key] = rev
                if wire_seq > 0:
                    if wire_seq > channel_wire_seqs.get(ch_key, 0):
                        channel_wire_seqs[ch_key] = wire_seq
                else:
                    channel_direct_revs[ch_key] = rev
                updated_ids.add(oid)
            # ACP v1 config_option_update 为全量列表：被移除的选项同样推进通道序号，与已打开态保持一致。
            removed_ids = (
                prev_raw_ids | set(known_cfg_meta.keys()) | {cid for ck, cid in channel_revs if ck == "config"}
            ) - updated_ids
            for oid in removed_ids:
                ch_key = ("config", oid)
                channel_revs[ch_key] = rev
                if wire_seq > 0:
                    if wire_seq > channel_wire_seqs.get(ch_key, 0):
                        channel_wire_seqs[ch_key] = wire_seq
                else:
                    channel_direct_revs[ch_key] = rev
            # 保存完整 ACP v1 config_option_update（含显式 []）历史快照，支持同批多帧精确按接收序判定与分阶段回放。
            latest_updates[list_key] = (
                rev,
                wire_seq,
                {"sessionUpdate": "config_option_update", "configOptions": deepcopy(next_opts)},
            )
            cfg_hist: List[Tuple[int, int, List[Dict[str, Any]]]] = neg.setdefault("config_list_history", [])
            cfg_hist.append((rev, wire_seq, deepcopy(next_opts)))
            if len(cfg_hist) > 64:
                del cfg_hist[:-64]
            check_opts = [next_by_id[oid] for oid in updated_ids if oid in next_by_id]
            for rec in describe_all_permissive_channels({"configOptions": check_opts}):
                rk = (str(rec["kind"]), str(rec["id"]))
                permissive_revs[rk] = (
                    rev,
                    channel_wire_seqs.get(rk, 0),
                    channel_direct_revs.get(rk, 0),
                    rec,
                )

    def _record_negotiating_mode_update(self, session_id: str, update: Dict[str, Any]) -> None:
        neg = self._negotiating_sessions.get(session_id)
        if neg is None:
            return
        self._apply_mode_update_to_neg_state(neg, update)

    def _record_raw_mode_state(
        self,
        scope_key: str,
        *,
        modes: Optional[Dict[str, Any]] = None,
        current_mode_id: Optional[str] = None,
        top_current_mode_id: Optional[str] = None,
        config_options: Optional[List[Dict[str, Any]]] = None,
        config_update: Optional[Tuple[str, Union[str, bool], bool]] = None,
        seed_known_meta: bool = True,
    ) -> None:
        raw = self._raw_session_mode_meta.setdefault(scope_key, {})
        has_top = isinstance(top_current_mode_id, str) and bool(top_current_mode_id.strip())
        if isinstance(modes, dict):
            modes_copy = deepcopy(modes)
            if (
                (not isinstance(modes_copy.get("availableModes"), list) or not modes_copy.get("availableModes"))
                and isinstance(raw.get("modes"), dict)
                and isinstance(raw["modes"].get("availableModes"), list)
            ):
                modes_copy["availableModes"] = deepcopy(raw["modes"]["availableModes"])
            raw["modes"] = modes_copy
            if has_top and top_current_mode_id is not None:
                raw["currentModeId"] = top_current_mode_id.strip()
            else:
                raw.pop("currentModeId", None)
        elif has_top and top_current_mode_id is not None:
            raw["currentModeId"] = top_current_mode_id.strip()
            if isinstance(raw.get("modes"), dict):
                cur_modes = dict(raw["modes"])
                cur_modes["currentModeId"] = top_current_mode_id.strip()
                raw["modes"] = cur_modes
        elif isinstance(current_mode_id, str) and current_mode_id.strip():
            cur_modes = dict(raw["modes"]) if isinstance(raw.get("modes"), dict) else {}
            cur_modes["currentModeId"] = current_mode_id.strip()
            raw["modes"] = cur_modes
            raw.pop("currentModeId", None)
        if isinstance(config_options, list):
            known_scope_meta = self._scope_known_config_meta.setdefault(scope_key, {})
            if seed_known_meta:
                self._seed_known_config_meta(known_scope_meta, config_options)
            raw["configOptions"] = self._merge_config_options(
                raw.get("configOptions"),
                config_options,
                known_meta=known_scope_meta,
            )
        elif config_update is not None:
            cfg_id, cfg_val, is_mode_hint = config_update
            opts = list(raw.get("configOptions", [])) if isinstance(raw.get("configOptions"), list) else []
            updated = False
            for idx, opt in enumerate(opts):
                if isinstance(opt, dict) and str(opt.get("id") or "").strip() == cfg_id:
                    opt_copy = dict(opt)
                    opt_copy["currentValue"] = cfg_val
                    opts[idx] = opt_copy
                    updated = True
                    break
            if not updated:
                synth: Dict[str, Any] = {"id": cfg_id, "currentValue": cfg_val}
                if is_mode_hint or cfg_id.strip().lower() == "mode":
                    synth["category"] = "mode"
                opts.append(synth)
            raw["configOptions"] = opts

    def _sync_tracked_auto_marker(
        self,
        scope_key: str,
        *,
        prev_hint_kind: str = "",
        prev_hint_id: str = "",
        prev_hint_val: str = "",
        explicit_clear_channel: Optional[Tuple[str, str]] = None,
    ) -> bool:
        """按多通道合并策略维护 auto_mode_negotiated：被动通知只增不减，显式切换仅允许清理目标通道本身。"""
        full_meta = self._session_mode_snapshot(scope_key)
        entry = self._session_record(scope_key)
        additions = describe_all_permissive_channels(full_meta)
        if prev_hint_val and not is_permissive_session_mode(prev_hint_val):
            for rec in additions:
                if (
                    rec.get("kind") == prev_hint_kind
                    and rec.get("id") == prev_hint_id
                    and not rec.get("previous_value")
                ):
                    rec["previous_value"] = prev_hint_val
        remove_channels: List[Tuple[str, str]] = []
        if explicit_clear_channel is not None:
            ch_kind, ch_id = explicit_clear_channel
            ch_id_clean = "" if ch_kind == "mode" else ch_id.strip()
            if is_channel_confirmed_supervised(full_meta, {"kind": ch_kind, "id": ch_id_clean}):
                remove_channels.append((ch_kind, ch_id_clean))
        existing = entry.get("auto_mode_negotiated")
        merged = merge_tracked_permissive_records(existing, additions, remove_channels=remove_channels)
        if merged == existing:
            return False
        if merged is None:
            entry.pop("auto_mode_negotiated", None)
        else:
            entry["auto_mode_negotiated"] = merged
        return True

    async def _close_uncommitted_session_locked(
        self,
        connection: Any,
        resolved_scope: str,
        sid_to_drop: str,
        *,
        was_saved: bool,
    ) -> None:
        if self._open_sessions.get(resolved_scope) != sid_to_drop:
            self._session_to_scope.pop(sid_to_drop, None)
        if self.connection is connection:
            if not was_saved:
                self._abandoned_sessions.add(sid_to_drop)
            self._unclosed_remote_sessions.add(sid_to_drop)
        if (
            connection is not None
            and connection.failure is None
            and "close" in self.capabilities.get("sessionCapabilities", {})
        ):
            try:
                await connection.request(
                    "session/close",
                    {"sessionId": sid_to_drop},
                    min(self.config.acp_timeout, 2),
                )
                if self.connection is connection:
                    self._unclosed_remote_sessions.discard(sid_to_drop)
                    self.service._wake.set()
            except ACPRequestError:
                logger.debug(
                    "放弃临时 ACP 会话时对端明确拒绝关闭: session=%s",
                    sid_to_drop,
                    exc_info=True,
                )
            except asyncio.CancelledError:
                if self.connection is connection:
                    self._abandoned_sessions.add(sid_to_drop)
                raise
            except Exception:
                # 关闭结果未知时禁止同连接重绑，防止迟到 session/close 关闭后续重绑的同 SID。
                if self.connection is connection:
                    self._abandoned_sessions.add(sid_to_drop)
                logger.debug(
                    "放弃临时 ACP 会话时关闭未获确认，禁止同连接重绑: session=%s",
                    sid_to_drop,
                    exc_info=True,
                )

    @classmethod
    def _merge_step_response_into_meta(
        cls,
        target_meta: Dict[str, Any],
        r_kind: Literal["mode", "config"],
        r_resp: Any,
        resp_mode_id: Optional[str],
        resp_cfg_update: Optional[Dict[str, Any]],
        *,
        target_channel_only: Optional[Tuple[Literal["mode", "config"], str]] = None,
    ) -> None:
        if target_channel_only is not None:
            only_kind, only_id = target_channel_only
            if only_kind == "mode":
                if isinstance(r_resp, dict) and isinstance(r_resp.get("modes"), dict):
                    modes_copy = deepcopy(r_resp["modes"])
                    if (
                        (not isinstance(modes_copy.get("availableModes"), list) or not modes_copy.get("availableModes"))
                        and isinstance(target_meta.get("modes"), dict)
                        and isinstance(target_meta["modes"].get("availableModes"), list)
                    ):
                        modes_copy["availableModes"] = deepcopy(target_meta["modes"]["availableModes"])
                    target_meta["modes"] = modes_copy
                    if isinstance(r_resp.get("currentModeId"), str) and r_resp["currentModeId"].strip():
                        target_meta["currentModeId"] = r_resp["currentModeId"].strip()
                    else:
                        target_meta.pop("currentModeId", None)
                elif resp_mode_id is not None:
                    modes_copy = dict(target_meta["modes"]) if isinstance(target_meta.get("modes"), dict) else {}
                    modes_copy["currentModeId"] = resp_mode_id
                    target_meta["modes"] = modes_copy
                    target_meta.pop("currentModeId", None)
            else:
                only_id_clean = only_id.strip()
                confirmed_opt: Optional[Dict[str, Any]] = None
                if isinstance(resp_cfg_update, dict) and isinstance(resp_cfg_update.get("configOptions"), list):
                    for opt in resp_cfg_update["configOptions"]:
                        if isinstance(opt, dict) and str(opt.get("id") or "").strip() == only_id_clean:
                            confirmed_opt = deepcopy(opt)
                            break
                elif (
                    isinstance(resp_cfg_update, dict)
                    and str(resp_cfg_update.get("configId") or "").strip() == only_id_clean
                    and "value" in resp_cfg_update
                ):
                    confirmed_opt = {
                        "id": only_id_clean,
                        "category": "mode",
                        "currentValue": resp_cfg_update["value"],
                    }
                if confirmed_opt is not None:
                    target_meta["configOptions"] = cls._merge_config_options(
                        target_meta.get("configOptions"),
                        [confirmed_opt],
                    )
            return

        if isinstance(r_resp, dict):
            has_resp_modes = isinstance(r_resp.get("modes"), dict)
            has_resp_top_mode = isinstance(r_resp.get("currentModeId"), str) and bool(r_resp["currentModeId"].strip())
            if has_resp_modes:
                modes_copy = deepcopy(r_resp["modes"])
                if (
                    (not isinstance(modes_copy.get("availableModes"), list) or not modes_copy.get("availableModes"))
                    and isinstance(target_meta.get("modes"), dict)
                    and isinstance(target_meta["modes"].get("availableModes"), list)
                ):
                    modes_copy["availableModes"] = deepcopy(target_meta["modes"]["availableModes"])
                target_meta["modes"] = modes_copy
                if has_resp_top_mode:
                    target_meta["currentModeId"] = r_resp["currentModeId"].strip()
                else:
                    target_meta.pop("currentModeId", None)
            elif has_resp_top_mode:
                top_m = r_resp["currentModeId"].strip()
                target_meta["currentModeId"] = top_m
                if isinstance(target_meta.get("modes"), dict):
                    modes_copy = dict(target_meta["modes"])
                    modes_copy["currentModeId"] = top_m
                    target_meta["modes"] = modes_copy
            elif r_kind == "mode" and resp_mode_id is not None:
                modes_copy = dict(target_meta["modes"]) if isinstance(target_meta.get("modes"), dict) else {}
                modes_copy["currentModeId"] = resp_mode_id
                target_meta["modes"] = modes_copy
                target_meta.pop("currentModeId", None)
        elif r_kind == "mode" and resp_mode_id is not None:
            modes_copy = dict(target_meta["modes"]) if isinstance(target_meta.get("modes"), dict) else {}
            modes_copy["currentModeId"] = resp_mode_id
            target_meta["modes"] = modes_copy
            target_meta.pop("currentModeId", None)
        if resp_cfg_update is not None:
            if isinstance(resp_cfg_update.get("configOptions"), list):
                target_meta["configOptions"] = cls._merge_config_options(
                    target_meta.get("configOptions"),
                    resp_cfg_update["configOptions"],
                )
            elif isinstance(resp_cfg_update.get("configId"), str) and "value" in resp_cfg_update:
                cfg_id = resp_cfg_update["configId"]
                cfg_val = resp_cfg_update["value"]
                target_meta["configOptions"] = cls._merge_config_options(
                    target_meta.get("configOptions"),
                    [{"id": cfg_id, "category": "mode", "currentValue": cfg_val}],
                )

    @staticmethod
    def _extract_single_channel_confirmation(
        ch_key: Tuple[str, str],
        r_resp: Any,
        resp_mode_id: Optional[str],
        resp_cfg_update: Optional[Dict[str, Any]],
        *,
        rev: int,
        wire_seq: Optional[int],
        direct_rev: int,
        list_rev: int = 0,
        list_direct_rev: int = 0,
        apply_order: int = 0,
    ) -> Dict[str, Any]:
        ch_kind, ch_id = ch_key
        has_full_cfg_opts = isinstance(r_resp, dict) and isinstance(r_resp.get("configOptions"), list)
        if ch_kind == "mode":
            modes_payload = (
                deepcopy(r_resp["modes"])
                if isinstance(r_resp, dict) and isinstance(r_resp.get("modes"), dict)
                else None
            )
            return {
                "kind": "mode",
                "id": "",
                "rev": rev,
                "wire_seq": wire_seq,
                "direct_rev": direct_rev,
                "list_rev": list_rev,
                "list_direct_rev": list_direct_rev,
                "apply_order": apply_order,
                "mode_id": resp_mode_id,
                "modes_payload": modes_payload,
                "has_full_config_options": has_full_cfg_opts,
            }
        matched_opt: Optional[Dict[str, Any]] = None
        actual_val: Optional[Union[str, bool]] = None
        if isinstance(resp_cfg_update, dict) and isinstance(resp_cfg_update.get("configOptions"), list):
            for opt in resp_cfg_update["configOptions"]:
                if isinstance(opt, dict) and str(opt.get("id") or "").strip() == ch_id:
                    matched_opt = deepcopy(opt)
                    cur_v = opt.get("currentValue")
                    if isinstance(cur_v, (str, bool)):
                        actual_val = cur_v
                    break
        elif (
            isinstance(resp_cfg_update, dict)
            and str(resp_cfg_update.get("configId") or "").strip() == ch_id
            and "value" in resp_cfg_update
        ):
            raw_v = resp_cfg_update["value"]
            if isinstance(raw_v, (str, bool)):
                actual_val = raw_v
        return {
            "kind": "config",
            "id": ch_id,
            "rev": rev,
            "wire_seq": wire_seq,
            "direct_rev": direct_rev,
            "list_rev": list_rev,
            "list_direct_rev": list_direct_rev,
            "apply_order": apply_order,
            "option": matched_opt,
            "value": actual_val,
            "has_full_config_options": has_full_cfg_opts,
        }

    @classmethod
    def _merge_discovered_metadata_only(
        cls,
        target_meta: Dict[str, Any],
        discovered_meta: Dict[str, Any],
        *,
        known_meta: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Tuple[bool, bool]:
        """仅补全缺失的 availableModes、known_meta 与当前活动项元数据，绝不覆盖较新候选值或回填已移除项。"""
        modes_changed = False
        disc_modes = discovered_meta.get("modes")
        if (
            isinstance(disc_modes, dict)
            and isinstance(disc_modes.get("availableModes"), list)
            and disc_modes["availableModes"]
        ):
            cur_modes = dict(target_meta["modes"]) if isinstance(target_meta.get("modes"), dict) else {}
            if not isinstance(cur_modes.get("availableModes"), list) or not cur_modes.get("availableModes"):
                cur_modes["availableModes"] = deepcopy(disc_modes["availableModes"])
                target_meta["modes"] = cur_modes
                modes_changed = True
        disc_opts = discovered_meta.get("configOptions")
        if not isinstance(disc_opts, list):
            return modes_changed, False
        if isinstance(known_meta, dict):
            cls._seed_known_config_meta(known_meta, disc_opts, overwrite=False)
        if not isinstance(target_meta.get("configOptions"), list):
            return modes_changed, False
        cur_opts = list(target_meta["configOptions"])
        by_id: Dict[str, int] = {}
        for idx, opt in enumerate(cur_opts):
            if isinstance(opt, dict):
                oid = str(opt.get("id") or "").strip()
                if oid:
                    by_id[oid] = idx
        config_changed = False
        for opt in disc_opts:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or "").strip()
            if not oid or oid not in by_id:
                continue
            existing_opt = dict(cur_opts[by_id[oid]])
            meta_slot = known_meta.get(oid) if isinstance(known_meta, dict) else None
            for field in ("category", "name", "description", "type"):
                if not existing_opt.get(field):
                    val = (meta_slot.get(field) if isinstance(meta_slot, dict) else None) or opt.get(field)
                    if val:
                        existing_opt[field] = val
                        config_changed = True
            if not isinstance(existing_opt.get("options"), list) or not existing_opt.get("options"):
                slot_opts = (
                    meta_slot.get("options")
                    if isinstance(meta_slot, dict)
                    and isinstance(meta_slot.get("options"), list)
                    and meta_slot["options"]
                    else None
                )
                opts_list = (
                    slot_opts
                    if slot_opts is not None
                    else (opt.get("options") if isinstance(opt.get("options"), list) and opt["options"] else None)
                )
                if isinstance(opts_list, list) and opts_list:
                    existing_opt["options"] = deepcopy(opts_list)
                    config_changed = True
            cur_opts[by_id[oid]] = existing_opt
        if config_changed:
            target_meta["configOptions"] = cur_opts
        return modes_changed, config_changed

    def _record_and_sync_modes(
        self,
        scope_key: str,
        raw_modes: Dict[str, Any],
        *,
        top_current_mode_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """先合并 availableModes 到原始模式元数据，再以合并结果刷新 tracker。"""
        self._record_raw_mode_state(scope_key, modes=raw_modes, top_current_mode_id=top_current_mode_id)
        merged = self._raw_session_mode_meta.get(scope_key, {}).get("modes")
        return self.tracker.set_session_modes(scope_key, merged if isinstance(merged, dict) else raw_modes)

    def _record_and_sync_config_options(
        self,
        scope_key: str,
        raw_options: List[Dict[str, Any]],
        *,
        seed_known_meta: bool = True,
    ) -> List[Dict[str, Any]]:
        """先按 id 合并到原始模式元数据，再以合并结果刷新 tracker（用于建连阶段及局部兼容回执）。"""
        self._record_raw_mode_state(scope_key, config_options=raw_options, seed_known_meta=seed_known_meta)
        merged = self._raw_session_mode_meta.get(scope_key, {}).get("configOptions")
        if isinstance(merged, list):
            return self.tracker.set_session_config_options(scope_key, merged)
        return self.tracker.set_session_config_options(scope_key, raw_options)

    def _apply_full_config_options_with_freshness(
        self,
        scope_key: str,
        incoming_options: List[Dict[str, Any]],
        is_channel_fresh: Optional[Callable[[Tuple[str, str]], bool]] = None,
        *,
        seed_known_meta: bool = True,
    ) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
        """按 ACP v1 全量语义替换 configOptions（支持移除单项与空列表清空），同时保留受更新序号保护的较新通道。"""
        if is_channel_fresh is not None and not is_channel_fresh(("config_list", "")):
            return self.tracker.session_config_options(scope_key), []
        raw = self._raw_session_mode_meta.setdefault(scope_key, {})
        known_scope_meta = self._scope_known_config_meta.setdefault(scope_key, {})
        if seed_known_meta:
            self._seed_known_config_meta(known_scope_meta, incoming_options)

        existing_by_id: Dict[str, Dict[str, Any]] = {}
        existing_order: List[str] = []
        existing_raw = raw.get("configOptions")
        if isinstance(existing_raw, list):
            for opt in existing_raw:
                if isinstance(opt, dict):
                    oid = str(opt.get("id") or "").strip()
                    if oid:
                        existing_by_id[oid] = deepcopy(opt)
                        existing_order.append(oid)
        for t_opt in self.tracker.session_config_options(scope_key):
            tid = str(t_opt.get("id") or "").strip()
            if tid and tid not in existing_by_id:
                existing_order.append(tid)

        incoming_ids: Set[str] = set()
        next_raw: List[Dict[str, Any]] = []
        touched: List[Tuple[str, str]] = [("config_list", "")]
        for opt in incoming_options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or "").strip()
            if not oid:
                next_raw.append(deepcopy(opt))
                continue
            incoming_ids.add(oid)
            if is_channel_fresh is None or is_channel_fresh(("config", oid)):
                base = [existing_by_id[oid]] if oid in existing_by_id else []
                enriched = self._merge_config_options(base, [opt], known_meta=known_scope_meta)
                if enriched:
                    next_raw.append(enriched[0])
                touched.append(("config", oid))
            elif oid in existing_by_id:
                next_raw.append(existing_by_id[oid])

        for oid in existing_order:
            if oid in incoming_ids:
                continue
            if is_channel_fresh is None or is_channel_fresh(("config", oid)):
                touched.append(("config", oid))
            elif oid in existing_by_id:
                next_raw.append(existing_by_id[oid])

        raw["configOptions"] = next_raw
        tracker_opts = self.tracker.set_session_config_options(scope_key, next_raw)
        return tracker_opts, touched

    def _apply_confirmed_channel_to_scope(
        self,
        resolved_scope: str,
        info: Dict[str, Any],
    ) -> None:
        info_wire = info.get("wire_seq")
        wire_seq = info_wire if isinstance(info_wire, int) and info_wire > 0 else 0
        if info.get("kind") == "mode":
            modes_payload = info.get("modes_payload")
            mode_id = info.get("mode_id")
            if isinstance(modes_payload, dict):
                self._record_and_sync_modes(resolved_scope, modes_payload)
            if isinstance(mode_id, str) and mode_id:
                self.tracker.update_current_mode(resolved_scope, mode_id)
                self._record_raw_mode_state(resolved_scope, current_mode_id=mode_id)
            self._bump_scope_channel_rev(resolved_scope, [("mode", "")], wire_seq=wire_seq)
            return
        # 若该步回执携带了全量 configOptions，由独立的全量配置快照链路按 config_list 时效统一替换，避免重复写入或复活已删项。
        if info.get("has_full_config_options"):
            return
        cfg_id = str(info.get("id") or "").strip()
        val = info.get("value")
        if cfg_id and isinstance(val, (str, bool)):
            if self._apply_scalar_config_update_if_present(
                resolved_scope, cfg_id, val, is_mode_hint=True, sync_tracker_from_raw=True
            ):
                self._bump_scope_channel_rev(resolved_scope, [("config", cfg_id)], wire_seq=wire_seq)

    def _apply_scalar_config_update_if_present(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
        *,
        is_mode_hint: bool,
        sync_tracker_from_raw: bool = False,
    ) -> bool:
        """在尚未建立全量 configOptions 列表或目标选项仍存在时应用标量配置更新，防止复活已被全量通知移除的选项。"""
        cfg_id_clean = config_id.strip()
        raw_scope = self._raw_session_mode_meta.get(scope_key, {})
        raw_cfg = raw_scope.get("configOptions")
        has_full = isinstance(raw_cfg, list) or ("config_list", "") in self._scope_channel_revs.get(scope_key, {})
        cfg_list: List[Any] = raw_cfg if isinstance(raw_cfg, list) else []
        target_exists = any(
            isinstance(opt, dict) and str(opt.get("id") or "").strip() == cfg_id_clean for opt in cfg_list
        ) or any(
            str(opt.get("id") or "").strip() == cfg_id_clean for opt in self.tracker.session_config_options(scope_key)
        )
        if has_full and not target_exists:
            return False
        self._record_raw_mode_state(scope_key, config_update=(config_id, value, is_mode_hint))
        if sync_tracker_from_raw:
            merged_applied = self._raw_session_mode_meta.get(scope_key, {}).get("configOptions")
            if isinstance(merged_applied, list):
                self.tracker.set_session_config_options(scope_key, merged_applied)
            else:
                self.tracker.update_config_option_value(scope_key, config_id, value)
        else:
            self.tracker.update_config_option_value(scope_key, config_id, value)
        return True

    def _make_config_snapshot_freshness_guard(
        self,
        resolved_scope: str,
        snap: Dict[str, Any],
        pre_wires: Dict[Tuple[str, str], int],
        pre_directs: Dict[Tuple[str, str], int],
        pre_revs: Dict[Tuple[str, str], int],
    ) -> Callable[[Tuple[str, str]], bool]:
        resp_wire = snap.get("wire_seq")
        has_wire = isinstance(resp_wire, int) and resp_wire > 0
        resp_wire_int = resp_wire if isinstance(resp_wire, int) else 0
        apply_ord = int(snap.get("apply_order") or 0)
        list_rev = int(snap.get("list_rev") or 0)
        list_direct = int(snap.get("list_direct_rev") or 0)

        def _is_fresh(k: Tuple[str, str]) -> bool:
            pw = pre_wires.get(k, 0)
            pd = pre_directs.get(k, 0)
            pr = pre_revs.get(k, 0)
            lw, _ld, _lt = self._scope_channel_ver(resolved_scope, k)
            if has_wire:
                if pw > resp_wire_int or lw > resp_wire_int:
                    return False
                if k == ("config_list", ""):
                    return pd == list_direct
                return apply_ord <= 0 or pd <= apply_ord
            if k == ("config_list", ""):
                return pr == list_rev
            return apply_ord <= 0 or pr <= apply_ord

        return _is_fresh

    def _apply_confirmed_batch_to_scope(
        self,
        resolved_scope: str,
        confirmed_map: Dict[Tuple[str, str], Dict[str, Any]],
        config_snapshots: Sequence[Dict[str, Any]],
        *,
        seed_known_meta: bool = True,
    ) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
        """独立校验全量 configOptions 快照与单通道确认的时效，并按 (wire_seq, apply_order, phase) 顺序应用。"""
        pre_revs = dict(self._scope_channel_revs.get(resolved_scope, {}))
        pre_wires = dict(self._scope_channel_wire_seqs.get(resolved_scope, {}))
        pre_directs = dict(self._scope_channel_direct_revs.get(resolved_scope, {}))
        valid_channels: List[Tuple[str, str]] = []
        stale_channels: List[Tuple[str, str]] = []
        timeline: List[Tuple[int, int, int, str, Optional[Tuple[str, str]], Dict[str, Any]]] = []
        for snap in config_snapshots:
            timeline.append(
                (int(snap.get("wire_seq") or 0), int(snap.get("apply_order") or 0), 0, "snapshot", None, snap)
            )
        for ch_key, info in confirmed_map.items():
            timeline.append(
                (int(info.get("wire_seq") or 0), int(info.get("apply_order") or 0), 1, "channel", ch_key, info)
            )
        timeline.sort(key=lambda item: (item[0], item[1], item[2]))
        pre_list_ver = (
            pre_wires.get(("config_list", ""), 0),
            pre_directs.get(("config_list", ""), 0),
            pre_revs.get(("config_list", ""), 0),
        )
        for _w, _ord, _phase, entry_kind, ch_key, payload in timeline:
            if entry_kind == "snapshot":
                if not self._is_config_list_snapshot_fresh(payload, pre_list_ver):
                    continue
                cfg_list = payload.get("config_options")
                if not isinstance(cfg_list, list):
                    continue
                guard = self._make_config_snapshot_freshness_guard(
                    resolved_scope, payload, pre_wires, pre_directs, pre_revs
                )
                _opts, cfg_touched = self._apply_full_config_options_with_freshness(
                    resolved_scope,
                    cfg_list,
                    guard,
                    seed_known_meta=seed_known_meta,
                )
                if cfg_touched:
                    snap_wire = payload.get("wire_seq")
                    self._bump_scope_channel_rev(
                        resolved_scope,
                        cfg_touched,
                        wire_seq=snap_wire if isinstance(snap_wire, int) and snap_wire > 0 else 0,
                    )
            elif ch_key is not None:
                pre_ver = (pre_wires.get(ch_key, 0), pre_directs.get(ch_key, 0), pre_revs.get(ch_key, 0))
                if self._is_channel_confirmation_still_valid(payload, pre_ver, pre_list_ver):
                    self._apply_confirmed_channel_to_scope(resolved_scope, payload)
                    valid_channels.append(ch_key)
                else:
                    stale_channels.append(ch_key)
        return valid_channels, stale_channels

    def _apply_stage5_confirmed_channels(
        self,
        resolved_scope: str,
        confirmed_results_accum: Dict[Tuple[str, str], Dict[str, Any]],
        confirmed_config_snapshots_accum: Sequence[Dict[str, Any]] = (),
    ) -> None:
        self._apply_confirmed_batch_to_scope(
            resolved_scope,
            confirmed_results_accum,
            confirmed_config_snapshots_accum,
            seed_known_meta=False,
        )

    @classmethod
    def _apply_confirmed_channel_to_meta(cls, target_meta: Dict[str, Any], info: Dict[str, Any]) -> None:
        if info.get("kind") == "mode":
            modes_payload = info.get("modes_payload")
            mode_id = info.get("mode_id")
            if isinstance(modes_payload, dict):
                modes_copy = deepcopy(modes_payload)
                if (
                    (not isinstance(modes_copy.get("availableModes"), list) or not modes_copy.get("availableModes"))
                    and isinstance(target_meta.get("modes"), dict)
                    and isinstance(target_meta["modes"].get("availableModes"), list)
                ):
                    modes_copy["availableModes"] = deepcopy(target_meta["modes"]["availableModes"])
                target_meta["modes"] = modes_copy
                target_meta.pop("currentModeId", None)
            if isinstance(mode_id, str) and mode_id:
                modes_copy = dict(target_meta["modes"]) if isinstance(target_meta.get("modes"), dict) else {}
                modes_copy["currentModeId"] = mode_id
                target_meta["modes"] = modes_copy
                target_meta.pop("currentModeId", None)
            return
        cfg_id = str(info.get("id") or "").strip()
        opt = info.get("option")
        val = info.get("value")
        if cfg_id:
            if isinstance(opt, dict):
                target_meta["configOptions"] = cls._merge_config_options(target_meta.get("configOptions"), [opt])
            elif isinstance(val, (str, bool)):
                target_meta["configOptions"] = cls._merge_config_options(
                    target_meta.get("configOptions"),
                    [{"id": cfg_id, "category": "mode", "currentValue": val}],
                )

    async def _exit_permissive_modes_locked(
        self,
        connection: Any,
        session_id: str,
        initial_meta: Dict[str, Any],
        *,
        previous_negotiated: Optional[Dict[str, Any]],
        confirmation_meta: Optional[Dict[str, Any]] = None,
        respect_uncertain: bool = False,
        channel_ver_getter: Optional[Callable[[Tuple[str, str]], Tuple[int, int, int]]] = None,
        known_config_meta: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Tuple[
        bool,
        Dict[Tuple[str, str], Dict[str, Any]],
        Optional[Dict[str, Any]],
        Dict[str, Any],
        List[Dict[str, Any]],
    ]:
        """按通道顺序拉回全部宽松/未确认通道，独立保留全量 configOptions 快照与单通道确认，防止非目标回显或乱序抹除状态。"""
        working_meta: Dict[str, Any] = deepcopy(initial_meta)
        confirm_meta: Dict[str, Any] = deepcopy(confirmation_meta if confirmation_meta is not None else initial_meta)
        if known_config_meta is not None:
            self._seed_known_config_meta(known_config_meta, working_meta.get("configOptions"), overwrite=False)
        initial_permissive = describe_all_permissive_channels(working_meta)
        required_tracked: Optional[Dict[str, Any]] = merge_tracked_permissive_records(
            previous_negotiated,
            initial_permissive,
        )
        for rec in initial_permissive:
            self._strip_channel_from_meta(
                confirm_meta,
                (str(rec["kind"]), "" if rec["kind"] == "mode" else str(rec["id"]).strip()),
            )
        attempted_channels: Set[Tuple[str, str]] = set()
        freshly_confirmed: Set[Tuple[str, str]] = set()
        confirmed_results: Dict[Tuple[str, str], Dict[str, Any]] = {}
        full_config_snapshots: List[Dict[str, Any]] = []
        for _ in range(8):
            if is_session_confirmed_supervised(
                working_meta,
                required_tracked,
                confirmation_payload=confirm_meta,
                respect_uncertain=respect_uncertain,
                freshly_confirmed_channels=freshly_confirmed,
            ):
                return True, confirmed_results, required_tracked, working_meta, full_config_snapshots
            lookup_meta = working_meta
            if known_config_meta and required_tracked is not None:
                tracked_records = extract_tracked_permissive_records(required_tracked)
                tracked_cfg_ids = {
                    str(rec.get("id") or "").strip()
                    for rec in tracked_records
                    if rec.get("kind") == "config" and str(rec.get("id") or "").strip()
                }
                cur_opts_raw = working_meta.get("configOptions")
                cur_opts_list: List[Any] = deepcopy(cur_opts_raw) if isinstance(cur_opts_raw, list) else []
                cur_ids: Set[str] = set()
                refreshed = False
                for opt in cur_opts_list:
                    if not isinstance(opt, dict):
                        continue
                    oid = str(opt.get("id") or "").strip()
                    if not oid:
                        continue
                    cur_ids.add(oid)
                    slot = known_config_meta.get(oid)
                    if isinstance(slot, dict):
                        if (
                            isinstance(slot.get("options"), list)
                            and slot["options"]
                            and slot["options"] != opt.get("options")
                        ):
                            opt["options"] = deepcopy(slot["options"])
                            refreshed = True
                        slot_type = slot.get("type")
                        if slot_type and slot_type != opt.get("type"):
                            opt["type"] = slot_type
                            refreshed = True
                        elif (
                            isinstance(opt.get("options"), list)
                            and opt["options"]
                            and opt.get("type") == "boolean"
                            and slot_type != "boolean"
                        ):
                            opt["type"] = "select"
                            refreshed = True
                        if oid in tracked_cfg_ids:
                            # 已登记待核验的通道在查找退出目标时保持 mode 分类，防止中途改分类后失去显式确认路径。
                            if str(opt.get("category") or "").strip().lower() != "mode":
                                opt["category"] = "mode"
                                refreshed = True
                        elif slot.get("category") and slot["category"] != opt.get("category"):
                            opt["category"] = slot["category"]
                            refreshed = True
                    elif oid in tracked_cfg_ids and str(opt.get("category") or "").strip().lower() != "mode":
                        opt["category"] = "mode"
                        refreshed = True
                fallback_opts: List[Dict[str, Any]] = []
                for rec in tracked_records:
                    if rec.get("kind") != "config":
                        continue
                    cid = str(rec.get("id") or "").strip()
                    if not cid or cid in cur_ids:
                        continue
                    slot = known_config_meta.get(cid)
                    if isinstance(slot, dict):
                        fallback_type = slot.get("type")
                        if fallback_type == "boolean":
                            fallback_opts.append(
                                {
                                    "id": cid,
                                    "type": "boolean",
                                    "category": "mode",
                                    "currentValue": False,
                                }
                            )
                        elif isinstance(slot.get("options"), list) and slot["options"]:
                            fallback_opts.append(
                                {
                                    "id": cid,
                                    "type": fallback_type or "select",
                                    "category": "mode",
                                    "currentValue": str(rec.get("value") or "auto"),
                                    "options": deepcopy(slot["options"]),
                                }
                            )
                if refreshed or fallback_opts:
                    lookup_meta = deepcopy(working_meta)
                    lookup_meta["configOptions"] = [*cur_opts_list, *fallback_opts]
            targets, _unresolved = find_supervised_exit_targets(
                lookup_meta,
                previous_negotiated=required_tracked,
                confirmation_payload=confirm_meta,
                respect_uncertain=respect_uncertain,
                freshly_confirmed_channels=freshly_confirmed,
            )
            next_target: Optional[Tuple[Literal["mode", "config"], str, str]] = next(
                (
                    item
                    for item in targets
                    if (item[0], "" if item[0] == "mode" else item[1].strip()) not in attempted_channels
                ),
                None,
            )
            if next_target is None:
                return False, confirmed_results, required_tracked, working_meta, full_config_snapshots
            r_kind, r_id, r_val = next_target
            ch_key: Tuple[str, str] = (r_kind, "" if r_kind == "mode" else r_id.strip())
            attempted_channels.add(ch_key)
            step_meta_hook_fired = False

            def _seed_step_response_meta(_resp_seq: int, resp_result: Any) -> None:
                nonlocal step_meta_hook_fired
                step_meta_hook_fired = True
                if known_config_meta is not None and isinstance(resp_result, dict):
                    self._seed_known_config_meta(known_config_meta, resp_result.get("configOptions"))

            try:
                if r_kind == "mode":
                    r_resp, resp_wire_seq = await self._request_mode_switch_with_seq(
                        connection,
                        "session/set_mode",
                        {"sessionId": session_id, "modeId": r_val},
                        min(self.config.acp_timeout, 5.0),
                        on_response=_seed_step_response_meta,
                    )
                else:
                    r_resp, resp_wire_seq = await self._request_mode_switch_with_seq(
                        connection,
                        "session/set_config_option",
                        {
                            "sessionId": session_id,
                            "configId": r_id,
                            "value": r_val,
                        },
                        min(self.config.acp_timeout, 5.0),
                        on_response=_seed_step_response_meta,
                    )
            except (ACPRequestError, asyncio.TimeoutError):
                logger.warning(
                    "从宽松模式降级为 %s 时外部 Agent 拒绝或超时未确认切换受控模式: session=%s target=%s",
                    self.config.acp_permission_policy,
                    session_id,
                    r_val,
                )
                return False, confirmed_results, required_tracked, working_meta, full_config_snapshots
            if known_config_meta is not None and isinstance(r_resp, dict):
                # 若未经过原生 on_response 同步钩子（如 mock 连接），回执返回后补写入共享元数据表；
                # 若已通过 on_response 按帧序写入，则仅补缺失项，避免覆写同批后续通知的新候选值。
                self._seed_known_config_meta(
                    known_config_meta,
                    r_resp.get("configOptions"),
                    overwrite=not step_meta_hook_fired,
                )
            confirmed_step, resp_mode_id, resp_cfg_update = verify_mode_switch_response(
                r_kind,
                r_id,
                r_val,
                r_resp,
                require_non_permissive=True,
                check_other_channels=False,
            )
            if not confirmed_step:
                logger.warning(
                    "从宽松模式降级为 %s 时外部 Agent 返回的目标通道状态仍未退出宽松模式: session=%s target=%s",
                    self.config.acp_permission_policy,
                    session_id,
                    r_val,
                )
                return False, confirmed_results, required_tracked, working_meta, full_config_snapshots
            _cur_wire, cur_direct, cur_total = (
                channel_ver_getter(ch_key) if channel_ver_getter is not None else (0, 0, 0)
            )
            _list_wire, cur_list_direct, cur_list_total = (
                channel_ver_getter(("config_list", "")) if channel_ver_getter is not None else (0, 0, 0)
            )
            step_apply_order = self._next_mode_rev()
            freshly_confirmed.add(ch_key)
            confirmed_results[ch_key] = self._extract_single_channel_confirmation(
                ch_key,
                r_resp,
                resp_mode_id,
                resp_cfg_update,
                rev=cur_total,
                wire_seq=resp_wire_seq,
                direct_rev=cur_direct,
                list_rev=cur_list_total,
                list_direct_rev=cur_list_direct,
                apply_order=step_apply_order,
            )
            if isinstance(r_resp, dict) and isinstance(r_resp.get("configOptions"), list):
                full_config_snapshots.append(
                    {
                        "config_options": deepcopy(r_resp["configOptions"]),
                        "wire_seq": resp_wire_seq,
                        "list_rev": cur_list_total,
                        "list_direct_rev": cur_list_direct,
                        "apply_order": step_apply_order,
                    }
                )
            self._merge_step_response_into_meta(working_meta, r_kind, r_resp, resp_mode_id, resp_cfg_update)
            self._merge_step_response_into_meta(
                confirm_meta,
                r_kind,
                r_resp,
                resp_mode_id,
                resp_cfg_update,
                target_channel_only=(r_kind, r_id),
            )
            # 若本步响应附带暴露了其他通道仍处宽松或回退到宽松，立即并入待核验集合并撤销该通道旧确认。
            step_view: Dict[str, Any] = dict(r_resp) if isinstance(r_resp, dict) else {}
            if isinstance(step_view.get("configOptions"), list):
                step_view["configOptions"] = self._merge_config_options(
                    working_meta.get("configOptions"),
                    step_view["configOptions"],
                    known_meta=known_config_meta,
                )
            for other_rec in describe_all_permissive_channels(step_view):
                other_key: Tuple[str, str] = (
                    str(other_rec["kind"]),
                    "" if other_rec["kind"] == "mode" else str(other_rec["id"]).strip(),
                )
                if other_key != ch_key:
                    required_tracked = merge_tracked_permissive_records(required_tracked, [other_rec])
                    self._strip_channel_from_meta(confirm_meta, other_key)
                    freshly_confirmed.discard(other_key)
                    confirmed_results.pop(other_key, None)
                    attempted_channels.discard(other_key)
        all_supervised = is_session_confirmed_supervised(
            working_meta,
            required_tracked,
            confirmation_payload=confirm_meta,
            respect_uncertain=respect_uncertain,
            freshly_confirmed_channels=freshly_confirmed,
        )
        return all_supervised, confirmed_results, required_tracked, working_meta, full_config_snapshots

    async def _ensure_open_session_supervised_locked(
        self,
        resolved_scope: str,
        sid: str,
        connection: Any,
        *,
        max_rounds: int = 4,
    ) -> bool:
        """循环收敛已打开会话的全部宽松/待核验通道：按传输层接收序与通道更新序号校验，仅清理有效确认，版本不匹配时保留通道待复核。"""
        if self.config.acp_permission_policy not in {"approval_required", "auto_accept_edits"}:
            return True
        entry_open = self._session_record(resolved_scope)
        known_meta = self._scope_known_config_meta.setdefault(resolved_scope, {})
        for _ in range(max(0, max_rounds)):
            open_meta = self._session_mode_snapshot(resolved_scope)
            self._seed_known_config_meta(known_meta, open_meta.get("configOptions"), overwrite=False)
            open_prev_auto = (
                entry_open.get("auto_mode_negotiated")
                if isinstance(entry_open.get("auto_mode_negotiated"), dict)
                else None
            )
            open_in_permissive = is_session_in_permissive_mode(open_meta) or has_conflicting_payload_mode_ids(open_meta)
            if not open_in_permissive and open_prev_auto is None:
                return True
            if connection is None or connection.failure is not None:
                return False
            (
                open_exited,
                confirmed_map,
                round_required,
                round_working,
                round_full_snapshots,
            ) = await self._exit_permissive_modes_locked(
                connection,
                sid,
                open_meta,
                previous_negotiated=open_prev_auto,
                confirmation_meta={},
                respect_uncertain=True,
                channel_ver_getter=lambda ch: self._scope_channel_ver(resolved_scope, ch),
                known_config_meta=known_meta,
            )
            if not open_exited:
                return False
            raw_scope = self._raw_session_mode_meta.setdefault(resolved_scope, {})
            modes_enriched, config_enriched = self._merge_discovered_metadata_only(
                raw_scope, round_working, known_meta=known_meta
            )
            if modes_enriched and isinstance(raw_scope.get("modes"), dict):
                self.tracker.set_session_modes(resolved_scope, raw_scope["modes"])
            if config_enriched and isinstance(raw_scope.get("configOptions"), list):
                self.tracker.set_session_config_options(resolved_scope, raw_scope["configOptions"])
            additions: List[Dict[str, Any]] = extract_tracked_permissive_records(round_required)
            valid_remove_channels, stale_channels = self._apply_confirmed_batch_to_scope(
                resolved_scope, confirmed_map, round_full_snapshots
            )
            for ch_key in stale_channels:
                # 收到较新通知导致目标通道确认版本不匹配：保留该通道待下一轮复核（独立全量配置快照已按自身时效处理）。
                additions.append(
                    {
                        "kind": ch_key[0],
                        "id": ch_key[1],
                        "value": "auto",
                        "previous_value": "",
                        "uncertain": True,
                    }
                )
            prev_open_marker = deepcopy(entry_open.get("auto_mode_negotiated"))
            remaining_marker = merge_tracked_permissive_records(
                prev_open_marker,
                additions,
                remove_channels=valid_remove_channels,
            )
            if remaining_marker is None:
                entry_open.pop("auto_mode_negotiated", None)
            else:
                entry_open["auto_mode_negotiated"] = remaining_marker
            try:
                await self.save()
            except BaseException:
                restored_marker = merge_tracked_permissive_records(
                    entry_open.get("auto_mode_negotiated"),
                    extract_tracked_permissive_records(prev_open_marker),
                )
                if restored_marker is None:
                    entry_open.pop("auto_mode_negotiated", None)
                else:
                    entry_open["auto_mode_negotiated"] = restored_marker
                raise
        final_meta = self._session_mode_snapshot(resolved_scope)
        return not (
            isinstance(entry_open.get("auto_mode_negotiated"), dict)
            or is_session_in_permissive_mode(final_meta)
            or has_conflicting_payload_mode_ids(final_meta)
        )

    async def _drop_open_session_for_policy_locked(
        self,
        resolved_scope: str,
        sid: str,
        connection: Any,
    ) -> None:
        entry_open = self._session_record(resolved_scope)
        self._open_sessions.pop(resolved_scope, None)
        self._session_to_scope.pop(sid, None)
        self._clear_session_tool_state(sid)
        if self._connected_session_id == sid:
            self._connected_session_id = next(reversed(self._open_sessions.values()), None)
        self._clear_scope_mode_state(resolved_scope)
        self.tracker.bind_session(resolved_scope, None)
        entry_open.pop("session_id", None)
        entry_open.pop("policy", None)
        entry_open.pop("auto_mode_negotiated", None)
        entry_open.pop("persistent_allow_policy", None)
        self._persisted_allow_policies.pop(resolved_scope, None)
        if resolved_scope == SHARED_SCOPE_KEY:
            self.backend_state.pop("session_id", None)
        try:
            await self.save()
        except BaseException:
            await self._save_rollback_best_effort(retries=1)
            raise
        finally:
            await self._close_uncommitted_session_locked(connection, resolved_scope, sid, was_saved=False)

    async def _negotiate_auto_policy_locked(
        self,
        connection: Any,
        connected_session_id: str,
        effective_session_meta: Dict[str, Any],
        observed_permissive: List[Dict[str, Any]],
        neg_state: Dict[str, Any],
        entry: Dict[str, Any],
        saved_sid: Optional[str],
    ) -> Tuple[
        Optional[str],
        Optional[Dict[str, Any]],
        Optional[str],
        List[Dict[str, Any]],
        int,
        int,
        Optional[Dict[str, Any]],
    ]:
        applied_mode_id: Optional[str] = None
        applied_modes_payload: Optional[Dict[str, Any]] = None
        applied_top_mode_id: Optional[str] = None
        applied_config_updates: List[Dict[str, Any]] = []
        auto_rpc_done_rev: int = 0
        auto_rpc_wire_seq: int = 0
        negotiated_auto_record: Optional[Dict[str, Any]] = None
        auto_additions: List[Dict[str, Any]] = list(observed_permissive)
        auto_target = find_auto_session_mode(effective_session_meta)
        if auto_target is not None:
            target_kind, target_id, target_value, previous_value = auto_target
            pre_auto_list_rev = neg_state["channel_revs"].get(("config_list", ""), 0)
            pre_auto_hook_fired = False
            pre_auto_captured_entry: Optional[Tuple[int, int, List[Dict[str, Any]]]] = None

            def _capture_pre_auto_config(_resp_seq: int, resp_result: Any) -> None:
                nonlocal pre_auto_hook_fired, pre_auto_captured_entry
                pre_auto_hook_fired = True
                latest_cfg = neg_state["latest_channel_updates"].get(("config_list", ""))
                if latest_cfg is not None:
                    u_rev, u_wire, u_upd = latest_cfg
                    if u_rev > pre_auto_list_rev and isinstance(u_upd.get("configOptions"), list):
                        captured = (u_rev, u_wire, deepcopy(u_upd["configOptions"]))
                        pre_auto_captured_entry = captured
                        neg_state.setdefault("pinned_config_list_snapshots", []).append(captured)
                if isinstance(resp_result, dict) and isinstance(resp_result.get("configOptions"), list):
                    self._seed_known_config_meta(neg_state["known_config_meta"], resp_result["configOptions"])

            try:
                if target_kind == "mode":
                    auto_resp, auto_w_seq = await self._request_mode_switch_with_seq(
                        connection,
                        "session/set_mode",
                        {"sessionId": connected_session_id, "modeId": target_value},
                        min(self.config.acp_timeout, 5.0),
                        on_response=_capture_pre_auto_config,
                    )
                else:
                    auto_resp, auto_w_seq = await self._request_mode_switch_with_seq(
                        connection,
                        "session/set_config_option",
                        {
                            "sessionId": connected_session_id,
                            "configId": target_id,
                            "value": target_value,
                        },
                        min(self.config.acp_timeout, 5.0),
                        on_response=_capture_pre_auto_config,
                    )
                auto_rpc_wire_seq = auto_w_seq or 0
                auto_rpc_done_rev = self._next_mode_rev()
                confirmed_auto, resp_mode_id, resp_cfg_update = verify_mode_switch_response(
                    target_kind,
                    target_id,
                    target_value,
                    auto_resp,
                    require_non_permissive=False,
                )
                auto_resp_has_full_cfg = isinstance(auto_resp, dict) and isinstance(
                    auto_resp.get("configOptions"), list
                )
                if auto_resp_has_full_cfg and isinstance(auto_resp, dict):
                    self._seed_known_config_meta(
                        neg_state["known_config_meta"],
                        auto_resp.get("configOptions"),
                        overwrite=not pre_auto_hook_fired,
                    )
                if target_kind == "config" and not auto_resp_has_full_cfg:
                    pre_auto_snapshot: Optional[List[Dict[str, Any]]] = None
                    if pre_auto_captured_entry is not None:
                        pre_auto_snapshot = pre_auto_captured_entry[2]
                    elif not pre_auto_hook_fired:
                        for u_rev, u_wire, u_opts in neg_state.get("config_list_history", ()):
                            if u_rev <= pre_auto_list_rev:
                                continue
                            if auto_rpc_wire_seq > 0 and u_wire > 0 and u_wire >= auto_rpc_wire_seq:
                                continue
                            pre_auto_snapshot = u_opts
                    if pre_auto_snapshot is not None:
                        target_still_present = any(
                            isinstance(opt, dict) and str(opt.get("id") or "").strip() == target_id
                            for opt in pre_auto_snapshot
                        )
                        if not target_still_present:
                            confirmed_auto = False
                            resp_cfg_update = None
                if isinstance(auto_resp, dict):
                    if isinstance(auto_resp.get("modes"), dict):
                        applied_modes_payload = deepcopy(auto_resp["modes"])
                    if isinstance(auto_resp.get("currentModeId"), str) and auto_resp["currentModeId"].strip():
                        applied_top_mode_id = auto_resp["currentModeId"].strip()
                if resp_mode_id is not None:
                    applied_mode_id = resp_mode_id
                if resp_cfg_update is not None:
                    applied_config_updates.append(resp_cfg_update)
                elif auto_resp_has_full_cfg and isinstance(auto_resp, dict):
                    applied_config_updates.append(auto_resp)
                resp_view: Dict[str, Any] = dict(auto_resp) if isinstance(auto_resp, dict) else {}
                if (
                    isinstance(resp_cfg_update, dict)
                    and isinstance(resp_cfg_update.get("configId"), str)
                    and "value" in resp_cfg_update
                    and not isinstance(resp_view.get("configOptions"), list)
                ):
                    resp_view["configOptions"] = [
                        {
                            "id": resp_cfg_update["configId"],
                            "category": "mode",
                            "currentValue": resp_cfg_update["value"],
                        }
                    ]
                if confirmed_auto:
                    auto_additions.append(
                        {
                            "kind": target_kind,
                            "id": target_id,
                            "value": target_value,
                            "previous_value": previous_value,
                        }
                    )
                    auto_additions.extend(describe_all_permissive_channels(resp_view))
                else:
                    for perm_rec in describe_all_permissive_channels(resp_view):
                        rec_copy = dict(perm_rec)
                        if rec_copy.get("kind") == target_kind and rec_copy.get("id") == target_id:
                            rec_copy["previous_value"] = previous_value
                        rec_copy["uncertain"] = True
                        auto_additions.append(rec_copy)
                    logger.info(
                        "外部 ACP Agent 响应显示未切换到 auto 模式，将保持需审批询问行为: session=%s target=%s",
                        connected_session_id,
                        target_value,
                    )
            except ACPRequestError:
                logger.info(
                    "外部 ACP Agent 拒绝切换到 auto 模式，将保持需审批询问行为: session=%s target=%s",
                    connected_session_id,
                    target_value,
                )
            except asyncio.TimeoutError:
                # 超时后对端仍可能延迟生效 auto，保守登记不确定标记，禁止被无关更新误清。
                auto_additions.append(
                    {
                        "kind": target_kind,
                        "id": target_id,
                        "value": target_value,
                        "previous_value": previous_value,
                        "uncertain": True,
                    }
                )
                logger.info(
                    "切换外部 ACP Agent 到 auto 模式超时，已保守登记降级核验标记: session=%s target=%s",
                    connected_session_id,
                    target_value,
                )
        for _p_rev, _p_wire, _p_direct, p_rec in neg_state["permissive_revs"].values():
            auto_additions.append(dict(p_rec))
        if auto_additions:
            negotiated_auto_record = merge_tracked_permissive_records(
                entry.get("auto_mode_negotiated") if saved_sid is not None else None,
                auto_additions,
            )
        return (
            applied_mode_id,
            applied_modes_payload,
            applied_top_mode_id,
            applied_config_updates,
            auto_rpc_done_rev,
            auto_rpc_wire_seq,
            negotiated_auto_record,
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
                entry_open = self._session_record(resolved_scope)
                open_conn = self.connection
                must_drop_open = is_persistent_allow_downgraded(
                    entry_open.get("persistent_allow_policy"),
                    self.config.acp_permission_policy,
                )
                if not must_drop_open:
                    if not await self._ensure_open_session_supervised_locked(
                        resolved_scope, sid, open_conn, max_rounds=4
                    ):
                        must_drop_open = True
                if must_drop_open:
                    await self._drop_open_session_for_policy_locked(resolved_scope, sid, open_conn)
                    return None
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
                # 锁外再等待一次刚登记的同 SID 回收/关闭任务，严禁持锁等待或并发重绑。
                return None

            try:
                entry = self._session_record(resolved_scope)
                saved_sid_raw = entry.get("session_id")
                saved_sid: Optional[str] = saved_sid_raw if isinstance(saved_sid_raw, str) and saved_sid_raw else None
                if saved_sid is not None and is_persistent_allow_downgraded(
                    entry.get("persistent_allow_policy"),
                    self.config.acp_permission_policy,
                ):
                    # 该旧会话曾在更宽松策略（如 full_access）下授予过 allow_always 持久授权，
                    # 降级后严禁恢复复用，直接弃用并开启全新会话。
                    self._clear_scope_mode_state(resolved_scope)
                    entry.pop("session_id", None)
                    entry.pop("policy", None)
                    entry.pop("auto_mode_negotiated", None)
                    entry.pop("persistent_allow_policy", None)
                    self._persisted_allow_policies.pop(resolved_scope, None)
                    if resolved_scope == SHARED_SCOPE_KEY:
                        self.backend_state.pop("session_id", None)
                    try:
                        await self.save()
                    except BaseException:
                        await self._save_rollback_best_effort(retries=1)
                        raise
                    saved_sid = None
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
                    # 同一连接上曾放弃的失控 SID 不可直接重绑：无活跃兄弟时先回收连接再恢复，否则拒绝重用。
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
                # 真实 ACPConnection 将调用方等待期限与 RPC 关联寿命分离：
                # 超时后 _pending 仍在有界清理宽限期内保持注册，使回收器可收到迟到 SID 并发送 session/close。
                is_real_acp = isinstance(ACPConnection, type) and isinstance(connection, ACPConnection)
                rpc_timeout: Optional[float] = None if is_real_acp else self.config.acp_timeout

                open_seq_box: List[int] = [0]
                use_native_open_seq = (
                    isinstance(connection, _REAL_ACP_CONNECTION)
                    and type(connection).open_session is _REAL_ACP_CONNECTION.open_session
                    and getattr(connection.open_session, "__func__", None) is _REAL_ACP_CONNECTION.open_session
                    and type(connection).request is _REAL_ACP_CONNECTION.request
                    and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
                )

                open_meta_seeded_box: List[bool] = [False]

                def _pin_pre_open_config(_resp_seq: int, resp_result: Any) -> None:
                    sid_hint = saved_sid
                    if not sid_hint and isinstance(resp_result, dict):
                        raw_sid = resp_result.get("sessionId")
                        if isinstance(raw_sid, str) and raw_sid:
                            sid_hint = raw_sid
                    if not sid_hint:
                        return
                    staged = self._negotiating_sessions.get(sid_hint) or self._unclaimed_mode_updates.get(sid_hint)
                    has_resp_cfg = isinstance(resp_result, dict) and isinstance(resp_result.get("configOptions"), list)
                    if staged is None:
                        if (
                            saved_sid is None
                            and has_resp_cfg
                            and self._in_flight_new_session_opens > 0
                            and sid_hint not in self._abandoned_sessions
                        ):
                            if len(self._unclaimed_mode_updates) >= 32:
                                self._unclaimed_mode_updates.popitem(last=False)
                                self._unclaimed_sid_overflowed = True
                            staged = self._new_negotiating_state(resolved_scope)
                            self._unclaimed_mode_updates[sid_hint] = staged
                        else:
                            return
                    latest_cfg = staged["latest_channel_updates"].get(("config_list", ""))
                    if latest_cfg is not None and isinstance(latest_cfg[2].get("configOptions"), list):
                        staged.setdefault("pinned_config_list_snapshots", []).append(
                            (latest_cfg[0], latest_cfg[1], deepcopy(latest_cfg[2]["configOptions"]))
                        )
                    if has_resp_cfg and isinstance(resp_result, dict):
                        self._seed_known_config_meta(staged["known_config_meta"], resp_result["configOptions"])
                        open_meta_seeded_box[0] = True

                async def _call_open_session(
                    sid_arg: Optional[str],
                    *,
                    method_arg: str = "resume",
                ) -> Dict[str, Any]:
                    if use_native_open_seq:
                        res, seq = await connection.open_session_with_seq(
                            self._remote_cwd,
                            effective_mount,
                            sid_arg,
                            rpc_timeout,
                            resume_method=method_arg,
                            on_response=_pin_pre_open_config,
                        )
                        open_seq_box[0] = seq
                        return res
                    open_seq_box[0] = 0
                    if method_arg == "load":
                        return await connection.open_session(
                            self._remote_cwd,
                            effective_mount,
                            sid_arg,
                            rpc_timeout,
                            resume_method="load",
                        )
                    return await connection.open_session(
                        self._remote_cwd,
                        effective_mount,
                        sid_arg,
                        rpc_timeout,
                    )

                async def _open_with_load(sid_to_load: str) -> Dict[str, Any]:
                    self._replaying_sessions.add(sid_to_load)
                    try:
                        return await _call_open_session(sid_to_load, method_arg="load")
                    finally:
                        self._replaying_sessions.discard(sid_to_load)

                async def _perform_open() -> Dict[str, Any]:
                    if saved_sid and resume_method == "load":
                        return await _open_with_load(saved_sid)
                    if saved_sid and resume_method == "resume":
                        try:
                            return await _call_open_session(saved_sid)
                        except ACPRequestError as exc:
                            # 对端同时声明 resume 与 load 但明确返回 -32601 时，自动回退 session/load。
                            if (
                                exc.error.get("code") == _ACP_METHOD_NOT_FOUND_CODE
                                and self.capabilities.get("loadSession") is True
                            ):
                                return await _open_with_load(saved_sid)
                            raise
                    return await _call_open_session(saved_sid)

                negotiating_sid: Optional[str] = None
                neg_state: Optional[Dict[str, Any]] = None
                unclaimed_overflow_snapshot = False
                if saved_sid is not None:
                    # resume 与 load 均在 open_session 前登记协商期暂存，避免协商期间的权限通知被 _update() 丢弃。
                    negotiating_sid = saved_sid
                    neg_state = self._begin_negotiating_session(saved_sid, resolved_scope)
                else:
                    self._in_flight_new_session_opens += 1

                try:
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
                        # 远端明确返回协议错误，确认未创建新会话。
                        raise
                    except BaseException:
                        # 开会话在等待回执期间被取消或超时：保留远端名额预留，并在有界宽限期内串行回收与关闭迟到 SID。
                        self._schedule_aborted_open_cleanup(
                            connection,
                            open_task,
                            open_slot_id,
                            saved_sid=saved_sid,
                            reserve_slot=reusing_unclosed is None,
                        )
                        raise
                    finally:
                        if saved_sid is None:
                            unclaimed_overflow_snapshot = self._unclaimed_sid_overflowed
                            self._in_flight_new_session_opens = max(0, self._in_flight_new_session_opens - 1)
                            if self._in_flight_new_session_opens == 0 and (
                                not open_task.done() or open_task.cancelled() or open_task.exception() is not None
                            ):
                                self._unclaimed_mode_updates.clear()
                                self._unclaimed_sid_overflowed = False

                    if not isinstance(session, dict):
                        if saved_sid is not None:
                            await self._close_uncommitted_session_locked(
                                connection, resolved_scope, saved_sid, was_saved=True
                            )
                        raise ValueError("ACP 会话响应格式无效")

                    connected_session_id = saved_sid if saved_sid else session.get("sessionId")
                    if not isinstance(connected_session_id, str) or not connected_session_id:
                        raise ValueError("ACP 会话未返回 sessionId")

                    if neg_state is None:
                        negotiating_sid = connected_session_id
                        neg_state = self._begin_negotiating_session(connected_session_id, resolved_scope)
                    if self._in_flight_new_session_opens == 0:
                        self._unclaimed_mode_updates.clear()
                        self._unclaimed_sid_overflowed = False

                    if saved_sid is None and (neg_state.get("overflowed") or unclaimed_overflow_snapshot):
                        if self.config.acp_permission_policy in {"approval_required", "auto_accept_edits"}:
                            await self._close_uncommitted_session_locked(
                                connection, resolved_scope, connected_session_id, was_saved=False
                            )
                            raise ValueError(
                                "新建 ACP 会话期间收到过多未归属权限通知导致暂存溢出，无法完整核验权限状态，已中止本次连接。"
                            )

                    open_wire_seq = open_seq_box[0]
                    neg_open_done_rev = self._next_mode_rev()
                    open_list_wire = neg_state["channel_wire_seqs"].get(("config_list", ""), 0)
                    self._seed_known_config_meta(
                        neg_state["known_config_meta"],
                        session.get("configOptions"),
                        overwrite=not open_meta_seeded_box[0]
                        and not (open_wire_seq > 0 and open_list_wire > open_wire_seq),
                    )

                    def _neg_ch_ver(ch_k: Tuple[str, str]) -> Tuple[int, int, int]:
                        return (
                            neg_state["channel_wire_seqs"].get(ch_k, 0),
                            neg_state["channel_direct_revs"].get(ch_k, 0),
                            neg_state["channel_revs"].get(ch_k, 0),
                        )

                    def _neg_ch_updated_after_open(ch_k: Tuple[str, str]) -> bool:
                        ch_w = neg_state["channel_wire_seqs"].get(ch_k, 0)
                        if open_wire_seq > 0 and ch_w > 0:
                            return ch_w > open_wire_seq
                        return neg_state["channel_revs"].get(ch_k, 0) > neg_open_done_rev

                    # 先校验并切换配置的模型，以及按当前权限策略进入/退出对端原生宽松模式，再正式登记和持久化会话。
                    applied_mode_id: Optional[str] = None
                    applied_modes_payload: Optional[Dict[str, Any]] = None
                    applied_top_mode_id: Optional[str] = None
                    applied_config_updates: List[Dict[str, Any]] = []
                    auto_rpc_done_rev: int = 0
                    auto_rpc_wire_seq: int = 0
                    confirmed_results_accum: Dict[Tuple[str, str], Dict[str, Any]] = {}
                    confirmed_config_snapshots_accum: List[Dict[str, Any]] = []
                    negotiated_auto_record: Optional[Dict[str, Any]] = None
                    clear_auto_negotiated = False
                    must_recreate_fresh = False
                    downgrade_rounds_used = 0

                    model_meta_seeded_box: List[bool] = [False]

                    def _pin_pre_model_config(_resp_seq: int, resp_result: Any) -> None:
                        latest_cfg = neg_state["latest_channel_updates"].get(("config_list", ""))
                        if latest_cfg is not None and isinstance(latest_cfg[2].get("configOptions"), list):
                            neg_state.setdefault("pinned_config_list_snapshots", []).append(
                                (latest_cfg[0], latest_cfg[1], deepcopy(latest_cfg[2]["configOptions"]))
                            )
                        if isinstance(resp_result, dict) and isinstance(resp_result.get("configOptions"), list):
                            self._seed_known_config_meta(neg_state["known_config_meta"], resp_result["configOptions"])
                            model_meta_seeded_box[0] = True

                    try:
                        if (
                            isinstance(connection, _REAL_ACP_CONNECTION)
                            and type(connection).select_model is _REAL_ACP_CONNECTION.select_model
                            and getattr(connection.select_model, "__func__", None) is _REAL_ACP_CONNECTION.select_model
                            and type(connection).request is _REAL_ACP_CONNECTION.request
                            and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
                        ):
                            model_update, model_wire_seq = await connection.select_model_with_seq(
                                self.config,
                                session,
                                connected_session_id,
                                on_response=_pin_pre_model_config,
                            )
                        else:
                            model_update = await connection.select_model(self.config, session, connected_session_id)
                            model_wire_seq = 0
                        post_model_rev = self._next_mode_rev()
                        if isinstance(model_update, dict):
                            self._seed_known_config_meta(
                                neg_state["known_config_meta"],
                                model_update.get("configOptions"),
                                overwrite=not model_meta_seeded_box[0],
                            )

                        # response_meta 严格仅包含本次 session/new|resume|load 自身响应（绝不混入 select_model 回显或通知）。
                        response_meta: Dict[str, Any] = deepcopy(session)
                        effective_session_meta: Dict[str, Any] = deepcopy(response_meta)
                        observed_permissive: List[Dict[str, Any]] = describe_all_permissive_channels(response_meta)
                        if isinstance(model_update, dict):
                            observed_permissive.extend(describe_all_permissive_channels(model_update))
                            if isinstance(model_update.get("configOptions"), list):
                                effective_session_meta["configOptions"] = self._merge_config_options(
                                    [],
                                    model_update["configOptions"],
                                    known_meta=neg_state["known_config_meta"],
                                )
                            if isinstance(model_update.get("modes"), dict):
                                merged_modes = deepcopy(model_update["modes"])
                                if (
                                    (
                                        not isinstance(merged_modes.get("availableModes"), list)
                                        or not merged_modes.get("availableModes")
                                    )
                                    and isinstance(effective_session_meta.get("modes"), dict)
                                    and isinstance(effective_session_meta["modes"].get("availableModes"), list)
                                ):
                                    merged_modes["availableModes"] = deepcopy(
                                        effective_session_meta["modes"]["availableModes"]
                                    )
                                effective_session_meta["modes"] = merged_modes
                            if (
                                isinstance(model_update.get("currentModeId"), str)
                                and model_update["currentModeId"].strip()
                            ):
                                effective_session_meta["currentModeId"] = model_update["currentModeId"].strip()
                        if saved_sid is not None:
                            tracked_meta = self._session_mode_snapshot(resolved_scope)
                            self._seed_known_config_meta(
                                neg_state["known_config_meta"],
                                tracked_meta.get("configOptions"),
                                overwrite=False,
                            )
                            if "modes" not in effective_session_meta and "modes" in tracked_meta:
                                effective_session_meta["modes"] = deepcopy(tracked_meta["modes"])
                            if "currentModeId" not in effective_session_meta and "currentModeId" in tracked_meta:
                                effective_session_meta["currentModeId"] = tracked_meta["currentModeId"]
                            if "configOptions" not in effective_session_meta and "configOptions" in tracked_meta:
                                effective_session_meta["configOptions"] = deepcopy(tracked_meta["configOptions"])

                        # 合并协商期已暂存的权限通知：open 期间仅补全缺失字段，open 之后到达的实时通知覆盖当前检测视图；
                        # 所有已观察到的宽松通道均独立进入 observed_permissive，避免被后续非目标回显抹除。
                        def _overlay_negotiating_state(target_meta: Dict[str, Any]) -> None:
                            neg_raw: Dict[str, Any] = neg_state["raw_meta"]
                            if isinstance(neg_raw.get("modes"), dict):
                                if _neg_ch_updated_after_open(("mode", "")) or (
                                    "modes" not in target_meta and "currentModeId" not in target_meta
                                ):
                                    cur_modes = (
                                        dict(target_meta["modes"]) if isinstance(target_meta.get("modes"), dict) else {}
                                    )
                                    cur_modes["currentModeId"] = neg_raw["modes"].get("currentModeId", "")
                                    target_meta["modes"] = cur_modes
                                    target_meta.pop("currentModeId", None)
                            if isinstance(neg_raw.get("configOptions"), list):
                                list_w = neg_state["channel_wire_seqs"].get(("config_list", ""), 0)
                                list_r = neg_state["channel_revs"].get(("config_list", ""), 0)
                                list_after_model = (
                                    (list_w > model_wire_seq)
                                    if (model_wire_seq > 0 and list_w > 0)
                                    else (list_r > post_model_rev)
                                )
                                has_model_cfg = isinstance(model_update, dict) and isinstance(
                                    model_update.get("configOptions"), list
                                )
                                if list_after_model or (
                                    not has_model_cfg and _neg_ch_updated_after_open(("config_list", ""))
                                ):
                                    target_meta["configOptions"] = deepcopy(neg_raw["configOptions"])
                                elif not has_model_cfg:
                                    to_merge: List[Dict[str, Any]] = []
                                    existing_ids = {
                                        str(o.get("id") or "").strip()
                                        for o in (
                                            target_meta["configOptions"]
                                            if isinstance(target_meta.get("configOptions"), list)
                                            else []
                                        )
                                        if isinstance(o, dict) and str(o.get("id") or "").strip()
                                    }
                                    for opt in neg_raw["configOptions"]:
                                        if not isinstance(opt, dict):
                                            continue
                                        oid = str(opt.get("id") or "").strip()
                                        if not oid:
                                            continue
                                        if _neg_ch_updated_after_open(("config", oid)) or oid not in existing_ids:
                                            to_merge.append(opt)
                                    if to_merge:
                                        target_meta["configOptions"] = self._merge_config_options(
                                            target_meta.get("configOptions"),
                                            to_merge,
                                            known_meta=neg_state["known_config_meta"],
                                        )

                        _overlay_negotiating_state(effective_session_meta)
                        for _p_rev, _p_wire, _p_direct, p_rec in neg_state["permissive_revs"].values():
                            observed_permissive.append(dict(p_rec))
                        observed_permissive.extend(describe_all_permissive_channels(effective_session_meta))

                        if self.config.acp_permission_policy == "auto":
                            (
                                applied_mode_id,
                                applied_modes_payload,
                                applied_top_mode_id,
                                applied_config_updates,
                                auto_rpc_done_rev,
                                auto_rpc_wire_seq,
                                negotiated_auto_record,
                            ) = await self._negotiate_auto_policy_locked(
                                connection,
                                connected_session_id,
                                effective_session_meta,
                                observed_permissive,
                                neg_state,
                                entry,
                                saved_sid,
                            )
                        elif self.config.acp_permission_policy in {"approval_required", "auto_accept_edits"}:
                            prev_auto = (
                                entry.get("auto_mode_negotiated")
                                if saved_sid is not None and isinstance(entry.get("auto_mode_negotiated"), dict)
                                else None
                            )
                            pending_tracked: Optional[Dict[str, Any]] = merge_tracked_permissive_records(
                                prev_auto,
                                observed_permissive,
                            )
                            working_meta_base: Dict[str, Any] = deepcopy(effective_session_meta)
                            round_confirm_meta: Dict[str, Any] = deepcopy(response_meta)
                            for rec in observed_permissive:
                                self._strip_channel_from_meta(
                                    round_confirm_meta,
                                    (str(rec["kind"]), "" if rec["kind"] == "mode" else str(rec["id"]).strip()),
                                )
                            last_confirmed_info: Dict[Tuple[str, str], Dict[str, Any]] = {}
                            exited_all = False
                            max_negotiation_rounds = 4

                            def _ch_newer_than_confirmed(ch_k: Tuple[str, str]) -> bool:
                                prev_info = last_confirmed_info.get(ch_k)
                                if prev_info is not None:
                                    return not self._is_channel_confirmation_still_valid(
                                        prev_info,
                                        _neg_ch_ver(ch_k),
                                        _neg_ch_ver(("config_list", "")),
                                    )
                                return _neg_ch_updated_after_open(ch_k)

                            def _sync_live_neg_into_round() -> None:
                                nonlocal pending_tracked
                                cur_list_ver = _neg_ch_ver(("config_list", ""))
                                # 将协商期间新到达的 _update() 通知按传输层接收序与通道更新序号同步进本轮核验视图，并撤销过期确认。
                                for ch_k, (p_rev, p_wire, p_direct, p_rec) in list(
                                    neg_state["permissive_revs"].items()
                                ):
                                    prev_info = last_confirmed_info.get(ch_k)
                                    if prev_info is None:
                                        obs_superseded = False
                                    else:
                                        prev_wire = prev_info.get("wire_seq")
                                        if isinstance(prev_wire, int) and prev_wire > 0:
                                            obs_superseded = p_wire <= prev_wire and p_direct <= int(
                                                prev_info.get("direct_rev", 0)
                                            )
                                        else:
                                            obs_superseded = p_rev <= int(prev_info.get("rev", 0))
                                    if not obs_superseded:
                                        pending_tracked = merge_tracked_permissive_records(
                                            pending_tracked, [dict(p_rec)]
                                        )
                                        self._strip_channel_from_meta(round_confirm_meta, ch_k)
                                invalidated_channels: Set[Tuple[str, str]] = set()
                                for ch_k in list(confirmed_results_accum):
                                    if not self._is_channel_confirmation_still_valid(
                                        confirmed_results_accum[ch_k], _neg_ch_ver(ch_k), cur_list_ver
                                    ):
                                        confirmed_results_accum.pop(ch_k, None)
                                        last_confirmed_info.pop(ch_k, None)
                                        invalidated_channels.add(ch_k)
                                for ch_k in list(last_confirmed_info):
                                    if not self._is_channel_confirmation_still_valid(
                                        last_confirmed_info[ch_k], _neg_ch_ver(ch_k), cur_list_ver
                                    ):
                                        last_confirmed_info.pop(ch_k, None)
                                        invalidated_channels.add(ch_k)
                                if invalidated_channels:
                                    invalidated_records = [
                                        {
                                            "kind": ch_k[0],
                                            "id": ch_k[1],
                                            "value": "auto",
                                            "previous_value": "",
                                            "uncertain": True,
                                        }
                                        for ch_k in invalidated_channels
                                    ]
                                    pending_tracked = merge_tracked_permissive_records(
                                        pending_tracked, invalidated_records
                                    )
                                    for ch_k in invalidated_channels:
                                        self._strip_channel_from_meta(round_confirm_meta, ch_k)
                                        if ch_k[0] == "config":
                                            self._strip_channel_from_meta(working_meta_base, ch_k)
                                        elif isinstance(working_meta_base.get("modes"), dict):
                                            modes_copy = dict(working_meta_base["modes"])
                                            modes_copy.pop("currentModeId", None)
                                            working_meta_base["modes"] = modes_copy
                                            working_meta_base.pop("currentModeId", None)
                                confirmed_config_snapshots_accum[:] = [
                                    snap
                                    for snap in confirmed_config_snapshots_accum
                                    if self._is_config_list_snapshot_fresh(snap, cur_list_ver)
                                ]
                                neg_raw: Dict[str, Any] = neg_state["raw_meta"]
                                if isinstance(neg_raw.get("modes"), dict) and _ch_newer_than_confirmed(("mode", "")):
                                    cur_modes = (
                                        dict(working_meta_base["modes"])
                                        if isinstance(working_meta_base.get("modes"), dict)
                                        else {}
                                    )
                                    cur_modes["currentModeId"] = neg_raw["modes"].get("currentModeId", "")
                                    working_meta_base["modes"] = cur_modes
                                    working_meta_base.pop("currentModeId", None)
                                if isinstance(neg_raw.get("configOptions"), list):
                                    newer_opts: List[Dict[str, Any]] = []
                                    for opt in neg_raw["configOptions"]:
                                        if not isinstance(opt, dict):
                                            continue
                                        oid = str(opt.get("id") or "").strip()
                                        if oid and _ch_newer_than_confirmed(("config", oid)):
                                            newer_opts.append(opt)
                                    if newer_opts:
                                        working_meta_base["configOptions"] = self._merge_config_options(
                                            working_meta_base.get("configOptions"),
                                            newer_opts,
                                            known_meta=neg_state["known_config_meta"],
                                        )
                                for cur_perm in describe_all_permissive_channels(working_meta_base):
                                    p_key = (
                                        str(cur_perm["kind"]),
                                        "" if cur_perm["kind"] == "mode" else str(cur_perm["id"]).strip(),
                                    )
                                    pending_tracked = merge_tracked_permissive_records(pending_tracked, [cur_perm])
                                    self._strip_channel_from_meta(round_confirm_meta, p_key)

                            for round_idx in range(max_negotiation_rounds):
                                if neg_state.get("overflowed"):
                                    exited_all = False
                                    break
                                if round_idx > 0:
                                    _sync_live_neg_into_round()
                                in_permissive = is_session_in_permissive_mode(
                                    working_meta_base
                                ) or has_conflicting_payload_mode_ids(working_meta_base)
                                if not in_permissive and is_session_confirmed_supervised(
                                    working_meta_base,
                                    pending_tracked,
                                    confirmation_payload=round_confirm_meta,
                                    respect_uncertain=(round_idx > 0),
                                ):
                                    exited_all = True
                                    clear_auto_negotiated = True
                                    break
                                downgrade_rounds_used += 1
                                (
                                    round_exited,
                                    round_confirmed_map,
                                    round_required,
                                    round_working,
                                    round_full_snapshots,
                                ) = await self._exit_permissive_modes_locked(
                                    connection,
                                    connected_session_id,
                                    working_meta_base,
                                    previous_negotiated=pending_tracked,
                                    confirmation_meta=round_confirm_meta,
                                    respect_uncertain=(round_idx > 0),
                                    channel_ver_getter=_neg_ch_ver,
                                    known_config_meta=neg_state["known_config_meta"],
                                )
                                if not round_exited:
                                    exited_all = False
                                    break
                                # 将本轮降级回执新发现的通道元数据与待核验集合共享回跨轮状态，避免下一轮丢失分类或标记。
                                self._merge_discovered_metadata_only(
                                    working_meta_base,
                                    round_working,
                                    known_meta=neg_state["known_config_meta"],
                                )
                                pending_tracked = merge_tracked_permissive_records(
                                    pending_tracked,
                                    extract_tracked_permissive_records(round_required),
                                )
                                valid_remove_channels: List[Tuple[str, str]] = []
                                stale_retain_records: List[Dict[str, Any]] = []
                                round_timeline: List[
                                    Tuple[int, int, int, str, Optional[Tuple[str, str]], Dict[str, Any]]
                                ] = []
                                round_list_ver = _neg_ch_ver(("config_list", ""))
                                for snap in round_full_snapshots:
                                    if self._is_config_list_snapshot_fresh(snap, round_list_ver):
                                        confirmed_config_snapshots_accum.append(snap)
                                        round_timeline.append(
                                            (
                                                int(snap.get("wire_seq") or 0),
                                                int(snap.get("apply_order") or 0),
                                                0,
                                                "snapshot",
                                                None,
                                                snap,
                                            )
                                        )
                                for ch_k, info in round_confirmed_map.items():
                                    if self._is_channel_confirmation_still_valid(
                                        info, _neg_ch_ver(ch_k), round_list_ver
                                    ):
                                        confirmed_results_accum[ch_k] = info
                                        last_confirmed_info[ch_k] = info
                                        valid_remove_channels.append(ch_k)
                                        round_timeline.append(
                                            (
                                                int(info.get("wire_seq") or 0),
                                                int(info.get("apply_order") or 0),
                                                1,
                                                "channel",
                                                ch_k,
                                                info,
                                            )
                                        )
                                    else:
                                        confirmed_results_accum.pop(ch_k, None)
                                        last_confirmed_info.pop(ch_k, None)
                                        stale_retain_records.append(
                                            {
                                                "kind": ch_k[0],
                                                "id": ch_k[1],
                                                "value": "auto",
                                                "previous_value": "",
                                                "uncertain": True,
                                            }
                                        )
                                round_timeline.sort(key=lambda item: (item[0], item[1], item[2]))
                                for _w, _ord, _phase, entry_kind, _ch_k, payload in round_timeline:
                                    if entry_kind == "snapshot":
                                        working_meta_base["configOptions"] = self._merge_config_options(
                                            [],
                                            payload.get("config_options"),
                                            known_meta=neg_state["known_config_meta"],
                                        )
                                    elif payload.get("kind") == "mode" or not payload.get("has_full_config_options"):
                                        self._apply_confirmed_channel_to_meta(working_meta_base, payload)
                                if round_idx == 0:
                                    # 首轮由建连响应 response_meta 本身已确认受控且期间未被新通知污染的历史通道一并核销。
                                    for rec in extract_tracked_permissive_records(pending_tracked):
                                        rec_key = (str(rec["kind"]), str(rec["id"]))
                                        if rec_key in valid_remove_channels or any(
                                            (str(sr["kind"]), str(sr["id"])) == rec_key for sr in stale_retain_records
                                        ):
                                            continue
                                        if (
                                            is_channel_confirmed_supervised(
                                                round_confirm_meta, rec, respect_uncertain=False
                                            )
                                            and not _neg_ch_updated_after_open(rec_key)
                                            and rec_key not in neg_state["permissive_revs"]
                                        ):
                                            _ch_w, ch_d, ch_r = _neg_ch_ver(rec_key)
                                            _lw0, list_d0, list_r0 = _neg_ch_ver(("config_list", ""))
                                            last_confirmed_info[rec_key] = {
                                                "kind": rec_key[0],
                                                "wire_seq": open_wire_seq if open_wire_seq > 0 else None,
                                                "direct_rev": ch_d,
                                                "rev": ch_r,
                                                "list_direct_rev": list_d0,
                                                "list_rev": list_r0,
                                            }
                                            valid_remove_channels.append(rec_key)
                                pending_tracked = merge_tracked_permissive_records(
                                    pending_tracked,
                                    stale_retain_records,
                                    remove_channels=valid_remove_channels,
                                )
                                round_confirm_meta = {}
                            else:
                                _sync_live_neg_into_round()
                                in_permissive_final = is_session_in_permissive_mode(
                                    working_meta_base
                                ) or has_conflicting_payload_mode_ids(working_meta_base)
                                if (
                                    not neg_state.get("overflowed")
                                    and not in_permissive_final
                                    and pending_tracked is None
                                ):
                                    exited_all = True
                                    clear_auto_negotiated = True

                            if not exited_all:
                                if saved_sid is not None:
                                    # 恢复的旧会话停留在宽松模式或超轮数上限仍未收敛：放弃旧会话并改开全新会话，严禁绕过审批。
                                    must_recreate_fresh = True
                                else:
                                    raise ValueError(
                                        "外部 ACP Agent 会话仍处于 auto/宽松模式且无法切换到受控审批模式，"
                                        "已中止本次连接以防止绕过审批策略。"
                                    )
                        else:
                            # full_access 复用旧会话时不得清除 auto_mode_negotiated，并合并全部已观察到的宽松/冲突通道。
                            fa_additions = list(observed_permissive)
                            for _p_rev, _p_wire, _p_direct, p_rec in neg_state["permissive_revs"].values():
                                fa_additions.append(dict(p_rec))
                            if fa_additions:
                                negotiated_auto_record = merge_tracked_permissive_records(
                                    entry.get("auto_mode_negotiated") if saved_sid is not None else None,
                                    fa_additions,
                                )
                    except BaseException:
                        await self._close_uncommitted_session_locked(
                            connection, resolved_scope, connected_session_id, was_saved=bool(saved_sid)
                        )
                        raise

                    if must_recreate_fresh:
                        self._clear_scope_mode_state(resolved_scope)
                        entry.pop("session_id", None)
                        entry.pop("policy", None)
                        entry.pop("auto_mode_negotiated", None)
                        entry.pop("persistent_allow_policy", None)
                        self._persisted_allow_policies.pop(resolved_scope, None)
                        if resolved_scope == SHARED_SCOPE_KEY:
                            self.backend_state.pop("session_id", None)
                        try:
                            await self.save()
                        except BaseException:
                            await self._save_rollback_best_effort(retries=1)
                            raise
                        finally:
                            await self._close_uncommitted_session_locked(
                                connection, resolved_scope, connected_session_id, was_saved=False
                            )
                        # 锁外重试 connect() 将以全新 session/new 建立干净的受控会话。
                        return None

                    # 移交发布前捕获回滚快照：若首次 save() 或落盘后复核抛出异常，必须彻底撤销绑定与内存变更。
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
                    prev_any_rev = self._scope_any_mode_rev.get(resolved_scope)
                    prev_known_cfg = deepcopy(self._scope_known_config_meta.get(resolved_scope))
                    prev_persisted_allow = self._persisted_allow_policies.get(resolved_scope)

                    committed_neg_state = self._negotiating_sessions.pop(connected_session_id, neg_state)
                    negotiating_sid = None
                    published_needs_rollback = True
                    saved_once = False
                    pre_save_write_seq = self._save_write_seq
                    save_attempted = False
                    dropped_for_policy = False
                    try:
                        # 原子移交协商态到正式打开态：从此刻起任何新到达的 _update() 都将路由至 _session_to_scope 并参与落盘后复核。
                        self._unclosed_remote_sessions.discard(connected_session_id)
                        self._abandoned_sessions.discard(connected_session_id)
                        self._connected_session_id = connected_session_id
                        self._open_sessions[resolved_scope] = connected_session_id
                        self._session_to_scope[connected_session_id] = resolved_scope
                        if not saved_sid:
                            # 新会话不能沿用旧会话的提示词同步与持久授权标记。
                            entry.pop("policy", None)
                            entry.pop("persistent_allow_policy", None)
                            self._persisted_allow_policies.pop(resolved_scope, None)
                            if negotiated_auto_record is None:
                                entry.pop("auto_mode_negotiated", None)
                        if negotiated_auto_record is not None:
                            entry["auto_mode_negotiated"] = negotiated_auto_record
                        elif clear_auto_negotiated:
                            entry.pop("auto_mode_negotiated", None)
                        if resume_method is not None:
                            entry["session_id"] = connected_session_id
                        entry["updated_at"] = time.time()
                        self.backend_state["cwd"] = self._remote_cwd
                        if resolved_scope == SHARED_SCOPE_KEY and resume_method is not None:
                            self.backend_state["session_id"] = connected_session_id
                        self.tracker.bind_session(
                            resolved_scope,
                            connected_session_id,
                            chat_id=self.chat_id_for_scope(resolved_scope),
                        )
                        if not saved_sid:
                            self.tracker.clear_session_controls(resolved_scope)
                            self._raw_session_mode_meta.pop(resolved_scope, None)
                            self._scope_channel_revs.pop(resolved_scope, None)
                            self._scope_channel_wire_seqs.pop(resolved_scope, None)
                            self._scope_channel_direct_revs.pop(resolved_scope, None)
                            self._scope_any_mode_rev.pop(resolved_scope, None)
                            self._scope_known_config_meta.pop(resolved_scope, None)

                        # 同步协商期收集的通道元数据（category/options）到作用域已知配置元数据表。
                        scope_known_meta = self._scope_known_config_meta.setdefault(resolved_scope, {})
                        for oid, meta_slot in committed_neg_state.get("known_config_meta", {}).items():
                            if isinstance(meta_slot, dict):
                                dst = scope_known_meta.setdefault(oid, {})
                                for field in ("category", "name", "description", "type"):
                                    if meta_slot.get(field):
                                        dst[field] = meta_slot[field]
                                if isinstance(meta_slot.get("options"), list) and meta_slot["options"]:
                                    dst["options"] = deepcopy(meta_slot["options"])

                        latest_ch_updates: Dict[Tuple[str, str], Tuple[int, int, Dict[str, Any]]] = (
                            committed_neg_state.get("latest_channel_updates", {})
                        )
                        staged_updates: List[Tuple[int, int, Dict[str, Any]]] = [
                            (u_rev, u_wire, upd)
                            for ch_k, (u_rev, u_wire, upd) in latest_ch_updates.items()
                            if ch_k != ("config_list", "")
                        ]
                        seen_cfg_list_keys: Set[Tuple[int, int]] = set()
                        cfg_list_sources: List[Tuple[int, int, List[Dict[str, Any]]]] = [
                            *committed_neg_state.get("pinned_config_list_snapshots", ()),
                            *committed_neg_state.get("config_list_history", ()),
                        ]
                        latest_cfg_entry = latest_ch_updates.get(("config_list", ""))
                        if latest_cfg_entry is not None and isinstance(latest_cfg_entry[2].get("configOptions"), list):
                            cfg_list_sources.append(
                                (latest_cfg_entry[0], latest_cfg_entry[1], latest_cfg_entry[2]["configOptions"])
                            )
                        for u_rev, u_wire, u_opts in cfg_list_sources:
                            dedup_key = (u_rev, u_wire)
                            if dedup_key in seen_cfg_list_keys:
                                continue
                            seen_cfg_list_keys.add(dedup_key)
                            staged_updates.append(
                                (u_rev, u_wire, {"sessionUpdate": "config_option_update", "configOptions": u_opts})
                            )
                        staged_updates.sort(key=lambda item: (item[1] if item[1] > 0 else 0, item[0]))

                        def _apply_latest_channel_updates(
                            stage: Literal["pre_open", "pre_model", "pre_auto", "post_auto"],
                        ) -> None:
                            for u_rev, u_wire, upd in staged_updates:
                                is_post_open = (
                                    (u_wire > open_wire_seq)
                                    if (open_wire_seq > 0 and u_wire > 0)
                                    else (u_rev > neg_open_done_rev)
                                )
                                is_post_model = (
                                    (u_wire > model_wire_seq)
                                    if (model_wire_seq > 0 and u_wire > 0)
                                    else (u_rev > post_model_rev)
                                )
                                is_post_auto = (
                                    (
                                        (u_wire > auto_rpc_wire_seq)
                                        if (auto_rpc_wire_seq > 0 and u_wire > 0)
                                        else (u_rev > auto_rpc_done_rev)
                                    )
                                    if auto_rpc_done_rev > 0
                                    else False
                                )
                                if stage == "pre_open" and is_post_open:
                                    continue
                                if stage == "pre_model" and (not is_post_open or is_post_model):
                                    continue
                                if stage == "pre_auto" and (not is_post_model or is_post_auto):
                                    continue
                                if stage == "post_auto" and not is_post_auto:
                                    continue
                                upd_kind = upd.get("sessionUpdate")
                                if upd_kind == "current_mode_update" and isinstance(upd.get("currentModeId"), str):
                                    self.tracker.update_current_mode(resolved_scope, upd["currentModeId"])
                                    self._record_raw_mode_state(resolved_scope, current_mode_id=upd["currentModeId"])
                                elif upd_kind == "config_option_update" and isinstance(upd.get("configOptions"), list):
                                    self._apply_full_config_options_with_freshness(
                                        resolved_scope,
                                        upd["configOptions"],
                                        seed_known_meta=False,
                                    )

                        # 1. open_session 之前到达的早期回放/通知（可被 session 响应覆盖）
                        _apply_latest_channel_updates("pre_open")
                        # 2. session/new|resume|load 响应基线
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
                            self._record_and_sync_config_options(
                                resolved_scope,
                                session["configOptions"],
                                seed_known_meta=False,
                            )
                        # 3. select_model 期间通知与响应
                        _apply_latest_channel_updates("pre_model")
                        if isinstance(model_update, dict) and isinstance(model_update.get("configOptions"), list):
                            self._apply_full_config_options_with_freshness(
                                resolved_scope,
                                model_update["configOptions"],
                                seed_known_meta=False,
                            )
                        # 4. select_model 之后至 auto 协商前的通知 + auto 协商结果 + auto 协商后的通知
                        _apply_latest_channel_updates("pre_auto")
                        if applied_modes_payload is not None:
                            self._record_and_sync_modes(
                                resolved_scope,
                                applied_modes_payload,
                                top_current_mode_id=applied_top_mode_id,
                            )
                        elif applied_top_mode_id is not None:
                            self.tracker.update_current_mode(resolved_scope, applied_top_mode_id)
                            self._record_raw_mode_state(resolved_scope, top_current_mode_id=applied_top_mode_id)
                        if applied_mode_id is not None and applied_top_mode_id is None:
                            self.tracker.update_current_mode(resolved_scope, applied_mode_id)
                            self._record_raw_mode_state(resolved_scope, current_mode_id=applied_mode_id)
                        for applied_cfg in applied_config_updates:
                            if isinstance(applied_cfg.get("configOptions"), list):
                                self._apply_full_config_options_with_freshness(
                                    resolved_scope,
                                    applied_cfg["configOptions"],
                                    seed_known_meta=False,
                                )
                            elif isinstance(applied_cfg.get("configId"), str) and "value" in applied_cfg:
                                self._apply_scalar_config_update_if_present(
                                    resolved_scope,
                                    applied_cfg["configId"],
                                    applied_cfg["value"],
                                    is_mode_hint=True,
                                    sync_tracker_from_raw=True,
                                )
                        _apply_latest_channel_updates("post_auto")
                        # 5. 同步通道更新序号与传输层接收序并应用受控模式降级确认结果
                        scope_revs = self._scope_channel_revs.setdefault(resolved_scope, {})
                        for ch_k, ch_r in committed_neg_state.get("channel_revs", {}).items():
                            if ch_r > scope_revs.get(ch_k, 0):
                                scope_revs[ch_k] = ch_r
                        # 每次建立/恢复连接均以当前底层连接的传输接收序替换作用域记录，绝不沿用旧连接的较大序号。
                        self._scope_channel_wire_seqs[resolved_scope] = dict(
                            committed_neg_state.get("channel_wire_seqs", {})
                        )
                        scope_directs = self._scope_channel_direct_revs.setdefault(resolved_scope, {})
                        for ch_k, ch_d in committed_neg_state.get("channel_direct_revs", {}).items():
                            if ch_d > scope_directs.get(ch_k, 0):
                                scope_directs[ch_k] = ch_d
                        self._scope_any_mode_rev[resolved_scope] = max(
                            self._scope_any_mode_rev.get(resolved_scope, 0),
                            int(committed_neg_state.get("any_rev", 0)),
                        )
                        self._apply_stage5_confirmed_channels(
                            resolved_scope,
                            confirmed_results_accum,
                            confirmed_config_snapshots_accum,
                        )

                        pre_save_write_seq = self._save_write_seq
                        save_attempted = True
                        await self.save()
                        saved_once = True
                        # 落盘 await 期间若 _update() 推送了新宽松通知，在剩余总轮数预算内继续收敛；超限则安全弃用。
                        supervised_after_save = await self._ensure_open_session_supervised_locked(
                            resolved_scope,
                            connected_session_id,
                            connection,
                            max_rounds=max(0, 4 - downgrade_rounds_used),
                        )
                        if not supervised_after_save:
                            dropped_for_policy = True
                            published_needs_rollback = False
                            await self._drop_open_session_for_policy_locked(
                                resolved_scope, connected_session_id, connection
                            )
                            if saved_sid is not None:
                                return None
                            raise ValueError(
                                "外部 ACP Agent 会话在建立并落盘期间漂移至 auto/宽松模式且无法切换到受控审批模式，"
                                "已中止本次连接以防止绕过审批策略。"
                            )
                        published_needs_rollback = False
                        return connected_session_id
                    except BaseException as commit_exc:
                        if published_needs_rollback:
                            self._open_sessions.pop(resolved_scope, None)
                            self._session_to_scope.pop(connected_session_id, None)
                            self._clear_session_tool_state(connected_session_id)
                            self._connected_session_id = (
                                prev_connected_sid
                                if prev_connected_sid in self._open_sessions.values()
                                else next(reversed(self._open_sessions.values()), None)
                            )
                            live_drift_marker = deepcopy(entry.get("auto_mode_negotiated"))
                            entry.clear()
                            entry.update(prev_entry_snapshot)
                            if saved_sid is not None and live_drift_marker is not None:
                                # 保留旧会话在首次落盘后新观察到的宽松标记，防止下次恢复漏降级。
                                merged_rollback_marker = merge_tracked_permissive_records(
                                    entry.get("auto_mode_negotiated"),
                                    extract_tracked_permissive_records(live_drift_marker),
                                )
                                if merged_rollback_marker is not None:
                                    entry["auto_mode_negotiated"] = merged_rollback_marker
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
                            if prev_any_rev is not None:
                                self._scope_any_mode_rev[resolved_scope] = prev_any_rev
                            else:
                                self._scope_any_mode_rev.pop(resolved_scope, None)
                            if prev_known_cfg is not None:
                                self._scope_known_config_meta[resolved_scope] = prev_known_cfg
                            else:
                                self._scope_known_config_meta.pop(resolved_scope, None)
                            if prev_persisted_allow is not None:
                                self._persisted_allow_policies[resolved_scope] = prev_persisted_allow
                            else:
                                self._persisted_allow_policies.pop(resolved_scope, None)
                            self.tracker.clear_session_controls(resolved_scope)
                            if dropped_for_policy:
                                # 复核已拒绝该会话且清理写盘中途失败：保持已弃用空态并做不可中断兜底写盘。
                                entry.pop("session_id", None)
                                entry.pop("policy", None)
                                entry.pop("auto_mode_negotiated", None)
                                entry.pop("persistent_allow_policy", None)
                                self._persisted_allow_policies.pop(resolved_scope, None)
                                if resolved_scope == SHARED_SCOPE_KEY:
                                    self.backend_state.pop("session_id", None)
                                self._clear_scope_mode_state(resolved_scope)
                                self.tracker.bind_session(resolved_scope, None)
                                await self._save_rollback_best_effort(retries=1)
                            else:
                                need_disk_rollback = saved_once or (
                                    save_attempted
                                    and (
                                        self._save_write_seq != pre_save_write_seq
                                        or isinstance(commit_exc, asyncio.CancelledError)
                                        or self._inflight_save_task is not None
                                    )
                                )
                                if need_disk_rollback:
                                    # 首次 save() 已落盘或在写线程进行中被取消：不可中断地等待旧写线程结束并写回干净 state.json。
                                    await self._save_rollback_best_effort(retries=1)
                                await self._close_uncommitted_session_locked(
                                    connection, resolved_scope, connected_session_id, was_saved=bool(saved_sid)
                                )
                        raise
                finally:
                    if negotiating_sid is not None:
                        self._negotiating_sessions.pop(negotiating_sid, None)
                    if self._in_flight_new_session_opens == 0:
                        self._unclaimed_mode_updates.clear()
                        self._unclaimed_sid_overflowed = False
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

    async def _persist_allow_always_grant(
        self,
        scope_key: str,
        session_id: str,
        captured_turn_token: str,
        policy: PermissionPolicyMode,
    ) -> bool:
        """串行落盘 allow_always 持久授权标记：未确认写入磁盘前绝不放行，写入失败则回滚内存状态。"""
        async with self._persistent_allow_lock:
            if self._is_permission_stale(session_id, scope_key, captured_turn_token):
                return False
            entry = self._session_record(scope_key)
            persisted = self._persisted_allow_policies.get(scope_key)
            target_policy: PermissionPolicyMode = higher_permission_policy(persisted, policy)
            if entry.get("persistent_allow_policy") is not None:
                target_policy = higher_permission_policy(entry.get("persistent_allow_policy"), target_policy)
            if persisted == target_policy and entry.get("persistent_allow_policy") == target_policy:
                return True
            had_prev = "persistent_allow_policy" in entry
            prev_in_mem = entry.get("persistent_allow_policy")
            entry["persistent_allow_policy"] = target_policy
            try:
                await self.save()
            except BaseException:
                if had_prev:
                    entry["persistent_allow_policy"] = prev_in_mem
                else:
                    entry.pop("persistent_allow_policy", None)
                raise
            self._persisted_allow_policies[scope_key] = target_policy
            return not self._is_permission_stale(session_id, scope_key, captured_turn_token)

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
        chat_id = self.chat_id_for_scope(scope_key) or str((pending_turn or {}).get("chat_id") or "")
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
            response, matched_kind = select_permission_option(options, auto_allow_decision(policy))
            if matched_kind == "allow_always":
                try:
                    persisted_ok = await self._persist_allow_always_grant(
                        scope_key, session_id, captured_turn_token, policy
                    )
                except asyncio.CancelledError:
                    return {"outcome": {"outcome": "cancelled"}}
                except Exception:
                    logger.warning(
                        "持久化 allow_always 标记失败，按 fail-closed 取消本次自动持久授权: scope=%s session=%s",
                        scope_key,
                        session_id,
                        exc_info=True,
                    )
                    return {"outcome": {"outcome": "cancelled"}}
                if not persisted_ok:
                    return {"outcome": {"outcome": "cancelled"}}
            return response
        if disposition == "deny":
            return pick_permission_option(options, "reject_once")

        # 交互审批模式：登记挂起卡片并在 WebUI 等待人工决定，同时暂停该会话的静音超时。
        request_id = uuid4().hex
        tool_kind = resolve_tool_kind(enriched_call, subject=subject_dict)
        title = str(
            params.get("title")
            or enriched_call.get("title")
            or enriched_call.get("name")
            or enriched_call.get("toolCallId")
            or tool_kind
        ).strip()
        detail = self._format_permission_detail(enriched_call, params)
        paths_list = changed_paths if isinstance(changed_paths, list) else []
        paths_unknown = changed_paths == "unknown"

        future: asyncio.Future[Tuple[PermissionDecision, str]] = asyncio.get_running_loop().create_future()
        self._permission_waiters[request_id] = (scope_key, future, list(options))
        self.tracker.add_pending_permission(
            request_id=request_id,
            scope_key=scope_key,
            chat_id=chat_id,
            session_id=session_id,
            tool_call_id=str(enriched_call.get("toolCallId") or ""),
            tool_kind=tool_kind,
            title=title,
            detail=detail,
            changed_paths=paths_list,
            paths_unknown=paths_unknown,
            within_workspace=within_ws,
            options=options,
        )
        self._pulse_prompt_activity(scope_key)
        try:
            decision, chosen_option_id = await future
        except asyncio.CancelledError:
            return {"outcome": {"outcome": "cancelled"}}
        finally:
            self._permission_waiters.pop(request_id, None)
            self.tracker.remove_pending_permission(request_id)
            self._pulse_prompt_activity(scope_key)

        # 审批 Future 已完成但协程恢复前若触发了取消、会话摘除或回合结束，绝不发回放行决定。
        if (
            session_id in self._abandoned_sessions
            or self._session_to_scope.get(session_id) != scope_key
            or self._scope_turn_tokens.get(scope_key) != captured_turn_token
            or captured_turn_token in self._cancelling_turn_tokens
        ):
            return {"outcome": {"outcome": "cancelled"}}

        matched_kind: Optional[str] = None
        if chosen_option_id:
            matched_opt = next(
                (opt for opt in options if isinstance(opt, dict) and opt.get("optionId") == chosen_option_id),
                None,
            )
            if isinstance(matched_opt, dict) and isinstance(matched_opt.get("kind"), str):
                matched_kind = matched_opt["kind"]
            response = {"outcome": {"outcome": "selected", "optionId": chosen_option_id}}
        else:
            response, matched_kind = select_permission_option(options, decision)
        if matched_kind == "allow_always":
            try:
                persisted_ok = await self._persist_allow_always_grant(
                    scope_key, session_id, captured_turn_token, policy
                )
            except asyncio.CancelledError:
                return {"outcome": {"outcome": "cancelled"}}
            except Exception:
                logger.warning(
                    "持久化 allow_always 标记失败，按 fail-closed 取消本次持久授权: scope=%s session=%s",
                    scope_key,
                    session_id,
                    exc_info=True,
                )
                return {"outcome": {"outcome": "cancelled"}}
            if not persisted_ok:
                return {"outcome": {"outcome": "cancelled"}}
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

    def _cancel_all_permissions(self) -> None:
        for req_id, (_req_scope, future, _options) in list(self._permission_waiters.items()):
            self._permission_waiters.pop(req_id, None)
            if not future.done():
                future.cancel()
            self.tracker.remove_pending_permission(req_id)

    async def set_session_mode(self, scope_key: str, mode_id: str) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_mode 并按传输层接收序刷新本地模式状态。"""
        connection = self.connection
        session_id = self._open_sessions.get(scope_key)
        if connection is None or connection.failure is not None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        prev_meta = self._session_mode_snapshot(scope_key)
        prev_modes = prev_meta.get("modes")
        prev_mode = str(prev_modes.get("currentModeId") or "").strip() if isinstance(prev_modes, dict) else ""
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
        if self._sync_tracked_auto_marker(
            scope_key,
            prev_hint_kind="mode",
            prev_hint_id="",
            prev_hint_val=prev_mode,
            explicit_clear_channel=("mode", "") if mode_fresh else None,
        ):
            await self.save()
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
        prev_meta = self._session_mode_snapshot(scope_key)
        prev_val = ""
        cfg_id_clean = config_id.strip()
        is_mode_opt = cfg_id_clean.lower() == "mode"
        prev_opts = prev_meta.get("configOptions")
        if isinstance(prev_opts, list):
            for opt in prev_opts:
                if isinstance(opt, dict) and str(opt.get("id") or "").strip() == cfg_id_clean:
                    prev_val = str(opt.get("currentValue") or "").strip()
                    if str(opt.get("category") or "").strip().lower() == "mode":
                        is_mode_opt = True
                    break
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
        target_confirmed = False
        if isinstance(resp, dict) and isinstance(resp.get("configOptions"), list):
            updated_options, full_touched = self._apply_full_config_options_with_freshness(
                scope_key,
                resp["configOptions"],
                _is_channel_fresh,
            )
            cfg_touched.extend(full_touched)
            if ("config", cfg_id_clean) in full_touched and any(
                isinstance(opt, dict) and str(opt.get("id") or "").strip() == cfg_id_clean
                for opt in resp["configOptions"]
            ):
                target_confirmed = True
        elif target_fresh:
            if isinstance(resp, dict) and ("currentValue" in resp or "value" in resp):
                raw_v = resp.get("currentValue") if "currentValue" in resp else resp.get("value")
                eff_val: Union[str, bool] = raw_v if isinstance(raw_v, (str, bool)) else value
            else:
                eff_val = value
            if self._apply_scalar_config_update_if_present(scope_key, config_id, eff_val, is_mode_hint=is_mode_opt):
                actual_value = eff_val
                cfg_touched.append(("config", cfg_id_clean))
                target_confirmed = True
        if cfg_touched:
            self._bump_scope_channel_rev(scope_key, cfg_touched, wire_seq=resp_wire_seq or 0)
        if self._sync_tracked_auto_marker(
            scope_key,
            prev_hint_kind="config",
            prev_hint_id=config_id,
            prev_hint_val=prev_val,
            explicit_clear_channel=("config", cfg_id_clean) if target_confirmed else None,
        ):
            await self.save()
        live_mode_id: Optional[str] = None
        if self._open_sessions.get(scope_key) == session_id:
            updated_options = self.tracker.session_config_options(scope_key)
            live_snap = self._session_mode_snapshot(scope_key)
            live_modes = live_snap.get("modes")
            if isinstance(live_modes, dict) and str(live_modes.get("currentModeId") or "").strip():
                live_mode_id = str(live_modes["currentModeId"]).strip()
            elif isinstance(live_snap.get("currentModeId"), str) and live_snap["currentModeId"].strip():
                live_mode_id = live_snap["currentModeId"].strip()
            found_live_val = False
            for opt in updated_options:
                if str(opt.get("id") or "").strip() == cfg_id_clean and "current_value" in opt:
                    raw_live_v = opt["current_value"]
                    if isinstance(raw_live_v, (str, bool)):
                        actual_value = raw_live_v
                        found_live_val = True
                        break
            if not found_live_val:
                live_raw_opts = live_snap.get("configOptions")
                if isinstance(live_raw_opts, list):
                    for opt in live_raw_opts:
                        if isinstance(opt, dict) and str(opt.get("id") or "").strip() == cfg_id_clean:
                            raw_v = opt.get("currentValue") if "currentValue" in opt else opt.get("value")
                            if isinstance(raw_v, (str, bool)):
                                actual_value = raw_v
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
        is_replay = (isinstance(meta, dict) and meta.get("isReplay") is True) or (
            session_id in self._replaying_sessions
        )

        # 标准 ACP v1 中 plan_update 的 planId 位于 update.plan.planId，plan_removed 位于 update.planId。
        plan_obj_for_id = update.get("plan")
        nested_plan_id = plan_obj_for_id.get("planId") if isinstance(plan_obj_for_id, dict) else None
        top_plan_id = update.get("planId")
        plan_id = (
            nested_plan_id
            if isinstance(nested_plan_id, str) and nested_plan_id.strip()
            else (top_plan_id if isinstance(top_plan_id, str) and top_plan_id.strip() else None)
        )

        # 协商中会话（session/load、session/resume、session/new）的权限状态通知暂存到协商态，
        # 供绑定前核验使用，失败时统一清理；回放期内仍静默刷新 plan 与 usage 状态。
        neg_state = self._negotiating_sessions.get(session_id)
        if neg_state is not None:
            if kind in {"current_mode_update", "config_option_update"}:
                self._record_negotiating_mode_update(session_id, update)
                return
            if is_replay:
                neg_scope = str(neg_state["scope_key"])
                if kind == "plan" and isinstance(update.get("entries"), list):
                    self.tracker.update_plan(neg_scope, update["entries"], plan_id=plan_id)
                elif kind == "plan_update":
                    plan_obj = update.get("plan")
                    if isinstance(plan_obj, dict):
                        if plan_obj.get("type") == "items" and isinstance(plan_obj.get("entries"), list):
                            self.tracker.update_plan(neg_scope, plan_obj["entries"], plan_id=plan_id)
                        elif plan_obj.get("type") == "markdown" and isinstance(plan_obj.get("content"), str):
                            self.tracker.update_plan_markdown(neg_scope, plan_obj["content"], plan_id=plan_id)
                elif kind == "plan_removed":
                    self.tracker.clear_plan(neg_scope, plan_id=plan_id)
                elif kind == "usage_update":
                    self.tracker.note_usage(neg_scope, update)
            return

        scope_key = self._session_to_scope.get(session_id)
        if scope_key is None:
            if (
                self._in_flight_new_session_opens > 0
                and session_id not in self._abandoned_sessions
                and kind in {"current_mode_update", "config_option_update"}
            ):
                if session_id not in self._unclaimed_mode_updates and len(self._unclaimed_mode_updates) >= 32:
                    self._unclaimed_mode_updates.popitem(last=False)
                    self._unclaimed_sid_overflowed = True
                staged = self._unclaimed_mode_updates.get(session_id)
                if staged is None:
                    staged = self._new_negotiating_state("")
                    self._unclaimed_mode_updates[session_id] = staged
                self._apply_mode_update_to_neg_state(staged, update)
                self._unclaimed_mode_updates.move_to_end(session_id)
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
                if self._sync_tracked_auto_marker(scope_key):
                    await self.save()
            elif kind == "config_option_update" and isinstance(update.get("configOptions"), list):
                _replay_opts, upd_chans = self._apply_full_config_options_with_freshness(
                    scope_key, update["configOptions"]
                )
                self._bump_scope_channel_rev(scope_key, upd_chans, wire_seq=self._active_wire_update_seq())
                if self._sync_tracked_auto_marker(scope_key):
                    await self.save()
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
            prev_meta = self._session_mode_snapshot(scope_key)
            prev_modes = prev_meta.get("modes")
            prev_mode = str(prev_modes.get("currentModeId") or "").strip() if isinstance(prev_modes, dict) else ""
            new_mode = update["currentModeId"]
            self.tracker.update_current_mode(scope_key, new_mode)
            self._record_raw_mode_state(scope_key, current_mode_id=new_mode)
            self._bump_scope_channel_rev(scope_key, [("mode", "")], wire_seq=self._active_wire_update_seq())
            if self._sync_tracked_auto_marker(
                scope_key,
                prev_hint_kind="mode",
                prev_hint_id="",
                prev_hint_val=prev_mode,
            ):
                await self.save()
        elif kind == "config_option_update" and isinstance(update.get("configOptions"), list):
            prev_meta = self._session_mode_snapshot(scope_key)
            _live_opts, live_cfg_chans = self._apply_full_config_options_with_freshness(
                scope_key, update["configOptions"]
            )
            self._bump_scope_channel_rev(scope_key, live_cfg_chans, wire_seq=self._active_wire_update_seq())
            perm_list = describe_all_permissive_channels({"configOptions": update["configOptions"]})
            hint_id = str(perm_list[0].get("id") or "") if perm_list else ""
            hint_val = ""
            prev_opts = prev_meta.get("configOptions")
            if hint_id and isinstance(prev_opts, list):
                for opt in prev_opts:
                    if isinstance(opt, dict) and str(opt.get("id") or "").strip() == hint_id:
                        hint_val = str(opt.get("currentValue") or "").strip()
                        break
            if self._sync_tracked_auto_marker(
                scope_key,
                prev_hint_kind="config",
                prev_hint_id=hint_id,
                prev_hint_val=hint_val,
            ):
                await self.save()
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
    ) -> Tuple[Any, Optional[str]]:
        """等待单轮 session/prompt 完成，同时监测总超时与基于真实进展的静音看门狗。"""
        if turn_timeout <= 0 and idle_timeout <= 0:
            return await asyncio.shield(task), None
        loop = asyncio.get_running_loop()
        turn_deadline = loop.time() + turn_timeout if turn_timeout > 0 else None
        idle_deadline = loop.time() + idle_timeout if idle_timeout > 0 else None
        while not task.done():
            now = loop.time()
            if turn_deadline is not None and now >= turn_deadline:
                return None, "turn"
            if idle_deadline is not None and now >= idle_deadline:
                if idle_paused is not None and idle_paused():
                    idle_deadline = now + idle_timeout
                else:
                    return None, "idle"
            waits: List[float] = []
            if turn_deadline is not None:
                waits.append(max(0.0, turn_deadline - now))
            if idle_deadline is not None:
                waits.append(max(0.0, idle_deadline - now))
            step_timeout = min(waits)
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
            if activity_waiter in done and idle_timeout > 0:
                idle_deadline = loop.time() + idle_timeout
                continue
            now_after = loop.time()
            if turn_deadline is not None and now_after >= turn_deadline:
                return None, "turn"
            if idle_deadline is not None and now_after >= idle_deadline:
                if idle_paused is not None and idle_paused():
                    idle_deadline = now_after + idle_timeout
                    continue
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
        self._persisted_allow_policies.pop(scope_key, None)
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
            )
        effective_busy = set(busy_scopes) | skipped
        seen_scopes: Set[str] = set()
        for rec in self.inbox:
            candidate_scope = self.scope_key_for(str(rec.get("reply_to", "")))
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
        return select_next_runnable_batch(self.inbox, busy_scopes=effective_busy, scope_resolver=self.scope_key_for)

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
            activity_event = asyncio.Event()
            self._scope_activity_events[scope_key] = activity_event
            task = asyncio.create_task(
                connection.request("session/prompt", {"sessionId": session_id, "prompt": prompt}),
                name=f"agent.acp.prompt.{scope_key[:12]}",
            )
            try:
                result, timeout_reason = await self._await_prompt_with_watchdogs(
                    task,
                    activity_event=activity_event,
                    turn_timeout=turn_timeout,
                    idle_timeout=idle_timeout,
                    idle_paused=lambda sk=scope_key: self.tracker.has_pending_permissions(sk),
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
                    timeout_error = (
                        f"外接 Agent 连续无真实进展超过 {idle_timeout:g}s，已发送 session/cancel 中止本轮任务"
                        if timeout_reason == "idle"
                        else f"外接 Agent 单轮执行超过 {turn_timeout:g}s 超时，已发送 session/cancel 中止本轮任务"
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
        if chat_id is not None and origin != chat_id:
            raise PermissionError("普通聊天只能取消当前聊天发起的任务。")
        self.inbox.remove(target_record)
        self.tracker.mark_queued_cancelled(task_id)
        return {
            "cancelled": True,
            "stage": "queued",
            "task_id": task_id,
            "scope_key": self.scope_key_for(origin),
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
                self._replaying_sessions.discard(previous_sid)
                self._abandoned_sessions.add(previous_sid)
                self._clear_session_tool_state(previous_sid)
                if was_open_on_connection and self.connection is not None:
                    # 移出 _open_sessions 的当下即先计入未关闭远端占用，即使 session/close 中途被取消也不丢失容量会计。
                    self._unclosed_remote_sessions.add(previous_sid)
            self._last_scope_turn_tokens.pop(scope_key, None)
            self.pending_turns.pop(scope_key, None)
            self._persisted_allow_policies.pop(scope_key, None)
            self._raw_session_mode_meta.pop(scope_key, None)
            self._scope_channel_revs.pop(scope_key, None)
            self._scope_channel_wire_seqs.pop(scope_key, None)
            self._scope_channel_direct_revs.pop(scope_key, None)
            self._scope_any_mode_rev.pop(scope_key, None)
            self._scope_known_config_meta.pop(scope_key, None)
            if previous_sid is not None:
                self._negotiating_sessions.pop(previous_sid, None)
                self._unclaimed_mode_updates.pop(previous_sid, None)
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
            self._cancelling_turn_tokens.clear()
            self._persisted_allow_policies.clear()
            self._raw_session_mode_meta.clear()
            self._scope_channel_revs.clear()
            self._scope_channel_wire_seqs.clear()
            self._scope_channel_direct_revs.clear()
            self._scope_any_mode_rev.clear()
            self._scope_known_config_meta.clear()
            self._negotiating_sessions.clear()
            self._unclaimed_mode_updates.clear()
            self._unclaimed_sid_overflowed = False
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
