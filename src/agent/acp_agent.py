"""独立 ACP Agent：按聊天流隔离外部会话、连接/会话池管理、模式控制、原生 Plan 追踪与超时保护。"""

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
    ReasoningRepresentation,
    RoleType,
    SystemMessageItem,
    UserMessageItem,
)
from src.llm_models.payload_content.context_snapshot import serialize_context_item_snapshot

from .acp import (
    ACPConnection,
    ACPRequestError,
    build_mcp_server_mount,
    desktop_manifest,
    resolve_resume_method,
    session_cwd,
)
from .acp_helpers import (
    ACP_PROMPT_ACTIVITY_UPDATES,
    _MAX_PERSISTED_TOOL_OUTPUT_BYTES,
    AgentCapacityDeferredError,
    AgentTurnError,
    ScopeSession,
    _bound_tool_input,
    _bound_tool_output,
    _resolve_record_scope,
    await_prompt_with_watchdogs,
    extract_block_text,
    select_next_runnable_batch,
)
from .acp_permissions import AcpPermissionController
from .history import AgentHistory
from .mcp_server import ToolMCPServer
from .policy import PermissionDecision, evaluate_permission_policy
from .tracker import DIRECT_SCOPE_KEY, SHARED_SCOPE_KEY, AgentTaskTracker, ScopeActivityState

if TYPE_CHECKING:
    from .service import AgentService

logger = get_logger("agent.acp")

_LEGACY_PENDING_KEY = "__legacy__"
_ACP_METHOD_NOT_FOUND_CODE = -32601
_REAL_ACP_CONNECTION_CLS = ACPConnection

__all__ = [
    "ACP_PROMPT_ACTIVITY_UPDATES",
    "ACPConnection",
    "AcpAgent",
    "AgentCapacityDeferredError",
    "AgentTurnError",
    "ScopeSession",
    "ToolMCPServer",
    "_ACP_METHOD_NOT_FOUND_CODE",
    "_MAX_PERSISTED_TOOL_OUTPUT_BYTES",
    "_bound_tool_output",
    "evaluate_permission_policy",
    "select_next_runnable_batch",
]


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
        self._sessions: OrderedDict[str, ScopeSession] = OrderedDict()
        self._abandoned_sessions: Set[str] = set()
        self._unclosed_remote_sessions: Set[str] = set()
        self._pending_open_slots: Set[str] = set()
        self._pending_open_cleanup_tasks: Set[asyncio.Task[None]] = set()
        self._reaping_saved_sids: Dict[str, asyncio.Task[None]] = {}
        self._recycling_task: Optional[asyncio.Task[None]] = None
        self._recycle_pending: bool = False
        self._save_write_seq: int = 0
        self._permissions = AcpPermissionController(self)

    # ------------------------------------------------------------------
    # 按 scope 聚合的会话状态访问与基本属性
    # ------------------------------------------------------------------

    @property
    def _permission_waiters(
        self,
    ) -> Dict[str, Tuple[str, asyncio.Future[Tuple[PermissionDecision, str]], List[Dict[str, Any]]]]:
        return self._permissions.waiters

    def _get_session(self, scope_key: str) -> ScopeSession:
        session = self._sessions.get(scope_key)
        if session is None:
            session = ScopeSession(scope_key=scope_key)
            self._sessions[scope_key] = session
        return session

    def _find_session_by_id(self, session_id: str) -> Optional[ScopeSession]:
        if not session_id:
            return None
        for session in self._sessions.values():
            if session.session_id == session_id:
                return session
        return None

    def _find_replaying_session(self, session_id: str) -> Optional[ScopeSession]:
        if not session_id:
            return None
        for session in self._sessions.values():
            if session.replaying_session_id == session_id:
                return session
        return None

    def _open_session_id(self, scope_key: str) -> Optional[str]:
        session = self._sessions.get(scope_key)
        return session.session_id if session is not None else None

    def _open_session_items(self) -> List[Tuple[str, str]]:
        return [(s.scope_key, s.session_id) for s in self._sessions.values() if s.session_id]

    def _active_scope_keys(self) -> Set[str]:
        return {s.scope_key for s in self._sessions.values() if s.active}

    def _bind_open_session(self, scope_key: str, session_id: str) -> ScopeSession:
        session = self._get_session(scope_key)
        session.session_id = session_id
        session.mcp_server = self.mcp
        self._sessions.move_to_end(scope_key)
        return session

    def _latest_open_session_id(self) -> Optional[str]:
        for session in reversed(self._sessions.values()):
            if session.session_id:
                return session.session_id
        return None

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
        session = self._get_session(scope_key)
        if session.turn_token != turn_token:
            session.turn_seq += 1
            session.cancelling = False
            session.approval_notified = False
            session.active_task_ids.clear()
        session.turn_token = turn_token
        session.last_turn_token = turn_token

    def clear_scope_turn(self, scope_key: str, turn_token: Optional[str]) -> None:
        """清理已完成或启动前被取消回合的活跃令牌与取消标记。"""
        if turn_token is None:
            return
        session = self._sessions.get(scope_key)
        if session is None:
            return
        if session.prompt_active_token == turn_token:
            session.prompt_active_token = None
        if session.turn_token == turn_token:
            session.turn_token = None
            session.cancelling = False
            session.approval_notified = False

    def current_turn_token(self, scope_key: str) -> Optional[str]:
        session = self._sessions.get(scope_key)
        return session.turn_token if session is not None else None

    def last_turn_token(self, scope_key: str) -> Optional[str]:
        session = self._sessions.get(scope_key)
        return session.last_turn_token if session is not None else None

    def mark_scope_cancelling(self, scope_key: str) -> None:
        """按回合同步标记指定会话进入取消态，不影响同会话后续新回合的审批能力。"""
        session = self._sessions.get(scope_key)
        if session is not None and session.turn_token is not None:
            session.cancelling = True
        self._permissions.cancel_scope(scope_key)

    def _record_turn_cancel_result(
        self,
        scope_key: str,
        turn_token: Optional[str],
        acknowledged: bool,
        *,
        session_detached: bool = False,
    ) -> None:
        if not turn_token:
            return
        self._get_session(scope_key).last_cancel_outcome = (turn_token, acknowledged, session_detached)

    def read_turn_cancel_outcome(self, turn_token: Optional[str]) -> Tuple[bool, bool]:
        """幂等读取指定回合的取消结果 (acknowledged, session_detached)，供多个并发取消方共享。"""
        if not turn_token:
            return True, False
        for session in self._sessions.values():
            outcome = session.last_cancel_outcome
            if outcome is not None and outcome[0] == turn_token:
                return outcome[1], outcome[2]
        return True, False

    def turn_claimed_task_ids(self, turn_token: Optional[str]) -> Set[str]:
        if not turn_token:
            return set()
        for session in self._sessions.values():
            if session.turn_token == turn_token or session.last_turn_token == turn_token:
                return set(session.active_task_ids)
        return set()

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

    # ------------------------------------------------------------------
    # 权限委托薄接口
    # ------------------------------------------------------------------

    def _record_tracked_tool_call(self, session_id: str, update: Dict[str, Any]) -> Dict[str, Any]:
        return self._permissions.record_tool_call(session_id, update)

    async def _handle_permission_request(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return await self._permissions.handle_request(params)

    def _make_permission_write_guard(self, params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
        return self._permissions.make_write_guard(params)

    def _make_permission_delivery_failure_handler(
        self,
        connection: Any,
        params: Dict[str, Any],
    ) -> Callable[[str], Awaitable[None]]:
        return self._permissions.make_delivery_failure_handler(connection, params)

    def resolve_permission(
        self,
        request_id: str,
        decision: PermissionDecision,
        *,
        option_id: str = "",
    ) -> Dict[str, Any]:
        return self._permissions.resolve(request_id, decision, option_id=option_id)

    def _cancel_scope_permissions(self, scope_key: str) -> None:
        self._permissions.cancel_scope(scope_key)

    def _cancel_all_permissions(self) -> None:
        self._permissions.cancel_all()

    # ------------------------------------------------------------------
    # 状态持久化与入队
    # ------------------------------------------------------------------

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
            await self._save_locked(self.inbox)

    async def _save_locked(self, inbox: List[Dict[str, Any]]) -> None:
        # run_sync_work 在取消时也等写线程退出，释放锁前即可确定磁盘上的快照。
        self._backends[self.state_key] = {
            "pending": self.pending,
            "pending_turns": self.pending_turns,
            "backend_state": self.backend_state,
        }
        state = deepcopy({"inbox": inbox, "backends": self._backends})
        self._save_write_seq += 1
        await run_sync_work(write_json, self.history.root / "state.json", state)

    def _retract_enqueue(self, task_id: str) -> None:
        """目录同步、恢复运行或取消可能发生在原子替换之后，只撤回本次尚未发布的队尾。"""
        path = self.history.root / "state.json"
        if not path.exists():
            return
        state = read_json(path)
        inbox = state["inbox"]
        if inbox and inbox[-1]["id"] == task_id:
            inbox.pop()
            write_json(path, state)

    async def _save_rollback_best_effort(self, *, retries: int = 1) -> bool:
        """在回滚或会话摘除路径中将最新内存状态落盘：抵御重复取消并在临时写盘失败时重试。"""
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
        async with self._lock:
            # 调度器无锁读取 inbox，候选任务在写盘成功前不可见。
            try:
                await self._save_locked([*self.inbox, record])
                if kind == "user":
                    await self.service.resume_after_error()
            except (Exception, asyncio.CancelledError):
                await run_sync_work(self._retract_enqueue, record["id"])
                raise
            self.inbox.append(record)
            self.tracker.register_queued(record["id"], resolved_scope, reply_to, text)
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
        has_images = any(
            isinstance(part, ContextImagePart)
            for item in items
            if isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem))
            for part in item.parts
        )
        packed_items = (
            await asyncio.to_thread(self.history.pack, items)
            if has_images
            else [serialize_context_item_snapshot(item) for item in items]
        )
        payload: Dict[str, Any] = {
            "id": uuid4().hex,
            "time": datetime.now().astimezone().isoformat(),
            "kind": kind,
            "items": packed_items,
        }
        if scope_key:
            payload["scope_key"] = scope_key
        if chat_id:
            payload["chat_id"] = chat_id
        return payload

    @staticmethod
    def _build_inline_text_record(
        text_value: str,
        *,
        is_thought: bool,
        logical_turn_id: str,
        scope_key: str,
        chat_id: str,
    ) -> Dict[str, Any]:
        """纯文本流式分片直接构造轻量历史快照，避免每帧触发线程调度抖动。"""
        now = datetime.now().astimezone()
        meta = {
            "item_id": uuid4().hex,
            "logical_turn_id": logical_turn_id,
            "timestamp": now.isoformat(),
        }
        if is_thought:
            snapshot: Dict[str, Any] = {
                "item_type": "ReasoningItem",
                "meta": meta,
                "representation": ReasoningRepresentation.RAW_TEXT.value,
                "summary_parts": [],
                "text_parts": [text_value],
            }
        else:
            snapshot = {
                "item_type": "AssistantMessageItem",
                "meta": meta,
                "parts": [{"type": "text", "text": text_value}],
            }
        payload: Dict[str, Any] = {
            "id": uuid4().hex,
            "time": now.isoformat(),
            "kind": "step",
            "items": [snapshot],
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
        session = self._sessions.get(scope_key)
        if session is not None and session.activity_event is not None:
            session.activity_event.set()

    # ------------------------------------------------------------------
    # 会话模式与配置选项控制（直接以 tracker 为单一事实来源）
    # ------------------------------------------------------------------

    def _apply_control_payload(
        self,
        scope_key: str,
        payload: Any,
        *,
        fallback_mode_id: Optional[str] = None,
        fallback_scalar_config: Optional[Tuple[str, Union[str, bool]]] = None,
        apply_modes: bool = True,
        apply_config: bool = True,
    ) -> None:
        if isinstance(payload, dict):
            if apply_modes:
                top_mode = (
                    payload["currentModeId"].strip()
                    if isinstance(payload.get("currentModeId"), str) and payload["currentModeId"].strip()
                    else None
                )
                if isinstance(payload.get("modes"), dict):
                    effective_modes = deepcopy(payload["modes"])
                    if not str(effective_modes.get("currentModeId") or "").strip() and top_mode:
                        effective_modes["currentModeId"] = top_mode
                    self.tracker.set_session_modes(scope_key, effective_modes)
                elif top_mode is not None:
                    self.tracker.update_current_mode(scope_key, top_mode)
                elif fallback_mode_id is not None:
                    self.tracker.update_current_mode(scope_key, fallback_mode_id)

            if apply_config:
                if isinstance(payload.get("configOptions"), list):
                    self.tracker.set_session_config_options(scope_key, payload["configOptions"])
                elif fallback_scalar_config is not None:
                    cfg_id, default_val = fallback_scalar_config
                    if "currentValue" in payload or "value" in payload:
                        raw_val = payload.get("currentValue") if "currentValue" in payload else payload.get("value")
                        eff_val: Union[str, bool] = raw_val if isinstance(raw_val, (str, bool)) else default_val
                    else:
                        eff_val = default_val
                    self.tracker.apply_scalar_config_option(scope_key, cfg_id, eff_val)
        else:
            if apply_modes and fallback_mode_id is not None:
                self.tracker.update_current_mode(scope_key, fallback_mode_id)
            if apply_config and fallback_scalar_config is not None:
                cfg_id, default_val = fallback_scalar_config
                self.tracker.apply_scalar_config_option(scope_key, cfg_id, default_val)

    async def set_session_mode(self, scope_key: str, mode_id: str) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_mode 并刷新会话模式与配置状态。"""
        connection = self.connection
        session = self._sessions.get(scope_key)
        session_id = session.session_id if session is not None else None
        if connection is None or connection.failure is not None or session is None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        session.modes_version += 1
        session.modes_rpc_seq += 1
        req_modes_version = session.modes_version
        req_modes_rpc_seq = session.modes_rpc_seq
        captured_config_version = session.config_version
        captured_config_rpc_seq = session.config_rpc_seq
        resp = await connection.request(
            "session/set_mode",
            {"sessionId": session_id, "modeId": mode_id},
            self.config.acp_timeout,
        )
        resp_wire_seq = (
            connection.consume_response_wire_seq() if isinstance(connection, _REAL_ACP_CONNECTION_CLS) else 0
        )
        if self.connection is not connection or self._open_session_id(scope_key) != session_id:
            raise ValueError("目标 ACP 会话在切换期间已变更或重置，请刷新后重试。")
        modes_fresh = session.modes_rpc_seq == req_modes_rpc_seq and (
            session.modes_version == req_modes_version or resp_wire_seq > session.last_mode_update_wire_seq
        )
        config_fresh = session.config_rpc_seq == captured_config_rpc_seq and (
            session.config_version == captured_config_version or resp_wire_seq > session.last_config_update_wire_seq
        )
        if modes_fresh or config_fresh:
            self._apply_control_payload(
                scope_key,
                resp,
                fallback_mode_id=mode_id,
                apply_modes=modes_fresh,
                apply_config=config_fresh,
            )

        live_modes = self.tracker.get_session_modes(scope_key)
        actual_mode = (
            str(live_modes["current_mode_id"]).strip()
            if live_modes is not None and str(live_modes.get("current_mode_id") or "").strip()
            else mode_id
        )
        return {
            "updated": True,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
            "session_id": session_id,
            "mode_id": actual_mode,
            "config_options": self.tracker.get_session_config_options(scope_key),
        }

    async def set_session_config(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
    ) -> Dict[str, Any]:
        """向外部 ACP 会话发送 session/set_config_option 并刷新配置选项状态。"""
        connection = self.connection
        session = self._sessions.get(scope_key)
        session_id = session.session_id if session is not None else None
        if connection is None or connection.failure is not None or session is None or not session_id:
            raise ValueError("目标聊天尚未建立活动的外部 ACP 会话。")
        cfg_id_clean = config_id.strip()
        payload: Dict[str, Any] = {
            "sessionId": session_id,
            "configId": config_id,
            "value": value,
        }
        if isinstance(value, bool):
            payload["type"] = "boolean"
        session.config_version += 1
        session.config_rpc_seq += 1
        req_config_version = session.config_version
        req_config_rpc_seq = session.config_rpc_seq
        captured_modes_version = session.modes_version
        captured_modes_rpc_seq = session.modes_rpc_seq
        resp = await connection.request("session/set_config_option", payload, self.config.acp_timeout)
        resp_wire_seq = (
            connection.consume_response_wire_seq() if isinstance(connection, _REAL_ACP_CONNECTION_CLS) else 0
        )
        if self.connection is not connection or self._open_session_id(scope_key) != session_id:
            raise ValueError("目标 ACP 会话在切换期间已变更或重置，请刷新后重试。")
        config_fresh = session.config_rpc_seq == req_config_rpc_seq and (
            session.config_version == req_config_version or resp_wire_seq > session.last_config_update_wire_seq
        )
        modes_fresh = session.modes_rpc_seq == captured_modes_rpc_seq and (
            session.modes_version == captured_modes_version or resp_wire_seq > session.last_mode_update_wire_seq
        )
        if config_fresh or modes_fresh:
            self._apply_control_payload(
                scope_key,
                resp,
                fallback_scalar_config=(config_id, value),
                apply_modes=modes_fresh,
                apply_config=config_fresh,
            )

        updated_options = self.tracker.get_session_config_options(scope_key)
        actual_value: Union[str, bool] = value
        for opt in updated_options:
            if str(opt.get("id") or "").strip() == cfg_id_clean and "current_value" in opt:
                raw_live = opt["current_value"]
                if isinstance(raw_live, (str, bool)):
                    actual_value = raw_live
                    break
        result_payload: Dict[str, Any] = {
            "updated": True,
            "scope_key": scope_key,
            "chat_id": self.chat_id_for_scope(scope_key),
            "session_id": session_id,
            "config_id": config_id,
            "value": actual_value,
            "config_options": updated_options,
        }
        live_modes = self.tracker.get_session_modes(scope_key)
        if live_modes is not None and str(live_modes.get("current_mode_id") or "").strip():
            result_payload["mode_id"] = str(live_modes["current_mode_id"]).strip()
        return result_payload

    # ------------------------------------------------------------------
    # 传输生命周期、会话池与 LRU 驱逐
    # ------------------------------------------------------------------

    async def _recycle_transport_locked(self) -> None:
        """在持有 _connect_lock 时通过屏蔽清理任务回收底层连接：关闭完全结束前不释放所有权与容量记录。"""
        if self._recycling_task is not None:
            await asyncio.shield(self._recycling_task)
            return
        connection, mcp = self.connection, self.mcp
        self._cancel_all_permissions()
        for session in self._sessions.values():
            if session.session_id:
                self._abandoned_sessions.add(session.session_id)
                self._unclosed_remote_sessions.add(session.session_id)
            session.clear_open_binding()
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
                        proc = connection.process
                        if proc is not None and proc.returncode is None:
                            close_error = RuntimeError("ACP 旧进程退出未确认，暂不释放连接")
                            logger.warning("%s", close_error)
                        else:
                            conn_closed = True
                if conn_closed and mcp_closed:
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
        connection.permission_handler = self._permissions.handle_request
        connection.permission_guard = self._permissions.make_write_guard
        connection.permission_delivery_failure_factory = (
            lambda params: self._permissions.make_delivery_failure_handler(connection, params)
        )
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
        open_scopes = [scope for scope, _sid in self._open_session_items()]
        if not resumable:
            sessions = self.backend_state.get("sessions")
            if isinstance(sessions, dict):
                for sc in open_scopes:
                    sessions.pop(sc, None)
        for sc in open_scopes:
            self.tracker.bind_session(sc, None)

    def _evict_session_binding(self, victim_scope: str, *, resumable: bool) -> None:
        session = self._sessions.get(victim_scope)
        if session is not None:
            session.clear_open_binding()
        if not resumable:
            sessions = self.backend_state.get("sessions")
            if isinstance(sessions, dict):
                sessions.pop(victim_scope, None)
        self.tracker.bind_session(victim_scope, None)

    async def _evict_excess_sessions(self, *, reusing_unclosed_sid: Optional[str] = None) -> None:
        max_sessions = max(1, self.config.max_chat_sessions)
        resumable = resolve_resume_method(self.capabilities) is not None
        supports_close = "close" in self.capabilities.get("sessionCapabilities", {})
        while True:
            open_items = self._open_session_items()
            other_unclosed = (
                self._unclosed_remote_sessions - {reusing_unclosed_sid}
                if reusing_unclosed_sid
                else self._unclosed_remote_sessions
            )
            if len(open_items) + len(other_unclosed) + len(self._pending_open_slots) < max_sessions:
                return
            active_scopes = self._active_scope_keys()
            open_scope_set = {sc for sc, _ in open_items}
            has_active_open_sibling = bool(active_scopes & open_scope_set)
            if (other_unclosed or self._pending_open_slots) and not has_active_open_sibling:
                self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                await self._recycle_transport_locked()
                return
            victim_scope: Optional[str] = None
            victim_sid = ""
            for candidate_scope, candidate_sid in open_items:
                if candidate_scope not in active_scopes:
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
                    self._evict_session_binding(victim_scope, resumable=resumable)
                    if self.connection is close_conn:
                        self._abandoned_sessions.add(victim_sid)
                        self._unclosed_remote_sessions.add(victim_sid)
                    raise
                except Exception as exc:
                    if not has_active_open_sibling:
                        logger.warning("关闭最旧空闲 ACP 会话失败，将回收整条连接以释放远端会话: %s", victim_sid)
                        self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                        await self._recycle_transport_locked()
                        return
                    logger.warning(
                        "关闭最旧空闲 ACP 会话失败且存在并发回合，转为未关闭占用并延期新会话: %s", victim_sid
                    )
                    self._evict_session_binding(victim_scope, resumable=resumable)
                    self._abandoned_sessions.add(victim_sid)
                    self._unclosed_remote_sessions.add(victim_sid)
                    raise AgentCapacityDeferredError(
                        f"无法关闭最旧空闲 ACP 会话 {victim_sid}，已阻止超过 max_chat_sessions 上限"
                    ) from exc
            elif not supports_close:
                if not has_active_open_sibling:
                    self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                    await self._recycle_transport_locked()
                    return
                raise AgentCapacityDeferredError(
                    "外部 Agent 未声明 session/close 且存在并发回合，无法在不超限的情况下驱逐空闲会话。"
                )
            self._evict_session_binding(victim_scope, resumable=resumable)

    async def _try_close_remote_session(
        self,
        connection: ACPConnection,
        session_id: str,
        *,
        abandon_on_uncertain: bool = True,
        context_label: str = "",
    ) -> None:
        if connection.failure is not None or "close" not in self.capabilities.get("sessionCapabilities", {}):
            return
        try:
            await connection.request("session/close", {"sessionId": session_id}, min(self.config.acp_timeout, 2))
            if self.connection is connection:
                self._unclosed_remote_sessions.discard(session_id)
                self.service._wake.set()
        except ACPRequestError:
            logger.debug("对端明确拒绝关闭 ACP 会话(%s): session=%s", context_label, session_id, exc_info=True)
        except asyncio.CancelledError:
            if abandon_on_uncertain and self.connection is connection:
                self._abandoned_sessions.add(session_id)
            raise
        except Exception:
            if abandon_on_uncertain and self.connection is connection:
                self._abandoned_sessions.add(session_id)
            logger.debug("关闭 ACP 会话未获确认(%s): session=%s", context_label, session_id, exc_info=True)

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
        reap_grace = max(5.0, min(float(self.config.acp_timeout), 30.0))

        async def _reap_late_open() -> None:
            try:
                try:
                    session = await asyncio.wait_for(open_task, reap_grace)
                except ACPRequestError:
                    async with self._connect_lock:
                        if self.connection is connection:
                            self._pending_open_slots.discard(slot_id)
                            self.service._wake.set()
                    return
                except BaseException:
                    return

                async with self._connect_lock:
                    if self.connection is not connection:
                        return
                    late_sid = (
                        saved_sid if saved_sid else (session.get("sessionId") if isinstance(session, dict) else None)
                    )
                    if not isinstance(late_sid, str) or not late_sid:
                        return
                    if self._find_session_by_id(late_sid) is not None:
                        self._pending_open_slots.discard(slot_id)
                        self.service._wake.set()
                        return
                    if not saved_sid:
                        self._abandoned_sessions.add(late_sid)
                    self._unclosed_remote_sessions.add(late_sid)
                    self._pending_open_slots.discard(slot_id)
                    await self._try_close_remote_session(connection, late_sid, context_label="late_open")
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

    async def _close_uncommitted_session_locked(
        self,
        connection: ACPConnection,
        resolved_scope: str,
        session_id: str,
        *,
        was_saved: bool = False,
    ) -> None:
        """建连、选模或落盘失败时尽量关闭未提交的远端会话，失败则记入未关闭远端占用。"""
        if not session_id:
            return
        if self.connection is connection:
            if not was_saved:
                self._abandoned_sessions.add(session_id)
            self._unclosed_remote_sessions.add(session_id)
        await self._try_close_remote_session(connection, session_id, context_label=f"uncommitted:{resolved_scope}")

    async def connect(self, scope_key: Optional[str] = None) -> Tuple[ACPConnection, str]:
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

    async def _connect_locked(self, resolved_scope: str) -> Optional[Tuple[ACPConnection, str]]:
        async with self._connect_lock:
            await self._ensure_transport_locked()

            existing_sid = self._open_session_id(resolved_scope)
            if existing_sid:
                existing_conn = self.connection
                if existing_conn is None or existing_conn.failure is not None:
                    raise RuntimeError("ACP 连接未就绪")
                self._sessions.move_to_end(resolved_scope)
                self._connected_session_id = existing_sid
                return existing_conn, existing_sid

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
                    open_scope_set = {sc for sc, _ in self._open_session_items()}
                    if not (self._active_scope_keys() & open_scope_set):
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
                scope_session = self._get_session(resolved_scope)
                prev_entry_snapshot = deepcopy(entry)
                prev_shared_sid_present = "session_id" in self.backend_state
                prev_shared_sid_val = self.backend_state.get("session_id")
                prev_cwd_present = "cwd" in self.backend_state
                prev_cwd_val = self.backend_state.get("cwd")
                prev_connected_sid = self._connected_session_id
                prev_tracked_sid = self.tracker.bound_session_id(resolved_scope)
                prev_modes = self.tracker.get_session_modes(resolved_scope)
                prev_config_options = self.tracker.get_session_config_options(resolved_scope)
                prev_modes_version = scope_session.modes_version
                prev_config_version = scope_session.config_version
                prev_modes_rpc_seq = scope_session.modes_rpc_seq
                prev_config_rpc_seq = scope_session.config_rpc_seq
                prev_mode_wire_seq = scope_session.last_mode_update_wire_seq
                prev_config_wire_seq = scope_session.last_config_update_wire_seq
                open_aborted = False
                prebound_sid: Optional[str] = None

                def _bind_opened_session(session_payload: Any) -> None:
                    nonlocal prebound_sid
                    if open_aborted or not isinstance(session_payload, dict):
                        return
                    sid_candidate = saved_sid if saved_sid else session_payload.get("sessionId")
                    if not isinstance(sid_candidate, str) or not sid_candidate:
                        return
                    prebound_sid = sid_candidate
                    self._unclosed_remote_sessions.discard(sid_candidate)
                    self._abandoned_sessions.discard(sid_candidate)
                    self._connected_session_id = sid_candidate
                    self._bind_open_session(resolved_scope, sid_candidate)
                    scope_session.modes_version += 1
                    scope_session.config_version += 1
                    scope_session.modes_rpc_seq += 1
                    scope_session.config_rpc_seq += 1
                    self.tracker.bind_session(
                        resolved_scope,
                        sid_candidate,
                        chat_id=self.chat_id_for_scope(resolved_scope),
                    )
                    self._apply_control_payload(resolved_scope, session_payload)

                def _rollback_memory_binding(target_sid: str) -> None:
                    if scope_session.session_id == target_sid:
                        scope_session.clear_open_binding()
                    scope_session.modes_version = prev_modes_version
                    scope_session.config_version = prev_config_version
                    scope_session.modes_rpc_seq = prev_modes_rpc_seq
                    scope_session.config_rpc_seq = prev_config_rpc_seq
                    scope_session.last_mode_update_wire_seq = prev_mode_wire_seq
                    scope_session.last_config_update_wire_seq = prev_config_wire_seq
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
                    self.tracker.restore_session_controls(resolved_scope, prev_modes, prev_config_options)
                    self.tracker.bind_session(resolved_scope, prev_tracked_sid)

                async def _open_with_load(target_sid: str) -> Dict[str, Any]:
                    # session/load 回放期间屏蔽历史消息、工具及模式/配置回放帧，防止污染历史或模式栏回跳。
                    scope_session.replaying_session_id = target_sid
                    try:
                        return await connection.open_session(
                            self._remote_cwd,
                            effective_mount,
                            target_sid,
                            None,
                            resume_method="load",
                        )
                    finally:
                        scope_session.replaying_session_id = None

                async def _perform_open() -> Dict[str, Any]:
                    if saved_sid is None:
                        result = await connection.open_session(self._remote_cwd, effective_mount, None, None)
                    elif resume_method == "load":
                        result = await _open_with_load(saved_sid)
                    else:
                        try:
                            result = await connection.open_session(self._remote_cwd, effective_mount, saved_sid, None)
                        except ACPRequestError as exc:
                            if (
                                exc.error.get("code") == _ACP_METHOD_NOT_FOUND_CODE
                                and self.capabilities.get("loadSession") is True
                            ):
                                result = await _open_with_load(saved_sid)
                            else:
                                raise
                    # 在同一事件循环节拍内即时绑定会话与初始模式，确保紧随响应到达的 session/update 按序生效。
                    _bind_opened_session(result)
                    return result

                open_slot_id = f"open:{uuid4().hex}"
                open_task: asyncio.Task[Dict[str, Any]] = asyncio.create_task(
                    _perform_open(),
                    name=f"agent.acp.open.{resolved_scope[:12]}",
                )
                try:
                    # 超时后仍接收迟到 sessionId 并交由后台回收器关闭远端会话。
                    session = await asyncio.wait_for(asyncio.shield(open_task), self.config.acp_timeout)
                except ACPRequestError:
                    open_aborted = True
                    raise
                except BaseException:
                    open_aborted = True
                    scope_session.replaying_session_id = None
                    if prebound_sid is not None:
                        _rollback_memory_binding(prebound_sid)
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

                pre_save_write_seq = self._save_write_seq
                save_attempted = False
                saved_once = False

                try:
                    if prebound_sid != connected_session_id:
                        _bind_opened_session(session)
                    if self.config.acp_model:
                        model_result = await connection.select_model(self.config, session, connected_session_id)
                        if isinstance(model_result, dict):
                            self._apply_control_payload(resolved_scope, model_result)

                    if self.connection is not connection or connection.failure is not None:
                        raise RuntimeError("ACP 连接在建连提交期间已失效或变更")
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
                    _rollback_memory_binding(connected_session_id)
                    need_disk_rollback = saved_once or (
                        save_attempted
                        and (
                            self._save_write_seq != pre_save_write_seq
                            or isinstance(commit_exc, asyncio.CancelledError)
                        )
                    )
                    if need_disk_rollback:
                        await self._save_rollback_best_effort(retries=1)
                    await self._close_uncommitted_session_locked(
                        connection, resolved_scope, connected_session_id, was_saved=bool(saved_sid)
                    )
                    raise
                if self.connection is not connection or connection.failure is not None:
                    raise RuntimeError("ACP 连接在建连提交后已失效或变更")
                return connection, connected_session_id
            except BaseException:
                if not self._open_session_items() and not any(s != resolved_scope for s in self._active_scope_keys()):
                    await self._recycle_transport_locked()
                raise

    def _detach_abandoned_session(self, scope_key: str, session_id: str) -> None:
        """彻底摘除未确认取消的失控会话（内存映射与持久化 session_id），禁止后续回合复用并继续计入远端容量。"""
        self._abandoned_sessions.add(session_id)
        self._unclosed_remote_sessions.add(session_id)
        session = self._sessions.get(scope_key)
        if session is not None and session.session_id == session_id:
            session.clear_open_binding()
        if self._connected_session_id == session_id:
            self._connected_session_id = self._latest_open_session_id()
        if scope_key == SHARED_SCOPE_KEY:
            if self.backend_state.get("session_id") == session_id:
                self.backend_state.pop("session_id", None)
                self.backend_state.pop("policy", None)
        else:
            sessions = self.backend_state.get("sessions")
            if isinstance(sessions, dict):
                entry = sessions.get(scope_key)
                if isinstance(entry, dict) and entry.get("session_id") == session_id:
                    entry.pop("session_id", None)
                    entry.pop("policy", None)
        self.tracker.clear_session_controls(scope_key)
        self.tracker.bind_session(scope_key, None)

    def _can_schedule_scope(self, scope_key: str, busy_scopes: Set[str]) -> bool:
        """检查在当前远端会话占用与已准入待建名额下是否能安全调度 scope_key，避免超收或暂停全局队列。"""
        if not self.uses_per_chat_sessions:
            return True
        if self._recycling_task is not None:
            return False
        open_scopes = {sc for sc, _ in self._open_session_items()}
        all_busy = set(busy_scopes) | self._active_scope_keys()
        active_open = {s for s in open_scopes if s in all_busy}
        pending_new = {s for s in all_busy if s not in open_scopes}
        if self.connection is not None and self.connection.failure is not None:
            return not active_open and not pending_new
        if scope_key in open_scopes:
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
                return False
            if saved_sid in self._abandoned_sessions:
                return not active_open and not pending_new
        reusing_unclosed = (
            isinstance(saved_sid, str)
            and bool(saved_sid)
            and saved_sid in self._unclosed_remote_sessions
            and saved_sid not in self._abandoned_sessions
        )
        unclosed_other_count = len(self._unclosed_remote_sessions) - (1 if reusing_unclosed else 0)
        unaccounted_remote = unclosed_other_count + len(self._pending_open_slots)
        occupied = len(open_scopes) + unaccounted_remote + len(pending_new)
        if occupied < max_sessions:
            return True
        if not active_open and not pending_new:
            return True
        if self.connection is None:
            return False
        supports_close = "close" in self.capabilities.get("sessionCapabilities", {})
        if not supports_close:
            return False
        idle_count = len(open_scopes) - len(active_open)
        non_evictable = len(active_open) + len(pending_new) + unaccounted_remote
        return idle_count > 0 and non_evictable < max_sessions

    def _scope_needs_drain_barrier(self, scope_key: str, busy_scopes: Set[str]) -> bool:
        """若较早排队的会话因活跃兄弟占槽/待回收连接而被阻塞，激活排空栅栏阻止后来消息插队造成饥饿。"""
        if not self.uses_per_chat_sessions or self._recycling_task is not None:
            return False
        all_busy = set(busy_scopes) | self._active_scope_keys()
        if scope_key in all_busy:
            return False
        return bool(all_busy) and not self._can_schedule_scope(scope_key, busy_scopes)

    async def reset_scope(self, scope_key: str) -> Dict[str, Any]:
        """显式重置指定会话的外部 ACP 绑定，使下一轮任务开启全新外部会话。"""
        async with self._connect_lock:
            existing_session = self._sessions.pop(scope_key, None)
            previous_sid = existing_session.session_id if existing_session is not None else None
            was_open_on_connection = previous_sid is not None
            if previous_sid is not None and self._connected_session_id == previous_sid:
                self._connected_session_id = self._latest_open_session_id()
            if scope_key == SHARED_SCOPE_KEY:
                stored = self.backend_state.pop("session_id", None)
                if previous_sid is None and isinstance(stored, str):
                    previous_sid = stored
                self.backend_state.pop("policy", None)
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
                self._abandoned_sessions.add(previous_sid)
                if was_open_on_connection and self.connection is not None:
                    self._unclosed_remote_sessions.add(previous_sid)
            self.pending_turns.pop(scope_key, None)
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

    # ------------------------------------------------------------------
    # session/update 处理与回放屏蔽
    # ------------------------------------------------------------------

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

        if session_id in self._abandoned_sessions:
            return

        meta = params.get("_meta")
        replaying_session = self._find_replaying_session(session_id)
        is_replay = (isinstance(meta, dict) and meta.get("isReplay") is True) or (replaying_session is not None)

        session = self._find_session_by_id(session_id) or (replaying_session if is_replay else None)
        if session is None:
            return
        scope_key = session.scope_key
        chat_id = self.chat_id_for_scope(scope_key)

        plan_obj_for_id = update.get("plan")
        nested_plan_id = plan_obj_for_id.get("planId") if isinstance(plan_obj_for_id, dict) else None
        top_plan_id = update.get("planId")
        plan_id = (
            nested_plan_id
            if isinstance(nested_plan_id, str) and nested_plan_id.strip()
            else (top_plan_id if isinstance(top_plan_id, str) and top_plan_id.strip() else None)
        )

        # 回放期间屏蔽历史消息、思考、工具流以及历史模式/配置控制帧（避免回放旧控制帧覆盖最新模式栏状态）；
        # 仅静默恢复 plan 与 usage 状态。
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
                logical_turn_id = str(update.get("messageId", session_id))
                # 流式片段必须原样保存；纯文本分片直接构造轻量快照，避免线程调度抖动。
                record = self._build_inline_text_record(
                    text_value,
                    is_thought=is_thought,
                    logical_turn_id=logical_turn_id,
                    scope_key=scope_key,
                    chat_id=chat_id,
                )
                stream_kind = "agent_thought_chunk" if is_thought else "agent_message_chunk"
                message_key = f"{scope_key}:{stream_kind}:{update.get('messageId') or session_id}"
                await self.history.append(record, stream_key=message_key)
                return
            if isinstance(content, dict) and content.get("type") == "image":
                self.tracker.note_activity(scope_key)
                self._pulse_prompt_activity(scope_key)
                items: List[ContextItem] = [
                    ContextItemBuilder()
                    .set_role(RoleType.Assistant)
                    .add_image_content(content["mimeType"].split("/")[-1], content["data"])
                    .build()
                ]
                record = await self.record("step", items, scope_key=scope_key, chat_id=chat_id)
                await self.history.append(record)
            return
        elif kind in {"tool_call", "tool_call_update"}:
            self._pulse_prompt_activity(scope_key)
            merged_tool = self._permissions.record_tool_call(session_id, update)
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
                raw["tool_call"] = {"func_name": title, "args": _bound_tool_input(update.get("rawInput", {}))}
            else:
                raw.update(
                    tool_name=title,
                    success=status != "failed",
                    output=_bound_tool_output(update.get("rawOutput", update.get("content", update))),
                )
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
            self.tracker.note_usage(scope_key, update)
        elif kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
            session.modes_version += 1
            update_wire_seq = (
                self.connection.current_update_wire_seq
                if isinstance(self.connection, _REAL_ACP_CONNECTION_CLS)
                else 0
            )
            if update_wire_seq > session.last_mode_update_wire_seq:
                session.last_mode_update_wire_seq = update_wire_seq
            self.tracker.update_current_mode(scope_key, update["currentModeId"])
        elif kind == "config_option_update" and isinstance(update.get("configOptions"), list):
            session.config_version += 1
            update_wire_seq = (
                self.connection.current_update_wire_seq
                if isinstance(self.connection, _REAL_ACP_CONNECTION_CLS)
                else 0
            )
            if update_wire_seq > session.last_config_update_wire_seq:
                session.last_config_update_wire_seq = update_wire_seq
            self.tracker.set_session_config_options(scope_key, update["configOptions"])
        elif kind in ACP_PROMPT_ACTIVITY_UPDATES:
            self.tracker.note_activity(scope_key)
            self._pulse_prompt_activity(scope_key)

    # ------------------------------------------------------------------
    # 回合取消、批调度与执行主循环
    # ------------------------------------------------------------------

    async def _run_cancel_prompt(
        self,
        scope_key: str,
        session_id: str,
        prompt: asyncio.Task[Any],
        *,
        turn_token: Optional[str] = None,
        connection: Optional[ACPConnection] = None,
    ) -> bool:
        session = self._sessions.get(scope_key)
        if session is not None and turn_token is not None and session.turn_token == turn_token:
            session.cancelling = True
        self._cancel_scope_permissions(scope_key)
        target_connection = connection if connection is not None else self.connection
        if target_connection is None:
            self._detach_abandoned_session(scope_key, session_id)
            self._record_turn_cancel_result(scope_key, turn_token, False, session_detached=True)
            await self.save()
            return False
        if self.connection is not target_connection:
            # 绑定连接已被兄弟回合或回收流程替换，绝不向新连接误发老 SID 的 cancel 或污染新连接占用统计。
            if session is not None and session.session_id == session_id:
                session.clear_open_binding()
                self.tracker.clear_session_controls(scope_key)
                self.tracker.bind_session(scope_key, None)
            self._record_turn_cancel_result(scope_key, turn_token, False, session_detached=True)
            return False
        if target_connection.failure is not None:
            self._record_turn_cancel_result(scope_key, turn_token, False, session_detached=True)
            self._detach_abandoned_session(scope_key, session_id)
            async with self._connect_lock:
                other_active = any(s != scope_key for s in self._active_scope_keys())
                if self.connection is target_connection and (not other_active or self.service._closing):
                    resumable = resolve_resume_method(self.capabilities) is not None
                    self._unbind_idle_open_sessions_for_recycle(resumable=resumable)
                    await self._recycle_transport_locked()
            await self.save()
            return False
        grace = min(self.config.acp_timeout, 2) if self.service._closing else self.config.acp_timeout
        try:
            cancel_send_timeout = min(max(grace, 0.2), 2.0)
            await target_connection.notify("session/cancel", {"sessionId": session_id}, timeout=cancel_send_timeout)
            prompt_result = await asyncio.wait_for(asyncio.shield(prompt), grace)
            # 依据 ACP v1，仅当对端明确返回 stopReason == 'cancelled' 时计作取消已确认。
            acknowledged = isinstance(prompt_result, dict) and prompt_result.get("stopReason") == "cancelled"
            self._record_turn_cancel_result(scope_key, turn_token, acknowledged, session_detached=False)
            return acknowledged
        except ACPRequestError:
            self._record_turn_cancel_result(scope_key, turn_token, False, session_detached=False)
            return False
        except (asyncio.TimeoutError, ConnectionError, RuntimeError):
            self._record_turn_cancel_result(scope_key, turn_token, False, session_detached=True)
            if self.connection is target_connection:
                self._detach_abandoned_session(scope_key, session_id)
                async with self._connect_lock:
                    other_active = any(s != scope_key for s in self._active_scope_keys())
                    if self.connection is target_connection and (not other_active or self.service._closing):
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
        connection: Optional[ACPConnection] = None,
    ) -> bool:
        """同一回合的看门狗与手动取消共用单次清理协程与同一份确认结果，避免二次取消打断清理。"""
        if not turn_token:
            return await self._run_cancel_prompt(
                scope_key, session_id, prompt, turn_token=None, connection=connection
            )
        session = self._get_session(scope_key)
        cancel_task = session.cancel_task
        if cancel_task is None:
            cancel_task = asyncio.create_task(
                self._run_cancel_prompt(
                    scope_key, session_id, prompt, turn_token=turn_token, connection=connection
                ),
                name=f"agent.acp.cancel.{scope_key[:12]}",
            )
            session.cancel_task = cancel_task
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
        active_scopes = self._active_scope_keys()
        seen_scopes: Set[str] = set()
        for rec in self.inbox:
            candidate_scope = _resolve_record_scope(rec, self.scope_key_for, uses_per_chat=True)
            if candidate_scope in seen_scopes:
                continue
            seen_scopes.add(candidate_scope)
            if candidate_scope in effective_busy or candidate_scope in active_scopes:
                effective_busy.add(candidate_scope)
                continue
            if not self._can_schedule_scope(candidate_scope, busy_scopes):
                if self._scope_needs_drain_barrier(candidate_scope, busy_scopes):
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
        selected = self.select_next_runnable_batch(busy_scopes=self._active_scope_keys())
        if selected is None:
            return
        scope_key, batch = selected
        await self.run_batch(scope_key, batch)

    async def run_batch(
        self,
        scope_key: str,
        batch: List[Dict[str, Any]],
    ) -> None:
        resolved_token = self.current_turn_token(scope_key)
        if resolved_token is None:
            resolved_token = uuid4().hex
            self.register_scope_turn(scope_key, resolved_token)
        scope_session = self._get_session(scope_key)
        scope_session.active = True
        task_ids: List[str] = []
        finished_recorded = False
        try:
            drained = await self._drain_uncertain_pending(scope_key)
            if drained:
                batch = [record for record in batch if record["id"] not in drained]
            if not batch:
                return
            origin = str(batch[0].get("reply_to", ""))
            connection, session_id = await self.connect(scope_key)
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
                current_inbox_ids = {rec["id"] for rec in self.inbox}
                remaining = [rec for rec in batch if rec["id"] in current_inbox_ids]
                if len(remaining) != len(batch):
                    batch = remaining
                    if not batch:
                        return
                    continue

                prompt: List[Dict[str, Any]] = []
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

                if (
                    self.connection is not connection
                    or connection.failure is not None
                    or self._open_session_id(scope_key) != session_id
                ):
                    raise RuntimeError("ACP 连接或会话在准备发送前已变更或失效")

                task_ids = [record["id"] for record in batch]
                claimed_ids = set(task_ids)
                self.inbox = [rec for rec in self.inbox if rec["id"] not in claimed_ids]
                scope_session.active_task_ids = set(claimed_ids)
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

                if (
                    self.connection is not connection
                    or connection.failure is not None
                    or self._open_session_id(scope_key) != session_id
                ):
                    raise RuntimeError("ACP 连接或会话在发送 prompt 前已变更或失效")
            except BaseException as exc:
                is_cancelled = isinstance(exc, asyncio.CancelledError)
                stop_reason = "cancelled" if is_cancelled else "error"
                status = "cancelled" if is_cancelled else "failed"
                error_text = "任务已取消" if is_cancelled else str(exc)
                self.backend_state["stop_reason"] = stop_reason
                self.pending_turns.pop(scope_key, None)
                scope_session.active_task_ids.clear()
                self.tracker.mark_finished(
                    scope_key,
                    task_ids,
                    status=status,
                    stop_reason=stop_reason,
                    error=error_text,
                )
                finished_recorded = True
                await self._save_rollback_best_effort(retries=1)
                raise

            turn_timeout = self.config.acp_turn_timeout
            idle_timeout = self.config.acp_idle_timeout
            approval_timeout = self.config.acp_approval_timeout
            activity_event = asyncio.Event()
            scope_session.activity_event = activity_event
            task = asyncio.create_task(
                connection.request("session/prompt", {"sessionId": session_id, "prompt": prompt}),
                name=f"agent.acp.prompt.{scope_key[:12]}",
            )
            scope_session.prompt_active_token = resolved_token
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
                        await self._cancel_prompt(
                            scope_key, session_id, task, turn_token=resolved_token, connection=connection
                        )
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
                self.backend_state["stop_reason"] = "error"
                self.pending_turns.pop(scope_key, None)
                self.tracker.mark_finished(scope_key, task_ids, status="failed", stop_reason="error", error=str(exc))
                finished_recorded = True
                await self.save()
                raise AgentTurnError(str(exc), batch, scope_key=scope_key) from exc
            except asyncio.CancelledError:
                await self._cancel_prompt(
                    scope_key, session_id, task, turn_token=resolved_token, connection=connection
                )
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
                if scope_session.prompt_active_token == resolved_token:
                    scope_session.prompt_active_token = None
                if scope_session.activity_event is activity_event:
                    scope_session.activity_event = None
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            entry["policy"] = policy_key
            entry["updated_at"] = time.time()
            self.backend_state["stop_reason"] = result["stopReason"]
            self.pending_turns.pop(scope_key, None)
            await self.save()
            if result["stopReason"] != "end_turn":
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
                self.backend_state["stop_reason"] = "error"
                self.pending_turns.pop(scope_key, None)
                scope_session.active_task_ids.clear()
                self.tracker.mark_finished(scope_key, task_ids, status="failed", stop_reason="error", error=str(exc))
                await self._save_rollback_best_effort(retries=1)
            raise
        finally:
            scope_session.active = False
            cancel_task = scope_session.cancel_task
            scope_session.cancel_task = None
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
        """同步从待处理队列移除单条任务并标为 cancelled（不含异步落盘）。"""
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
            open_sids = [sid for _, sid in self._open_session_items()]
            if self._connected_session_id and self._connected_session_id not in open_sids:
                open_sids.append(self._connected_session_id)
            self._cancel_all_permissions()
            self._sessions.clear()
            self._abandoned_sessions.clear()
            self._unclosed_remote_sessions.clear()
            self._pending_open_slots.clear()
            self._reaping_saved_sids.clear()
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
                proc = connection.process
                if proc is not None and proc.returncode is None:
                    raise RuntimeError("ACP 旧进程退出未确认，暂不释放连接")
                if self.connection is connection:
                    self.connection = None
                self._recycle_pending = False

            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(self.save)
                cleanup.push_async_callback(self._permissions.close)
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
