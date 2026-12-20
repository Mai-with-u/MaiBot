"""外接 ACP Agent 的任务台账、按会话运行状态与原生 Plan 进度追踪。"""

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, Sequence, Set, Union

import re
import time

TaskStatus = Literal["queued", "running", "completed", "failed", "cancelled", "timed_out"]
ScopeActivityState = Literal["idle", "thinking", "tool"]

SHARED_SCOPE_KEY = "__shared__"
DIRECT_SCOPE_KEY = "__direct__"
MAX_RECENT_TASKS = 100
_RELAY_HEADER_RE = re.compile(r"^\[传话 [^\n\]]+\]\s*\n?")
_SUMMARY_MAX_CHARS = 120


def resolve_record_scope(
    record: Dict[str, Any],
    scope_resolver: Callable[[str], str],
    *,
    uses_per_chat: Optional[bool] = None,
) -> str:
    """按当前会话隔离模式解析队列记录归属的 scope_key，避免切回 shared 后仍挂在旧聊天 Tab 下。"""
    origin = str(record.get("reply_to", ""))
    explicit = str(record.get("scope_key") or "").strip()
    if explicit:
        if uses_per_chat is False:
            return SHARED_SCOPE_KEY
        if uses_per_chat is True or (
            explicit not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY} and scope_resolver(explicit) == explicit
        ):
            return explicit
    return scope_resolver(origin)


def summarize_request_text(text: str) -> str:
    """提取任务请求的简洁单行摘要，剥离传话固定头。"""
    cleaned = _RELAY_HEADER_RE.sub("", text.strip())
    single_line = " ".join(cleaned.split())
    if len(single_line) <= _SUMMARY_MAX_CHARS:
        return single_line
    return single_line[: _SUMMARY_MAX_CHARS - 1].rstrip() + "…"


def extract_record_summary(record: Dict[str, Any]) -> str:
    """从队列记录提取摘要文本，用于重启恢复任务台账。"""
    parts: List[str] = []
    for item in record.get("items", []):
        if not isinstance(item, dict):
            continue
        for part in item.get("parts", []):
            if isinstance(part, dict) and part.get("type") == "text":
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text)
    return summarize_request_text("\n".join(parts))


def normalize_plan_entries(raw_entries: Sequence[Any]) -> List[Dict[str, Any]]:
    """规范化 ACP v1 sessionUpdate='plan' 的条目列表。"""
    normalized: List[Dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        content = entry.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        raw_status = entry.get("status")
        status = (
            raw_status
            if isinstance(raw_status, str) and raw_status in {"pending", "in_progress", "completed"}
            else "pending"
        )
        item: Dict[str, Any] = {"content": content.strip(), "status": status}
        priority = entry.get("priority")
        if isinstance(priority, str) and priority.strip():
            item["priority"] = priority.strip()
        normalized.append(item)
    return normalized


_PLAN_CHECKBOX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s*\[([ xX~/-])\]\s*(.+?)\s*$")
_PLAN_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")


def parse_plan_markdown(markdown: str) -> List[Dict[str, Any]]:
    """将 ACP v1 plan_update(type='markdown') 文本解析为标准化计划条目。"""
    entries: List[Dict[str, Any]] = []
    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        checkbox = _PLAN_CHECKBOX_RE.match(raw_line)
        if checkbox:
            mark, content = checkbox.group(1).lower(), checkbox.group(2).strip()
            status = "completed" if mark == "x" else ("in_progress" if mark in {"-", "~", "/"} else "pending")
            if content:
                entries.append({"content": content, "status": status, "priority": "medium"})
            continue
        bullet = _PLAN_BULLET_RE.match(raw_line)
        if bullet:
            content = bullet.group(1).strip()
            if content:
                entries.append({"content": content, "status": "pending", "priority": "medium"})
    if not entries and markdown.strip():
        first_line = next((ln.strip() for ln in markdown.splitlines() if ln.strip()), "")
        if first_line:
            entries.append({"content": first_line[:240], "status": "in_progress", "priority": "medium"})
    return entries


def normalize_usage_payload(raw_usage: Any) -> Optional[Dict[str, int]]:
    """归一化 ACP usage_update 载荷（兼容累计 token 统计与 ACP v1 上下文窗口 used/size 字段）。"""
    if not isinstance(raw_usage, dict):
        return None
    nested = raw_usage.get("usage")
    source: Dict[str, Any] = nested if isinstance(nested, dict) else raw_usage
    mapping = {
        "total_tokens": ("totalTokens", "total_tokens"),
        "input_tokens": ("inputTokens", "input_tokens"),
        "output_tokens": ("outputTokens", "output_tokens"),
        "cached_read_tokens": ("cachedReadTokens", "cached_read_tokens"),
        "thought_tokens": ("thoughtTokens", "thought_tokens"),
        "context_used": ("used", "contextUsed", "context_used"),
        "context_size": ("size", "contextSize", "context_size"),
    }
    out: Dict[str, int] = {}
    for target_key, candidates in mapping.items():
        for container in (source, raw_usage):
            if not isinstance(container, dict):
                continue
            matched = False
            for cand in candidates:
                val = container.get(cand)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    out[target_key] = val
                    matched = True
                    break
            if matched:
                break
    if "total_tokens" not in out and ("input_tokens" in out or "output_tokens" in out):
        out["total_tokens"] = out.get("input_tokens", 0) + out.get("output_tokens", 0)
    return out or None


_MAX_CONFIG_OPTIONS = 16
_MAX_OPTION_CHOICES = 64
_MAX_OPTION_TEXT_LEN = 256
_MAX_OPTION_DESC_LEN = 1024


def _bounded_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def normalize_session_modes(raw_modes: Any) -> Optional[Dict[str, Any]]:
    """归一化 ACP 会话模式状态（modes: currentModeId / availableModes）。"""
    if not isinstance(raw_modes, dict):
        return None
    raw_list = raw_modes.get("availableModes")
    if not isinstance(raw_list, list):
        return None
    seen: Set[str] = set()
    available: List[Dict[str, str]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        mode_id = _bounded_text(entry.get("id"), _MAX_OPTION_TEXT_LEN)
        if not mode_id or mode_id in seen:
            continue
        seen.add(mode_id)
        item: Dict[str, str] = {
            "id": mode_id,
            "name": _bounded_text(entry.get("name"), _MAX_OPTION_TEXT_LEN) or mode_id,
        }
        desc = _bounded_text(entry.get("description"), _MAX_OPTION_DESC_LEN)
        if desc:
            item["description"] = desc
        available.append(item)
        if len(available) >= _MAX_OPTION_CHOICES:
            break
    if not available:
        return None
    current_mode_id = _bounded_text(raw_modes.get("currentModeId"), _MAX_OPTION_TEXT_LEN)
    if current_mode_id not in seen:
        current_mode_id = available[0]["id"]
    return {
        "current_mode_id": current_mode_id,
        "available_modes": available,
    }


def _flatten_select_choices(raw_options: Any) -> List[Dict[str, str]]:
    if not isinstance(raw_options, list):
        return []
    flattened: List[Dict[str, Any]] = []
    for candidate in raw_options:
        if not isinstance(candidate, dict):
            continue
        nested = candidate.get("options")
        if isinstance(nested, list):
            for child in nested:
                if isinstance(child, dict):
                    flattened.append(child)
        else:
            flattened.append(candidate)
    seen: Set[str] = set()
    choices: List[Dict[str, str]] = []
    for entry in flattened:
        raw_val = entry.get("value")
        if not isinstance(raw_val, str):
            continue
        val = raw_val.strip()[:_MAX_OPTION_TEXT_LEN]
        if val in seen:
            continue
        seen.add(val)
        item: Dict[str, str] = {
            "value": val,
            "name": _bounded_text(entry.get("name"), _MAX_OPTION_TEXT_LEN) or val,
        }
        desc = _bounded_text(entry.get("description"), _MAX_OPTION_DESC_LEN)
        if desc:
            item["description"] = desc
        choices.append(item)
        if len(choices) >= _MAX_OPTION_CHOICES:
            break
    return choices


def normalize_config_options(raw_options: Any) -> List[Dict[str, Any]]:
    """归一化 ACP configOptions（支持分组 select 与 boolean 类型）。"""
    if not isinstance(raw_options, list):
        return []
    seen: Set[str] = set()
    normalized: List[Dict[str, Any]] = []
    for option in raw_options:
        if not isinstance(option, dict):
            continue
        opt_id = _bounded_text(option.get("id"), _MAX_OPTION_TEXT_LEN)
        if not opt_id or opt_id in seen:
            continue
        opt_type = option.get("type")
        category = _bounded_text(option.get("category"), 64)
        base: Dict[str, Any] = {
            "id": opt_id,
            "name": _bounded_text(option.get("name"), _MAX_OPTION_TEXT_LEN) or opt_id,
        }
        desc = _bounded_text(option.get("description"), _MAX_OPTION_DESC_LEN)
        if desc:
            base["description"] = desc
        if category:
            base["category"] = category

        if opt_type == "boolean":
            seen.add(opt_id)
            normalized.append(
                {
                    **base,
                    "type": "boolean",
                    "current_value": bool(option.get("currentValue", False)),
                }
            )
        else:
            choices = _flatten_select_choices(option.get("options"))
            if not choices:
                continue
            seen.add(opt_id)
            raw_cur = option.get("currentValue")
            current_value = raw_cur.strip()[:_MAX_OPTION_TEXT_LEN] if isinstance(raw_cur, str) else ""
            if current_value not in {choice["value"] for choice in choices}:
                current_value = choices[0]["value"]
            normalized.append(
                {
                    **base,
                    "type": "select",
                    "current_value": current_value,
                    "options": choices,
                }
            )
        if len(normalized) >= _MAX_CONFIG_OPTIONS:
            break
    return normalized


def deduplicate_modes_with_config_options(
    modes: Optional[Dict[str, Any]],
    config_options: Sequence[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """当 configOptions 已提供 mode 分类或与 modes 选项完全重合时，去重抑制独立模式选择器。"""
    if modes is None:
        return None
    available = modes.get("available_modes")
    if not isinstance(available, list) or len(available) <= 1:
        return None
    mode_ids = {str(item.get("id", "")) for item in available if isinstance(item, dict) and item.get("id")}
    for option in config_options:
        if option.get("type") != "select":
            continue
        opt_choices = option.get("options")
        if not isinstance(opt_choices, list):
            continue
        choice_ids = {
            item["value"] for item in opt_choices if isinstance(item, dict) and isinstance(item.get("value"), str)
        }
        if not choice_ids:
            continue
        if choice_ids == mode_ids or (option.get("category") == "mode" and mode_ids.issubset(choice_ids)):
            return None
    return {
        "current_mode_id": modes["current_mode_id"],
        "available_modes": [dict(item) for item in available],
    }


@dataclass
class PendingPermissionRecord:
    request_id: str
    scope_key: str
    chat_id: str
    session_id: str
    tool_call_id: str
    tool_kind: str
    title: str
    detail: str = ""
    changed_paths: List[str] = field(default_factory=list)
    paths_unknown: bool = False
    within_workspace: Optional[bool] = None
    options: List[Dict[str, str]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def to_dict(
        self,
        *,
        chat_name_resolver: Callable[[str], str],
        now: float,
        redact_shared_session: bool = False,
    ) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "scope_key": self.scope_key,
            "chat_id": self.chat_id,
            "chat_name": chat_name_resolver(
                self.chat_id
                if self.chat_id
                else (self.scope_key if self.scope_key not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY} else "")
            )
            if (self.chat_id or self.scope_key not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY})
            else "",
            "session_id": "" if (redact_shared_session and self.scope_key == SHARED_SCOPE_KEY) else self.session_id,
            "tool_call_id": self.tool_call_id,
            "tool_kind": self.tool_kind,
            "title": self.title,
            "detail": self.detail,
            "changed_paths": list(self.changed_paths),
            "paths_unknown": self.paths_unknown,
            "within_workspace": self.within_workspace,
            "options": [dict(item) for item in self.options],
            "created_at": self.created_at,
            "waiting_sec": round(max(0.0, now - self.created_at), 1),
        }


@dataclass
class AgentTaskRecord:
    task_id: str
    scope_key: str
    chat_id: str
    summary: str
    status: TaskStatus = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    external_session_id: Optional[str] = None
    active_tool: Optional[str] = None
    last_tool: Optional[str] = None
    tool_calls_count: int = 0
    seen_tool_call_ids: Set[str] = field(default_factory=set)
    error: str = ""

    def to_dict(
        self,
        *,
        chat_name_resolver: Callable[[str], str],
        now: float,
        queue_position: Optional[int] = None,
        redact_shared_session: bool = False,
    ) -> Dict[str, Any]:
        elapsed_sec: Optional[float] = None
        if self.started_at is not None:
            end_ts = self.finished_at if self.finished_at is not None else now
            elapsed_sec = round(max(0.0, end_ts - self.started_at), 1)
        external_sid = (
            None if (redact_shared_session and self.scope_key == SHARED_SCOPE_KEY) else self.external_session_id
        )
        payload: Dict[str, Any] = {
            "task_id": self.task_id,
            "scope_key": self.scope_key,
            "chat_id": self.chat_id,
            "chat_name": chat_name_resolver(
                self.chat_id
                if self.chat_id
                else (self.scope_key if self.scope_key not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY} else "")
            )
            if (self.chat_id or self.scope_key not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY})
            else "",
            "summary": self.summary,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_sec": elapsed_sec,
            "external_session_id": external_sid,
            "active_tool": self.active_tool,
            "last_tool": self.last_tool,
            "tool_calls_count": self.tool_calls_count,
            "error": self.error,
        }
        if queue_position is not None:
            payload["queue_position"] = queue_position
        return payload


@dataclass
class ScopeRuntimeState:
    scope_key: str
    chat_id: str = ""
    external_session_id: Optional[str] = None
    state: ScopeActivityState = "idle"
    active_task_ids: List[str] = field(default_factory=list)
    started_at: Optional[float] = None
    last_activity_at: float = field(default_factory=time.time)
    active_tool: Optional[str] = None
    active_tools: Dict[str, str] = field(default_factory=dict)
    last_tool: Optional[str] = None
    plan: List[Dict[str, Any]] = field(default_factory=list)
    plans_by_id: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    last_thought: str = ""
    thought_tail: str = ""
    usage: Optional[Dict[str, int]] = None
    modes: Optional[Dict[str, Any]] = None
    config_options: List[Dict[str, Any]] = field(default_factory=list)
    stop_reason: Optional[str] = None
    last_error: str = ""

    def to_dict(
        self,
        *,
        chat_name_resolver: Callable[[str], str],
        now: float,
        queued_count: int,
    ) -> Dict[str, Any]:
        elapsed_sec: Optional[float] = None
        if self.started_at is not None and self.state != "idle":
            elapsed_sec = round(max(0.0, now - self.started_at), 1)
        return {
            "scope_key": self.scope_key,
            "chat_id": self.chat_id,
            "chat_name": chat_name_resolver(self.chat_id) if self.chat_id else "",
            "external_session_id": self.external_session_id,
            "state": self.state,
            "active_task_ids": list(self.active_task_ids),
            "queued_count": queued_count,
            "started_at": self.started_at,
            "elapsed_sec": elapsed_sec,
            "last_activity_at": self.last_activity_at,
            "active_tool": self.active_tool,
            "last_tool": self.last_tool,
            "plan": [dict(entry) for entry in self.plan],
            "last_thought": self.last_thought,
            "usage": dict(self.usage) if self.usage is not None else None,
            "modes": deduplicate_modes_with_config_options(self.modes, self.config_options),
            "config_options": [dict(item) for item in self.config_options],
            "stop_reason": self.stop_reason,
            "last_error": self.last_error,
        }


class AgentTaskTracker:
    """集中维护按聊天流隔离的 ACP 任务状态、工具活动与原生 Plan 进度。"""

    def __init__(self, max_recent: int = MAX_RECENT_TASKS) -> None:
        self._max_recent = max_recent
        self._tasks: Dict[str, AgentTaskRecord] = {}
        self._recent_ids: Deque[str] = deque()
        self._scopes: Dict[str, ScopeRuntimeState] = {}
        self._pending_permissions: Dict[str, PendingPermissionRecord] = {}

    def _ensure_scope(self, scope_key: str, chat_id: str = "") -> ScopeRuntimeState:
        scope = self._scopes.get(scope_key)
        if scope is None:
            resolved_chat = chat_id or ("" if scope_key in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY} else scope_key)
            scope = ScopeRuntimeState(scope_key=scope_key, chat_id=resolved_chat)
            self._scopes[scope_key] = scope
        elif chat_id and not scope.chat_id:
            scope.chat_id = chat_id
        return scope

    def register_queued(self, task_id: str, scope_key: str, chat_id: str, text: str) -> AgentTaskRecord:
        record = AgentTaskRecord(
            task_id=task_id,
            scope_key=scope_key,
            chat_id=chat_id,
            summary=summarize_request_text(text),
            status="queued",
        )
        self._tasks[task_id] = record
        self._ensure_scope(scope_key, chat_id)
        return record

    def restore_state(
        self,
        inbox: Sequence[Dict[str, Any]],
        backend_state: Dict[str, Any],
        scope_resolver: Callable[[str], str],
        *,
        uses_per_chat: Optional[bool] = None,
    ) -> None:
        """从持久化的 state.json 恢复已知会话与排队任务摘要。"""
        sessions = backend_state.get("sessions")
        if uses_per_chat is False:
            if isinstance(backend_state.get("session_id"), str) and backend_state["session_id"]:
                scope = self._ensure_scope(SHARED_SCOPE_KEY)
                scope.external_session_id = backend_state["session_id"]
        elif isinstance(sessions, dict):
            for scope_key, entry in sessions.items():
                if not isinstance(scope_key, str) or not isinstance(entry, dict):
                    continue
                scope = self._ensure_scope(scope_key)
                sid = entry.get("session_id")
                if isinstance(sid, str) and sid:
                    scope.external_session_id = sid
                updated_at = entry.get("updated_at")
                if isinstance(updated_at, (int, float)):
                    scope.last_activity_at = float(updated_at)
        elif isinstance(backend_state.get("session_id"), str) and backend_state["session_id"]:
            scope = self._ensure_scope(SHARED_SCOPE_KEY)
            scope.external_session_id = backend_state["session_id"]

        for record in inbox:
            task_id = record.get("id")
            if not isinstance(task_id, str) or not task_id or task_id in self._tasks:
                continue
            chat_id = str(record.get("reply_to", ""))
            scope_key = resolve_record_scope(record, scope_resolver, uses_per_chat=uses_per_chat)
            self._tasks[task_id] = AgentTaskRecord(
                task_id=task_id,
                scope_key=scope_key,
                chat_id=chat_id,
                summary=extract_record_summary(record),
                status="queued",
            )
            self._ensure_scope(scope_key, chat_id)

    def bound_session_id(self, scope_key: str) -> Optional[str]:
        scope = self._scopes.get(scope_key)
        return scope.external_session_id if scope is not None else None

    def bind_session(self, scope_key: str, external_session_id: Optional[str], chat_id: str = "") -> None:
        scope = self._ensure_scope(scope_key, chat_id)
        scope.external_session_id = external_session_id
        scope.last_activity_at = time.time()

    def mark_running(
        self,
        scope_key: str,
        chat_id: str,
        task_ids: Sequence[str],
        external_session_id: Optional[str],
    ) -> None:
        now = time.time()
        scope = self._ensure_scope(scope_key, chat_id)
        scope.external_session_id = external_session_id
        scope.state = "thinking"
        scope.active_task_ids = list(task_ids)
        scope.started_at = now
        scope.last_activity_at = now
        scope.active_tool = None
        scope.active_tools.clear()
        scope.last_error = ""
        scope.last_thought = ""
        scope.thought_tail = ""
        scope.usage = None
        scope.plan = []
        scope.plans_by_id = {}
        for task_id in task_ids:
            record = self._tasks.get(task_id)
            if record is None:
                record = AgentTaskRecord(task_id=task_id, scope_key=scope_key, chat_id=chat_id, summary="")
                self._tasks[task_id] = record
            record.scope_key = scope_key
            if chat_id and not record.chat_id:
                record.chat_id = chat_id
            record.status = "running"
            record.started_at = now
            record.external_session_id = external_session_id
            record.active_tool = None
            record.error = ""

    def note_activity(self, scope_key: str) -> None:
        scope = self._scopes.get(scope_key)
        if scope is not None:
            scope.last_activity_at = time.time()

    def note_thought(self, scope_key: str, text: str) -> None:
        """记录外接 Agent 实时思考摘要预览（仅保留最新一行，上限 240 字符，跨分片保留换行边界）。"""
        if not text:
            return
        scope = self._ensure_scope(scope_key)
        scope.last_activity_at = time.time()
        raw = scope.thought_tail + text
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if lines:
            latest = lines[-1]
            if len(latest) > 240:
                latest = "…" + latest[-239:]
            scope.last_thought = latest
        if raw.endswith(("\n", "\r")):
            scope.thought_tail = "\n"
        else:
            last_sep = max(raw.rfind("\n"), raw.rfind("\r"))
            tail_line = raw[last_sep + 1 :] if last_sep >= 0 else raw
            stripped_tail = tail_line.rstrip(" \t")
            if stripped_tail:
                if len(tail_line) <= 512:
                    scope.thought_tail = tail_line
                else:
                    trailing_ws = tail_line[len(stripped_tail) :]
                    ws_keep = min(len(trailing_ws), 256)
                    prefix_keep = 512 - ws_keep
                    ws_tail = trailing_ws[-ws_keep:] if ws_keep > 0 else ""
                    scope.thought_tail = stripped_tail[-prefix_keep:] + ws_tail
            else:
                scope.thought_tail = "\n" if last_sep >= 0 else ""

    def note_usage(self, scope_key: str, raw_usage: Any) -> Optional[Dict[str, int]]:
        """记录外接 Agent 上报的 token 用量统计。"""
        normalized = normalize_usage_payload(raw_usage)
        if normalized is None:
            return None
        scope = self._ensure_scope(scope_key)
        scope.usage = normalized
        return dict(normalized)

    def note_tool_update(
        self,
        scope_key: str,
        *,
        title: str,
        status: str,
        call_id: str = "",
    ) -> None:
        now = time.time()
        scope = self._ensure_scope(scope_key)
        scope.last_activity_at = now
        is_active = isinstance(status, str) and status in {"pending", "in_progress"}
        if call_id:
            if is_active:
                scope.active_tools.pop(call_id, None)
                scope.active_tools[call_id] = title
            else:
                scope.active_tools.pop(call_id, None)
            effective_active_tool = next(reversed(scope.active_tools.values()), None)
        else:
            effective_active_tool = title if is_active else next(reversed(scope.active_tools.values()), None)
        scope.state = "tool" if effective_active_tool is not None else ("thinking" if scope.active_task_ids else "idle")
        scope.active_tool = effective_active_tool
        scope.last_tool = title
        for task_id in scope.active_task_ids:
            record = self._tasks.get(task_id)
            if record is None:
                continue
            record.active_tool = effective_active_tool
            record.last_tool = title
            if call_id:
                if call_id not in record.seen_tool_call_ids:
                    record.seen_tool_call_ids.add(call_id)
                    record.tool_calls_count += 1
            elif status == "pending":
                record.tool_calls_count += 1

    @staticmethod
    def _rebuild_scope_plan(scope: ScopeRuntimeState) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        for entries in scope.plans_by_id.values():
            merged.extend(dict(entry) for entry in entries)
        return merged

    def update_plan(
        self,
        scope_key: str,
        raw_entries: Sequence[Any],
        *,
        plan_id: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """更新指定会话的 ACP 原生计划步骤（按 planId 隔离）；内容未变化时返回 None 以避免刷屏或误续看门狗。"""
        normalized = normalize_plan_entries(raw_entries)
        scope = self._ensure_scope(scope_key)
        effective_id = plan_id.strip() if isinstance(plan_id, str) and plan_id.strip() else "default"
        if scope.plans_by_id.get(effective_id) == normalized:
            return None
        if normalized:
            scope.plans_by_id[effective_id] = normalized
        else:
            scope.plans_by_id.pop(effective_id, None)
        merged = self._rebuild_scope_plan(scope)
        if scope.plan == merged:
            return None
        scope.plan = merged
        scope.last_activity_at = time.time()
        return [dict(entry) for entry in merged]

    def update_plan_markdown(
        self,
        scope_key: str,
        markdown: str,
        *,
        plan_id: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        return self.update_plan(scope_key, parse_plan_markdown(markdown), plan_id=plan_id)

    def clear_plan(self, scope_key: str, *, plan_id: Optional[str] = None) -> bool:
        scope = self._scopes.get(scope_key)
        if scope is None or (not scope.plan and not scope.plans_by_id):
            return False
        if isinstance(plan_id, str) and plan_id.strip():
            cleaned = plan_id.strip()
            if cleaned not in scope.plans_by_id:
                return False
            scope.plans_by_id.pop(cleaned, None)
            scope.plan = self._rebuild_scope_plan(scope)
        else:
            scope.plans_by_id.clear()
            scope.plan = []
        scope.last_activity_at = time.time()
        return True

    def mark_finished(
        self,
        scope_key: str,
        task_ids: Sequence[str],
        *,
        status: TaskStatus,
        stop_reason: Optional[str] = None,
        error: str = "",
    ) -> None:
        now = time.time()
        scope = self._ensure_scope(scope_key)
        scope.state = "idle"
        scope.active_task_ids = []
        scope.started_at = None
        scope.last_activity_at = now
        scope.active_tool = None
        scope.active_tools.clear()
        scope.last_thought = ""
        scope.thought_tail = ""
        if stop_reason is not None:
            scope.stop_reason = stop_reason
        scope.last_error = error
        for task_id in task_ids:
            record = self._tasks.get(task_id)
            if record is None:
                continue
            record.status = status
            record.finished_at = now
            record.active_tool = None
            record.error = error
            self._record_recent(task_id)

    def mark_queued_cancelled(self, task_id: str) -> bool:
        record = self._tasks.get(task_id)
        if record is None or record.status != "queued":
            return False
        record.status = "cancelled"
        record.finished_at = time.time()
        record.error = "已取消排队任务"
        self._record_recent(task_id)
        return True

    def set_session_modes(self, scope_key: str, raw_modes: Any) -> Optional[Dict[str, Any]]:
        normalized = normalize_session_modes(raw_modes)
        scope = self._ensure_scope(scope_key)
        scope.modes = normalized
        return normalized

    def update_current_mode(self, scope_key: str, mode_id: str) -> bool:
        cleaned = mode_id.strip()
        if not cleaned:
            return False
        scope = self._ensure_scope(scope_key)
        if scope.modes is None:
            scope.modes = {
                "current_mode_id": cleaned,
                "available_modes": [{"id": cleaned, "name": cleaned}],
            }
            return True
        scope.modes["current_mode_id"] = cleaned
        return True

    def set_session_config_options(self, scope_key: str, raw_options: Any) -> List[Dict[str, Any]]:
        normalized = normalize_config_options(raw_options)
        scope = self._ensure_scope(scope_key)
        scope.config_options = normalized
        return [dict(item) for item in normalized]

    def get_session_modes(self, scope_key: str) -> Optional[Dict[str, Any]]:
        """返回指定作用域当前已记录的会话模式状态副本（含 current_mode_id 与 available_modes）。"""
        scope = self._scopes.get(scope_key)
        if scope is None or scope.modes is None:
            return None
        return {
            "current_mode_id": scope.modes["current_mode_id"],
            "available_modes": [dict(item) for item in scope.modes["available_modes"]],
        }

    def get_session_config_options(self, scope_key: str) -> List[Dict[str, Any]]:
        """返回指定作用域当前已记录的会话配置选项列表副本。"""
        scope = self._scopes.get(scope_key)
        if scope is None:
            return []
        return [dict(item) for item in scope.config_options]

    def apply_scalar_config_option(self, scope_key: str, config_id: str, value: Union[str, bool]) -> bool:
        """当 session/set_config_option 仅返回标量值时，仅在选项仍存在时更新，不复活已移除项。"""
        cleaned_id = config_id.strip()
        scope = self._scopes.get(scope_key)
        if not cleaned_id or scope is None:
            return False
        for item in scope.config_options:
            if item.get("id") != cleaned_id:
                continue
            if item.get("type") == "boolean":
                item["current_value"] = bool(value)
                return True
            if isinstance(value, str):
                item["current_value"] = value.strip()[:_MAX_OPTION_TEXT_LEN]
                return True
            return False
        return False

    def restore_session_controls(
        self,
        scope_key: str,
        modes: Optional[Dict[str, Any]],
        config_options: List[Dict[str, Any]],
    ) -> None:
        """回滚会话控件状态（供 connect 落盘失败回滚使用）。"""
        scope = self._scopes.get(scope_key)
        if scope is None:
            if modes is None and not config_options:
                return
            scope = self._ensure_scope(scope_key)
        scope.modes = (
            {
                "current_mode_id": modes["current_mode_id"],
                "available_modes": [dict(item) for item in modes["available_modes"]],
            }
            if modes is not None
            else None
        )
        scope.config_options = [dict(item) for item in config_options]

    def clear_session_controls(self, scope_key: str) -> None:
        scope = self._scopes.get(scope_key)
        if scope is not None:
            scope.modes = None
            scope.config_options = []

    def add_pending_permission(
        self,
        *,
        request_id: str,
        scope_key: str,
        chat_id: str,
        session_id: str,
        tool_call_id: str,
        tool_kind: str,
        title: str,
        detail: str = "",
        changed_paths: Sequence[str] = (),
        paths_unknown: bool = False,
        within_workspace: Optional[bool] = None,
        options: Sequence[Dict[str, Any]] = (),
    ) -> PendingPermissionRecord:
        self._ensure_scope(scope_key, chat_id)
        normalized_options: List[Dict[str, str]] = []
        for opt in options:
            if not isinstance(opt, dict):
                continue
            raw_opt_id = opt.get("optionId")
            opt_id = raw_opt_id if isinstance(raw_opt_id, str) else ""
            kind = str(opt.get("kind") or "").strip()
            name = str(opt.get("name") or kind or opt_id).strip()
            if opt_id and kind:
                normalized_options.append({"option_id": opt_id, "kind": kind, "name": name})
        record = PendingPermissionRecord(
            request_id=request_id,
            scope_key=scope_key,
            chat_id=chat_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            tool_kind=tool_kind,
            title=title,
            detail=detail,
            changed_paths=list(changed_paths)[:32],
            paths_unknown=paths_unknown,
            within_workspace=within_workspace,
            options=normalized_options,
        )
        self._pending_permissions[request_id] = record
        return record

    def remove_pending_permission(self, request_id: str) -> Optional[PendingPermissionRecord]:
        return self._pending_permissions.pop(request_id, None)

    def pending_permission_title(self, request_id: str) -> str:
        record = self._pending_permissions.get(request_id)
        return record.title if record is not None else ""

    def clear_scope_permissions(self, scope_key: str) -> List[str]:
        removed = [req_id for req_id, rec in self._pending_permissions.items() if rec.scope_key == scope_key]
        for req_id in removed:
            self._pending_permissions.pop(req_id, None)
        return removed

    def has_pending_permissions(self, scope_key: str) -> bool:
        return any(rec.scope_key == scope_key for rec in self._pending_permissions.values())

    def clear_scope(self, scope_key: str) -> None:
        """重置单个聊天流会话时清空外部会话绑定、待审批权限与计划状态。"""
        self._scopes.pop(scope_key, None)
        self.clear_scope_permissions(scope_key)

    def find_task(self, task_id: str) -> Optional[AgentTaskRecord]:
        return self._tasks.get(task_id)

    def aggregate_state(self) -> ScopeActivityState:
        if any(scope.state == "tool" for scope in self._scopes.values()):
            return "tool"
        if any(scope.state == "thinking" for scope in self._scopes.values()):
            return "thinking"
        return "idle"

    def _record_recent(self, task_id: str) -> None:
        if task_id in self._recent_ids:
            self._recent_ids.remove(task_id)
        self._recent_ids.append(task_id)
        while len(self._recent_ids) > self._max_recent:
            evicted = self._recent_ids.popleft()
            record = self._tasks.get(evicted)
            if record is not None and record.status not in {"queued", "running"}:
                self._tasks.pop(evicted, None)

    def snapshot(
        self,
        *,
        inbox: Sequence[Dict[str, Any]],
        scope_resolver: Callable[[str], str],
        chat_name_resolver: Callable[[str], str],
        chat_id: Optional[str] = None,
        recent_limit: int = 10,
        uses_per_chat: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """生成状态快照；传入 chat_id 时仅暴露该聊天自己的任务与会话，避免跨聊信息泄露。"""
        now = time.time()
        is_scoped = chat_id is not None
        queued_per_scope: Dict[str, int] = {}
        queued_tasks: List[Dict[str, Any]] = []
        own_queue_pos = 0

        for position, record in enumerate(inbox, start=1):
            task_id = str(record.get("id", ""))
            origin = str(record.get("reply_to", ""))
            scope_key = resolve_record_scope(record, scope_resolver, uses_per_chat=uses_per_chat)
            queued_per_scope[scope_key] = queued_per_scope.get(scope_key, 0) + 1
            if is_scoped and origin != chat_id:
                continue
            own_queue_pos += 1
            tracked = self._tasks.get(task_id)
            if tracked is None:
                tracked = AgentTaskRecord(
                    task_id=task_id,
                    scope_key=scope_key,
                    chat_id=origin,
                    summary=extract_record_summary(record),
                    status="queued",
                )
            task_dict = tracked.to_dict(
                chat_name_resolver=chat_name_resolver,
                now=now,
                queue_position=own_queue_pos if is_scoped else position,
                redact_shared_session=is_scoped,
            )
            if task_dict["scope_key"] != scope_key:
                task_dict["scope_key"] = scope_key
                if scope_key == SHARED_SCOPE_KEY and is_scoped:
                    task_dict["external_session_id"] = None
            queued_tasks.append(task_dict)

        active_tasks: List[Dict[str, Any]] = []
        for task in self._tasks.values():
            if task.status != "running":
                continue
            if is_scoped and task.chat_id != chat_id:
                continue
            active_tasks.append(
                task.to_dict(
                    chat_name_resolver=chat_name_resolver,
                    now=now,
                    redact_shared_session=is_scoped,
                )
            )
        active_tasks.sort(key=lambda item: item["started_at"] or 0.0)

        recent_tasks: List[Dict[str, Any]] = []
        for task_id in reversed(self._recent_ids):
            task = self._tasks.get(task_id)
            if task is None or task.status in {"queued", "running"}:
                continue
            if is_scoped and task.chat_id != chat_id:
                continue
            recent_tasks.append(
                task.to_dict(
                    chat_name_resolver=chat_name_resolver,
                    now=now,
                    redact_shared_session=is_scoped,
                )
            )
            if len(recent_tasks) >= recent_limit:
                break

        sessions: List[Dict[str, Any]] = []
        for scope_key, scope in self._scopes.items():
            if is_scoped:
                # 共享会话（shared 模式与 dsh_desktop）承载多个聊天的计划、思考、在途任务和错误，
                # 普通聊天只能查看按发起聊天过滤后的任务列表，不得读取共享会话详情。
                if scope_key == SHARED_SCOPE_KEY:
                    continue
                target_scope = scope_resolver(chat_id)
                if scope_key != target_scope and scope.chat_id != chat_id:
                    continue
            sessions.append(
                scope.to_dict(
                    chat_name_resolver=chat_name_resolver,
                    now=now,
                    queued_count=queued_per_scope.get(scope_key, 0),
                )
            )
        sessions.sort(
            key=lambda item: (
                item["state"] != "idle",
                item["queued_count"] > 0,
                item["last_activity_at"],
            ),
            reverse=True,
        )

        pending_permissions: List[Dict[str, Any]] = []
        for perm in sorted(self._pending_permissions.values(), key=lambda item: item.created_at):
            if is_scoped and perm.chat_id != chat_id:
                continue
            pending_permissions.append(
                perm.to_dict(
                    chat_name_resolver=chat_name_resolver,
                    now=now,
                    redact_shared_session=is_scoped,
                )
            )

        return {
            "active_tasks": active_tasks,
            "queued_tasks": queued_tasks,
            "recent_tasks": recent_tasks,
            "sessions": sessions,
            "pending_permissions": pending_permissions,
            "total_queued_count": len(queued_tasks) if is_scoped else len(inbox),
        }
