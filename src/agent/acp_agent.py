"""独立 ACP Agent：按聊天流隔离外部会话、支持并发调度、原生 Plan 追踪与单轮超时保护。"""

from collections import OrderedDict
from contextlib import AsyncExitStack, suppress
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Literal, Optional, Sequence, Set, Tuple
from uuid import uuid4

import asyncio
import base64
import hashlib
import os
import time

from src.common.async_work import run_sync_work
from src.common.data_models.message_component_data_model import ImageComponent
from src.common.json_storage import read_json, write_json
from src.common.logger import get_logger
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

from .acp import ACPConnection, ACPRequestError, desktop_manifest, resolve_resume_method
from .acp_helpers import (
    _MAX_PERSISTED_TOOL_OUTPUT_BYTES,
    AgentCapacityDeferredError,
    AgentTurnError,
    _bound_tool_output,
    _resolve_record_scope,
    await_prompt_with_watchdogs,
    extract_block_text,
    format_permission_detail,
    select_next_runnable_batch,
)
from .acp_mode_controls import _AcpModeControlMixin
from .acp_permissions import _AcpPermissionMixin
from .acp_session_pool import _ACP_METHOD_NOT_FOUND_CODE, _AcpSessionPoolMixin
from .history import AgentHistory
from .mcp_server import ToolMCPServer
from .policy import PermissionDecision, evaluate_permission_policy
from .tracker import DIRECT_SCOPE_KEY, SHARED_SCOPE_KEY, AgentTaskTracker, ScopeActivityState

if TYPE_CHECKING:
    from .service import AgentService

logger = get_logger("agent.acp")

_LEGACY_PENDING_KEY = "__legacy__"
_REAL_ACP_CONNECTION = ACPConnection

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

__all__ = [
    "ACP_PROMPT_ACTIVITY_UPDATES",
    "ACPConnection",
    "AcpAgent",
    "AgentCapacityDeferredError",
    "AgentTurnError",
    "ToolMCPServer",
    "_ACP_METHOD_NOT_FOUND_CODE",
    "_MAX_PERSISTED_TOOL_OUTPUT_BYTES",
    "_REAL_ACP_CONNECTION",
    "_bound_tool_output",
    "evaluate_permission_policy",
    "select_next_runnable_batch",
]


class AcpAgent(_AcpSessionPoolMixin, _AcpModeControlMixin, _AcpPermissionMixin):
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
        self._opening_control_updates: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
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

    def _acp_connection_cls(self) -> Any:
        return ACPConnection

    def _mcp_server_cls(self) -> Any:
        return ToolMCPServer

    def _evaluate_permission_policy_fn(self) -> Callable[..., Tuple[Any, Optional[bool]]]:
        return evaluate_permission_policy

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
        return extract_block_text(content)

    @staticmethod
    def _format_permission_detail(tool_call: Dict[str, Any], params: Dict[str, Any]) -> str:
        return format_permission_detail(tool_call, params)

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
        return await await_prompt_with_watchdogs(
            task,
            activity_event=activity_event,
            turn_timeout=turn_timeout,
            idle_timeout=idle_timeout,
            idle_paused=idle_paused,
            approval_timeout=approval_timeout,
        )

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
            opening_buf = self._opening_control_updates.get(session_id)
            if opening_buf is not None and kind in {"current_mode_update", "config_option_update"}:
                if len(opening_buf) >= 32:
                    del opening_buf[0]
                opening_buf.append((self._active_wire_update_seq(), deepcopy(update)))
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
            conn_cls = self._acp_connection_cls()
            if isinstance(conn_cls, type) and isinstance(connection, conn_cls):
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
            self._opening_control_updates.clear()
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
