"""独立 ACP Agent 无状态辅助函数、会话状态结构、看门狗、批调度选择与共享异常类型。"""

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import asyncio
import json

from .tracker import resolve_record_scope

if TYPE_CHECKING:
    from .mcp_server import ToolMCPServer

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


@dataclass
class ScopeSession:
    """按 scope_key 聚合的单个 ACP 会话、在途回合与审批运行态。"""

    scope_key: str
    session_id: Optional[str] = None
    mcp_server: Optional["ToolMCPServer"] = None
    active: bool = False
    active_task_ids: Set[str] = field(default_factory=set)
    pending_permission_ids: Set[str] = field(default_factory=set)
    turn_token: Optional[str] = None
    last_turn_token: Optional[str] = None
    turn_seq: int = 0
    prompt_active_token: Optional[str] = None
    cancelling: bool = False
    approval_notified: bool = False
    activity_event: Optional[asyncio.Event] = None
    cancel_task: Optional[asyncio.Task[bool]] = None
    last_cancel_outcome: Optional[Tuple[str, bool, bool]] = None
    tracked_tool_calls: OrderedDict[str, Dict[str, Any]] = field(default_factory=OrderedDict)
    modes_version: int = 0
    config_version: int = 0
    modes_rpc_seq: int = 0
    config_rpc_seq: int = 0
    last_mode_update_wire_seq: int = 0
    last_config_update_wire_seq: int = 0
    replaying_session_id: Optional[str] = None

    def clear_open_binding(self) -> None:
        """清除当前打开的外部会话绑定及对应会话临时缓存（保留回合序号与取消回执）。"""
        self.session_id = None
        self.mcp_server = None
        self.replaying_session_id = None
        self.tracked_tool_calls.clear()
        self.modes_version = 0
        self.config_version = 0
        self.modes_rpc_seq = 0
        self.config_rpc_seq = 0
        self.last_mode_update_wire_seq = 0
        self.last_config_update_wire_seq = 0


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
    head = _truncate_utf8_bytes(serialized, head_budget)
    return head + suffix


def _bound_tool_input(raw_value: Any, *, max_bytes: int = _MAX_PERSISTED_TOOL_OUTPUT_BYTES) -> Any:
    """按 UTF-8 字节预算限制落盘的 tool_call.rawInput；小载荷保持结构化对象，超限转为截断文本。"""
    if raw_value is None:
        return {}
    budget = max(64, max_bytes)
    preview = _preview_large_value(raw_value, char_budget=budget)
    serialized = json.dumps(preview, ensure_ascii=False)
    if len(serialized.encode("utf-8", errors="replace")) <= budget:
        return preview
    return _bound_tool_output(raw_value, max_bytes=budget)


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
        if not raw_input:
            return ""
        preview = _preview_large_value(raw_input, char_budget=500)
        serialized = json.dumps(preview, ensure_ascii=False)
        return serialized[:500] if serialized != "{}" else ""
    if isinstance(raw_input, str) and raw_input.strip():
        return raw_input.strip()[:500]
    cached_detail = tool_call.get("_detail")
    if isinstance(cached_detail, str) and cached_detail.strip():
        return cached_detail.strip()[:500]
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
