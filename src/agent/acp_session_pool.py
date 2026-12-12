"""ACP 传输生命周期、多聊天会话池、LRU 驱逐与容量栅栏调度。"""

from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple
from uuid import uuid4

import asyncio
import time

from src.common.logger import get_logger
from src.files.provider import FileToolProvider

from .acp import (
    ACPConnection,
    ACPConnection as _REAL_ACP_CONNECTION,
    ACPRequestError,
    build_mcp_server_mount,
    resolve_resume_method,
    session_cwd,
)
from .acp_helpers import AgentCapacityDeferredError
from .tracker import SHARED_SCOPE_KEY

if TYPE_CHECKING:
    from .acp_helpers import _AcpAgentTypingBase as _MixinBase
else:
    _MixinBase = object

logger = get_logger("agent.acp")

_ACP_METHOD_NOT_FOUND_CODE = -32601


class _AcpSessionPoolMixin(_MixinBase):
    """封装 ACP 连接建立与安全回收、按聊天会话 LRU 驱逐、迟到建连收尾及调度栅栏。"""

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
        self._opening_control_updates.clear()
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

        mcp_cls = self._mcp_server_cls()
        self.mcp = mcp_cls(
            [AgentToolProvider(self.service), FileToolProvider()],
            self.service.agent_id,
            self.config.acp_timeout,
            port=self.config.mcp_port,
        )
        conn_cls = self._acp_connection_cls()
        connection = conn_cls(self._update)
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
            assert self.mcp is not None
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
                conn_cls = self._acp_connection_cls()
                is_real_acp = isinstance(conn_cls, type) and isinstance(connection, conn_cls)
                use_native_open_seq = (
                    isinstance(connection, _REAL_ACP_CONNECTION)
                    and type(connection).open_session is _REAL_ACP_CONNECTION.open_session
                    and getattr(connection.open_session, "__func__", None) is _REAL_ACP_CONNECTION.open_session
                    and type(connection).request is _REAL_ACP_CONNECTION.request
                    and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
                )
                use_native_select_model_seq = (
                    isinstance(connection, _REAL_ACP_CONNECTION)
                    and type(connection).select_model is _REAL_ACP_CONNECTION.select_model
                    and getattr(connection.select_model, "__func__", None) is _REAL_ACP_CONNECTION.select_model
                    and type(connection).request is _REAL_ACP_CONNECTION.request
                    and getattr(connection.request, "__func__", None) is _REAL_ACP_CONNECTION.request
                )
                rpc_timeout: Optional[float] = None if is_real_acp else self.config.acp_timeout
                staged_opening_sids: Set[str] = set()
                open_resp_seq_box = [0]
                open_attempt_active = True

                def _stage_opening_controls(resp_seq: int, resp_result: Any) -> None:
                    if not open_attempt_active:
                        return
                    open_resp_seq_box[0] = resp_seq
                    candidate_sid = saved_sid
                    if not candidate_sid and isinstance(resp_result, dict):
                        raw_sid = resp_result.get("sessionId")
                        if isinstance(raw_sid, str) and raw_sid:
                            candidate_sid = raw_sid
                    if not candidate_sid:
                        return
                    # session/load 响应到达后立即结束回放屏蔽态，使同批后续控件通知进入暂存缓冲而非提前写入后被响应覆盖。
                    self._replaying_sessions.pop(candidate_sid, None)
                    if candidate_sid not in self._opening_control_updates:
                        while len(self._opening_control_updates) >= 16:
                            oldest_sid = next(iter(self._opening_control_updates))
                            self._opening_control_updates.pop(oldest_sid, None)
                    self._opening_control_updates[candidate_sid] = {}
                    staged_opening_sids.add(candidate_sid)

                async def _call_open(target_sid: Optional[str], *, method_arg: str = "resume") -> Dict[str, Any]:
                    if use_native_open_seq:
                        res, seq = await connection.open_session_with_seq(
                            self._remote_cwd,
                            effective_mount,
                            target_sid,
                            rpc_timeout,
                            resume_method=method_arg,
                            on_response=_stage_opening_controls,
                        )
                        open_resp_seq_box[0] = seq
                        return res
                    if method_arg == "load":
                        return await connection.open_session(
                            self._remote_cwd,
                            effective_mount,
                            target_sid,
                            rpc_timeout,
                            resume_method="load",
                        )
                    return await connection.open_session(
                        self._remote_cwd,
                        effective_mount,
                        target_sid,
                        rpc_timeout,
                    )

                async def _open_with_load(target_sid: str) -> Dict[str, Any]:
                    # session/load 会先回放历史 session/update；通过 _replaying_sessions 屏蔽回放避免污染历史。
                    self._replaying_sessions[target_sid] = resolved_scope
                    try:
                        return await _call_open(target_sid, method_arg="load")
                    finally:
                        self._replaying_sessions.pop(target_sid, None)

                async def _perform_open() -> Dict[str, Any]:
                    if saved_sid is None:
                        return await _call_open(None)
                    if resume_method == "load":
                        return await _open_with_load(saved_sid)
                    try:
                        return await _call_open(saved_sid)
                    except ACPRequestError as exc:
                        if (
                            exc.error.get("code") == _ACP_METHOD_NOT_FOUND_CODE
                            and self.capabilities.get("loadSession") is True
                        ):
                            return await _open_with_load(saved_sid)
                        raise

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
                    model_resp_seq = 0
                    if self.config.acp_model:
                        effective_session_for_model = session
                        if not isinstance(session.get("configOptions"), list):
                            buffered_cfg = self._opening_control_updates.get(connected_session_id, {}).get(
                                "config_option_update"
                            )
                            if buffered_cfg is not None and isinstance(buffered_cfg[1].get("configOptions"), list):
                                effective_session_for_model = {
                                    **session,
                                    "configOptions": buffered_cfg[1]["configOptions"],
                                }
                        try:
                            if use_native_select_model_seq:
                                model_result, model_resp_seq = await connection.select_model_with_seq(
                                    self.config, effective_session_for_model, connected_session_id
                                )
                            else:
                                model_result = await connection.select_model(
                                    self.config, effective_session_for_model, connected_session_id
                                )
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
                    prev_tracked_sid = self.tracker.bound_session_id(resolved_scope)
                    prev_raw_mode = deepcopy(self._raw_session_mode_meta.get(resolved_scope))
                    prev_ch_revs = deepcopy(self._scope_channel_revs.get(resolved_scope))
                    prev_ch_wires = deepcopy(self._scope_channel_wire_seqs.get(resolved_scope))
                    prev_ch_directs = deepcopy(self._scope_channel_direct_revs.get(resolved_scope))
                    pre_save_write_seq = self._save_write_seq
                    save_attempted = False
                    saved_once = False

                    def _apply_buffered_control_update(buf_seq: int, buf_upd: Dict[str, Any]) -> None:
                        buf_kind = buf_upd.get("sessionUpdate")
                        if buf_kind == "current_mode_update" and isinstance(buf_upd.get("currentModeId"), str):
                            new_mode = buf_upd["currentModeId"]
                            self.tracker.update_current_mode(resolved_scope, new_mode)
                            self._record_raw_mode_state(resolved_scope, current_mode_id=new_mode)
                            self._bump_scope_channel_rev(resolved_scope, [("mode", "")], wire_seq=buf_seq)
                        elif buf_kind == "config_option_update" and isinstance(buf_upd.get("configOptions"), list):
                            _opts, chans = self._apply_full_config_options_with_freshness(
                                resolved_scope, buf_upd["configOptions"]
                            )
                            self._bump_scope_channel_rev(resolved_scope, chans, wire_seq=buf_seq)

                    try:
                        self._unclosed_remote_sessions.discard(connected_session_id)
                        self._abandoned_sessions.discard(connected_session_id)
                        self._connected_session_id = connected_session_id
                        self._open_sessions[resolved_scope] = connected_session_id
                        self._session_to_scope[connected_session_id] = resolved_scope
                        buffered_map = self._opening_control_updates.pop(connected_session_id, {})
                        buffered_updates = sorted(buffered_map.values(), key=lambda item: item[0])
                        self.tracker.bind_session(
                            resolved_scope,
                            connected_session_id,
                            chat_id=self.chat_id_for_scope(resolved_scope),
                        )
                        # 同步外部 Agent 声明的原生 modes 与 configOptions（仅展示与供用户在 WebUI 手动切换，绝不自动篡改）。
                        open_seq = open_resp_seq_box[0]
                        session_top_mode = (
                            session["currentModeId"].strip()
                            if isinstance(session.get("currentModeId"), str) and session["currentModeId"].strip()
                            else None
                        )
                        if isinstance(session.get("modes"), dict):
                            self._record_and_sync_modes(
                                resolved_scope, session["modes"], top_current_mode_id=session_top_mode
                            )
                            if open_seq > 0:
                                self._bump_scope_channel_rev(resolved_scope, [("mode", "")], wire_seq=open_seq)
                        elif session_top_mode is not None:
                            self.tracker.update_current_mode(resolved_scope, session_top_mode)
                            self._record_raw_mode_state(resolved_scope, top_current_mode_id=session_top_mode)
                            if open_seq > 0:
                                self._bump_scope_channel_rev(resolved_scope, [("mode", "")], wire_seq=open_seq)
                        if isinstance(session.get("configOptions"), list):
                            _s_opts, s_chans = self._apply_full_config_options_with_freshness(
                                resolved_scope, session["configOptions"]
                            )
                            if open_seq > 0:
                                self._bump_scope_channel_rev(resolved_scope, s_chans, wire_seq=open_seq)

                        # 按接收序回放紧随 session/new 响应到达、且早于 select_model 响应的控件通知。
                        later_updates: List[Tuple[int, Dict[str, Any]]] = []
                        for buf_seq, buf_upd in buffered_updates:
                            if model_result is not None and model_resp_seq > 0 and buf_seq > model_resp_seq:
                                later_updates.append((buf_seq, buf_upd))
                            else:
                                _apply_buffered_control_update(buf_seq, buf_upd)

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
                                if model_resp_seq > 0:
                                    self._bump_scope_channel_rev(
                                        resolved_scope, [("mode", "")], wire_seq=model_resp_seq
                                    )
                            elif m_top_mode is not None:
                                self.tracker.update_current_mode(resolved_scope, m_top_mode)
                                self._record_raw_mode_state(resolved_scope, top_current_mode_id=m_top_mode)
                                if model_resp_seq > 0:
                                    self._bump_scope_channel_rev(
                                        resolved_scope, [("mode", "")], wire_seq=model_resp_seq
                                    )
                            if isinstance(model_result.get("configOptions"), list):
                                _m_opts, m_chans = self._apply_full_config_options_with_freshness(
                                    resolved_scope, model_result["configOptions"]
                                )
                                if model_resp_seq > 0:
                                    self._bump_scope_channel_rev(resolved_scope, m_chans, wire_seq=model_resp_seq)

                        for buf_seq, buf_upd in later_updates:
                            _apply_buffered_control_update(buf_seq, buf_upd)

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
                        self.tracker.bind_session(resolved_scope, prev_tracked_sid)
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
                finally:
                    open_attempt_active = False
                    for staged_sid in staged_opening_sids:
                        self._opening_control_updates.pop(staged_sid, None)
            except BaseException:
                if not self._open_sessions and not any(s != resolved_scope for s in self._active_scopes):
                    await self._recycle_transport_locked()
                raise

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
