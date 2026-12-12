"""独立 ACP Agent 无状态辅助函数、看门狗、批调度选择与共享异常类型。"""

from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

import asyncio
import json

from .tracker import resolve_record_scope

if TYPE_CHECKING:
    from .acp import ACPConnection
    from .config import AgentConfig
    from .history import AgentHistory
    from .mcp_server import ToolMCPServer
    from .policy import PermissionDecision
    from .service import AgentService
    from .tracker import AgentTaskTracker

_MAX_PERSISTED_TOOL_OUTPUT_BYTES = 16384
_resolve_record_scope = resolve_record_scope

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


def extract_block_text(content: Any) -> str:
    """提取 ACP 消息/思考块中的纯文本片段。"""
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


def format_permission_detail(tool_call: Dict[str, Any], params: Dict[str, Any]) -> str:
    """提取权限请求中的命令/路径等摘要描述供 WebUI 审批卡片展示。"""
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


async def await_prompt_with_watchdogs(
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


if TYPE_CHECKING:

    class _AcpAgentTypingBase:
        """供拆分后的 Mixin 共享 AcpAgent 属性与跨 Mixin 方法签名提示。"""

        service: AgentService
        history: AgentHistory
        tracker: AgentTaskTracker
        inbox: List[Dict[str, Any]]
        pending_turns: Dict[str, Dict[str, Any]]
        _lock: asyncio.Lock
        _connect_lock: asyncio.Lock
        backend_state: Dict[str, Any]
        _backends: Dict[str, Any]
        config: AgentConfig
        connection: Optional[ACPConnection]
        mcp: Optional[ToolMCPServer]
        _mount: Optional[Dict[str, Any]]
        _remote_cwd: str
        capabilities: Dict[str, Any]
        _connected_session_id: Optional[str]
        _open_sessions: OrderedDict[str, str]
        _session_to_scope: Dict[str, str]
        _active_scopes: Set[str]
        _replaying_sessions: Dict[str, str]
        _opening_control_updates: Dict[str, Dict[str, Tuple[int, Dict[str, Any]]]]
        _abandoned_sessions: Set[str]
        _unclosed_remote_sessions: Set[str]
        _pending_open_slots: Set[str]
        _pending_open_cleanup_tasks: Set[asyncio.Task[None]]
        _reaping_saved_sids: Dict[str, asyncio.Task[None]]
        _scope_turn_tokens: Dict[str, str]
        _last_scope_turn_tokens: Dict[str, str]
        _scope_turn_seq: Dict[str, int]
        _prompt_active_tokens: Dict[str, str]
        _turn_approval_notified: Set[str]
        _cancelling_turn_tokens: Set[str]
        _turn_cancel_tasks: Dict[str, asyncio.Task[bool]]
        _turn_cancel_results: OrderedDict[str, Tuple[bool, bool]]
        _turn_claimed_task_ids: OrderedDict[str, Set[str]]
        _recycling_task: Optional[asyncio.Task[None]]
        _recycle_pending: bool
        _scope_activity_events: Dict[str, asyncio.Event]
        _tracked_tool_calls: Dict[str, OrderedDict[str, Dict[str, Any]]]
        _session_write_exec_calls: Dict[str, Set[str]]
        _session_exec_calls: Dict[str, Set[str]]
        _session_evicted_path_calls: Dict[str, Set[str]]
        _session_security_evicted: Set[str]
        _raw_session_mode_meta: Dict[str, Dict[str, Any]]
        _mode_rev_counter: int
        _scope_channel_revs: Dict[str, Dict[Tuple[str, str], int]]
        _scope_channel_wire_seqs: Dict[str, Dict[Tuple[str, str], int]]
        _scope_channel_direct_revs: Dict[str, Dict[Tuple[str, str], int]]
        _save_write_seq: int
        _permission_waiters: Dict[str, Tuple[str, asyncio.Future[Tuple[PermissionDecision, str]], List[Dict[str, Any]]]]

        @property
        def uses_per_chat_sessions(self) -> bool: ...

        def _acp_connection_cls(self) -> Any: ...

        def _mcp_server_cls(self) -> Any: ...

        def _evaluate_permission_policy_fn(self) -> Callable[..., Tuple[Any, Optional[bool]]]: ...

        def mark_scope_cancelling(self, scope_key: str) -> None: ...

        def _clear_session_tool_state(self, session_id: Optional[str] = None) -> None: ...

        def scope_key_for(self, reply_to: str) -> str: ...

        def chat_id_for_scope(self, scope_key: str) -> str: ...

        async def save(self) -> None: ...

        async def _save_rollback_best_effort(self, *, retries: int = 1) -> bool: ...

        def _session_record(self, scope_key: str) -> Dict[str, Any]: ...

        def _pulse_prompt_activity(self, scope_key: str) -> None: ...

        async def _update(self, params: Dict[str, Any]) -> None: ...

        def _detach_abandoned_session(self, scope_key: str, session_id: str) -> None: ...

        def _clear_scope_mode_state(self, scope_key: str) -> None: ...

        def _record_raw_mode_state(
            self,
            scope_key: str,
            *,
            modes: Optional[Dict[str, Any]] = None,
            current_mode_id: Optional[str] = None,
            top_current_mode_id: Optional[str] = None,
            config_options: Optional[List[Dict[str, Any]]] = None,
        ) -> None: ...

        def _record_and_sync_modes(
            self,
            scope_key: str,
            modes: Dict[str, Any],
            *,
            top_current_mode_id: Optional[str] = None,
        ) -> None: ...

        def _record_and_sync_config_options(
            self,
            scope_key: str,
            raw_options: Sequence[Any],
        ) -> List[Dict[str, Any]]: ...

        def _bump_scope_channel_rev(
            self,
            scope_key: str,
            channels: Sequence[Tuple[str, str]],
            *,
            wire_seq: int = 0,
        ) -> int: ...

        def _apply_full_config_options_with_freshness(
            self,
            scope_key: str,
            raw_options: Sequence[Any],
            channel_fresh: Optional[Callable[[Tuple[str, str]], bool]] = None,
        ) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]: ...

        async def _handle_permission_request(self, params: Dict[str, Any]) -> Dict[str, Any]: ...

        def _make_permission_write_guard(self, params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]: ...

        def _can_send_permission_outcome(
            self,
            params: Dict[str, Any],
            result: Dict[str, Any],
            *,
            expected_scope: Optional[str] = None,
            expected_turn_token: Optional[str] = None,
        ) -> bool: ...

        def _make_permission_delivery_failure_handler(
            self,
            connection: Any,
            params: Dict[str, Any],
        ) -> Callable[[str], Awaitable[None]]: ...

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
        ) -> None: ...

        def _cancel_scope_permissions(self, scope_key: str) -> None: ...

        def _cancel_all_permissions(self) -> None: ...

        async def _recycle_transport_locked(self) -> None: ...

        async def _ensure_transport_locked(self) -> None: ...

        def _unbind_idle_open_sessions_for_recycle(self, *, resumable: bool) -> None: ...
