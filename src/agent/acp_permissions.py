"""ACP 在途工具调用补全、权限审批请求处理、写锁守卫与 WebUI 审批应答。"""

from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from uuid import uuid4

import asyncio

from src.common.logger import get_logger

from . import policy as policy_mod
from .acp_helpers import format_permission_detail
from .policy import (
    MUTATION_TOOL_KINDS,
    READ_TOOL_KINDS,
    ChangedPaths,
    PermissionDecision,
    extract_changed_paths,
    has_exec_evidence,
    has_write_or_exec_evidence,
    merge_changed_paths,
    pick_permission_option,
    resolve_tool_kind,
    select_permission_option,
)

if TYPE_CHECKING:
    from .acp_agent import AcpAgent

logger = get_logger("agent.acp")

_MAX_TRACKED_TOOL_CALLS = 256


class AcpPermissionController:
    """组合式 ACP 权限审批控制器，集中管理在途工具补全、审批等待与写锁复核。"""

    def __init__(self, agent: "AcpAgent") -> None:
        self._agent = agent
        self.waiters: Dict[
            str, Tuple[str, asyncio.Future[Tuple[PermissionDecision, str]], List[Dict[str, Any]]]
        ] = {}
        self._notify_tasks: Set[asyncio.Task[None]] = set()

    def record_tool_call(self, session_id: str, update: Dict[str, Any]) -> Dict[str, Any]:
        """按会话缓存最近在途 toolCall 的轻量策略特征，不滞留原始大载荷。"""
        tool_call_id = update.get("toolCallId")
        if not isinstance(tool_call_id, str) or not tool_call_id:
            return dict(update)
        session = self._agent._find_session_by_id(session_id)
        if session is None:
            return dict(update)
        bucket = session.tracked_tool_calls
        existing = bucket.get(tool_call_id)
        merged: Dict[str, Any] = dict(existing) if existing is not None else {"toolCallId": tool_call_id}
        for key in ("kind", "title", "name", "toolName", "status"):
            val = update.get(key)
            if isinstance(val, str):
                merged[key] = val[:500] if key == "title" else val
            elif val is not None:
                merged[key] = val
        prev_paths: Optional[ChangedPaths] = merged.get("_changed_paths")
        update_paths = extract_changed_paths(update)
        merged["_changed_paths"] = merge_changed_paths(prev_paths, update_paths)
        explicit_kind = update.get("kind")
        normalized_kind = explicit_kind.strip().lower() if isinstance(explicit_kind, str) else ""
        explicit_non_read = bool(normalized_kind) and normalized_kind not in READ_TOOL_KINDS
        explicit_non_mutation = bool(normalized_kind) and normalized_kind not in (READ_TOOL_KINDS | MUTATION_TOOL_KINDS)
        merged["_has_write_or_exec"] = (
            bool(merged.get("_has_write_or_exec"))
            or explicit_non_read
            or has_write_or_exec_evidence(update, None, update_paths)
        )
        merged["_has_exec"] = (
            bool(merged.get("_has_exec")) or explicit_non_mutation or has_exec_evidence(update, None)
        )
        if update.get("rawInput") is not None:
            detail_preview = format_permission_detail(update, {})
            if detail_preview:
                merged["_detail"] = detail_preview
        bucket[tool_call_id] = merged
        bucket.move_to_end(tool_call_id)
        while len(bucket) > _MAX_TRACKED_TOOL_CALLS:
            bucket.popitem(last=False)
        return merged

    def _enrich_tool_call(
        self,
        session_id: str,
        tool_call: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], ChangedPaths, bool, bool]:
        enriched = dict(tool_call)
        raw_call_id = enriched.get("toolCallId")
        call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
        session = self._agent._find_session_by_id(session_id)
        tracked = session.tracked_tool_calls.get(call_id) if (session is not None and call_id is not None) else None
        tracked_paths: Optional[ChangedPaths] = None
        prior_write_exec = False
        prior_exec = False
        if isinstance(tracked, dict):
            for key in ("kind", "title", "name", "toolName", "_detail"):
                if enriched.get(key) is None and tracked.get(key) is not None:
                    enriched[key] = tracked[key]
            tracked_paths = tracked.get("_changed_paths")
            prior_write_exec = bool(tracked.get("_has_write_or_exec"))
            prior_exec = bool(tracked.get("_has_exec"))
        request_paths = extract_changed_paths(enriched)
        return enriched, merge_changed_paths(tracked_paths, request_paths), prior_write_exec, prior_exec

    def _is_stale(self, session_id: str, scope_key: str, captured_turn_token: str) -> bool:
        agent = self._agent
        if session_id in agent._abandoned_sessions:
            return True
        session = agent._sessions.get(scope_key)
        if session is None or session.session_id != session_id:
            return True
        return session.turn_token != captured_turn_token or session.cancelling

    def make_write_guard(self, params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
        """在收到权限请求当下同步捕获 (sessionId, scope_key, turn_token)，供写锁内精确复核。"""
        session_id = str(params.get("sessionId") or "").strip()
        session = self._agent._find_session_by_id(session_id) if session_id else None
        captured_scope = session.scope_key if session is not None else None
        captured_token = session.turn_token if session is not None else None

        def _guard(result: Dict[str, Any]) -> bool:
            outcome = result.get("outcome") if isinstance(result, dict) else None
            if not isinstance(outcome, dict) or outcome.get("outcome") != "selected":
                return True
            if captured_scope is None or captured_token is None:
                return False
            return not self._is_stale(session_id, captured_scope, captured_token)

        return _guard

    def make_delivery_failure_handler(
        self,
        connection: Any,
        params: Dict[str, Any],
    ) -> Callable[[str], Awaitable[None]]:
        """捕获当前连接、作用域与回合序号，确保审批投递失败回调不误伤新回合或已收尾回合。"""
        session_id = str(params.get("sessionId") or "").strip()
        session = self._agent._find_session_by_id(session_id) if session_id else None
        captured_scope = session.scope_key if session is not None else None
        captured_token = session.turn_token if session is not None else None
        captured_turn_seq = session.turn_seq if session is not None else 0

        async def _on_failure(reason: str) -> None:
            await self._handle_delivery_failed(
                session_id,
                reason,
                expected_connection=connection,
                expected_scope=captured_scope,
                expected_turn_token=captured_token,
                expected_turn_seq=captured_turn_seq,
            )

        return _on_failure

    async def _handle_delivery_failed(
        self,
        session_id: str,
        reason: str,
        *,
        expected_connection: Any,
        expected_scope: Optional[str],
        expected_turn_token: Optional[str],
        expected_turn_seq: int,
    ) -> None:
        agent = self._agent
        if agent.connection is not expected_connection or not session_id or expected_scope is None:
            return
        session = agent._sessions.get(expected_scope)
        if session is None or session.session_id != session_id:
            return
        if session.turn_seq != expected_turn_seq:
            logger.debug(
                "忽略陈旧审批投递失败回调（会话已进入新回合）: scope=%s session=%s expected_seq=%s current_seq=%s",
                expected_scope,
                session_id,
                expected_turn_seq,
                session.turn_seq,
            )
            return

        active_turn = agent.service._active_turns.get(expected_scope)
        turn_task = active_turn.task if active_turn is not None else None
        already_cancelling = (active_turn is not None and active_turn.cancelled) or session.cancelling
        if already_cancelling and turn_task is not None and not turn_task.done():
            logger.warning(
                "ACP 审批回执未能送达，受影响回合已在取消收尾中，跳过重复 cancel(): scope=%s session=%s reason=%s",
                expected_scope,
                session_id,
                reason,
            )
            agent.mark_scope_cancelling(expected_scope)
            if active_turn is not None:
                active_turn.cancelled = True
            return

        # 仅当对应 ACP session/prompt 仍在远端执行中时才取消回合；已完成落盘/刷盘阶段仅摘除 SID。
        prompt_in_flight = (
            session.prompt_active_token is not None
            and turn_task is not None
            and not turn_task.done()
            and (expected_turn_token is None or session.prompt_active_token == expected_turn_token)
        )
        if prompt_in_flight and turn_task is not None:
            logger.warning(
                "ACP 审批回执未能送达，主动中止受影响会话回合: scope=%s session=%s reason=%s",
                expected_scope,
                session_id,
                reason,
            )
            agent.mark_scope_cancelling(expected_scope)
            if active_turn is not None:
                active_turn.cancelled = True
            turn_task.cancel()
            return

        logger.warning(
            "ACP 审批回执未能送达，完整摘除受影响会话并保留远端容量计数: scope=%s session=%s reason=%s",
            expected_scope,
            session_id,
            reason,
        )
        agent._detach_abandoned_session(expected_scope, session_id)
        if not await agent._save_rollback_best_effort(retries=2):
            logger.warning("摘除审批投递失败的 ACP 会话后落盘失败: scope=%s session=%s", expected_scope, session_id)
        agent.service._wake.set()

    async def handle_request(self, params: Dict[str, Any]) -> Dict[str, Any]:
        agent = self._agent
        session_id = str(params.get("sessionId") or "").strip()
        if not session_id or session_id in agent._abandoned_sessions:
            return {"outcome": {"outcome": "cancelled"}}
        session = agent._find_session_by_id(session_id)
        if session is None:
            return {"outcome": {"outcome": "cancelled"}}
        scope_key = session.scope_key
        captured_turn_token = session.turn_token
        if captured_turn_token is None or session.cancelling:
            return {"outcome": {"outcome": "cancelled"}}

        options_raw = params.get("options")
        options: List[Dict[str, Any]] = (
            [opt for opt in options_raw if isinstance(opt, dict)] if isinstance(options_raw, list) else []
        )
        raw_tool_call = params.get("toolCall")
        tool_call_dict = raw_tool_call if isinstance(raw_tool_call, dict) else {}
        raw_subject = params.get("subject")
        subject_dict = raw_subject if isinstance(raw_subject, dict) else None

        enriched_call, changed_paths, prior_write_exec, prior_exec = self._enrich_tool_call(session_id, tool_call_dict)
        pending_turn = agent.pending_turns.get(scope_key)
        reply_chat_id = str((pending_turn or {}).get("chat_id") or "").strip()
        if not reply_chat_id:
            active_turn = agent.service._active_turns.get(scope_key)
            active_chats = active_turn.chats if active_turn is not None else ()
            reply_chat_id = next((str(cid).strip() for cid in active_chats if str(cid).strip()), "")
        cwd = agent._remote_cwd or str(agent.service.workspace)
        policy_mode = agent.service.config.acp_permission_policy

        req_write_exec = has_write_or_exec_evidence(enriched_call, subject_dict, changed_paths)
        req_exec = has_exec_evidence(enriched_call, subject_dict)
        policy_tool_call = {
            "kind": enriched_call.get("kind"),
            "title": enriched_call.get("title"),
            "name": enriched_call.get("name"),
        }
        policy_subject = (
            {"type": subject_dict.get("type")}
            if isinstance(subject_dict, dict) and subject_dict.get("type") is not None
            else None
        )
        disposition, within_ws = await asyncio.to_thread(
            policy_mod.evaluate_permission_policy,
            policy_mode,
            policy_tool_call,
            subject=policy_subject,
            changed_paths=list(changed_paths) if isinstance(changed_paths, list) else changed_paths,
            cwd=cwd,
            remote_workspace=bool(agent.config.acp_remote_cwd),
            has_prior_write_exec=prior_write_exec or req_write_exec,
            has_prior_exec=prior_exec or req_exec,
        )
        if self._is_stale(session_id, scope_key, captured_turn_token):
            return {"outcome": {"outcome": "cancelled"}}
        if disposition == "allow":
            # 自动放行始终使用 allow_once，不静默向外部 CLI 写入持久授权。
            response, _matched_kind = select_permission_option(options, "allow_once")
            return response
        if disposition == "deny":
            return pick_permission_option(options, "reject_once")

        request_id = uuid4().hex
        waiter: asyncio.Future[Tuple[PermissionDecision, str]] = asyncio.get_running_loop().create_future()
        self.waiters[request_id] = (scope_key, waiter, options)
        session.pending_permission_ids.add(request_id)
        title = str(
            enriched_call.get("title")
            or enriched_call.get("name")
            or enriched_call.get("toolName")
            or enriched_call.get("kind")
            or "外部工具调用"
        )
        agent.tracker.add_pending_permission(
            request_id=request_id,
            scope_key=scope_key,
            chat_id=reply_chat_id,
            session_id=session_id,
            tool_call_id=str(enriched_call.get("toolCallId") or ""),
            tool_kind=resolve_tool_kind(enriched_call, subject=subject_dict),
            title=title,
            detail=format_permission_detail(enriched_call, params),
            changed_paths=changed_paths if isinstance(changed_paths, list) else [],
            paths_unknown=changed_paths == "unknown",
            within_workspace=within_ws,
            options=options,
        )
        agent._pulse_prompt_activity(scope_key)
        if reply_chat_id and not session.approval_notified:
            session.approval_notified = True

            async def _notify_im_approval_pending(
                target_chat: str, op_title: str, req_id: str, req_scope: str, req_turn_token: str
            ) -> None:
                try:
                    from .messaging import report_approval_pending

                    await report_approval_pending(
                        agent.service,
                        target_chat,
                        op_title,
                        request_id=req_id,
                        scope_key=req_scope,
                        turn_token=req_turn_token,
                    )
                except Exception:
                    logger.debug("发送 IM 待审批提示失败: chat=%s", target_chat, exc_info=True)

            notify_task = asyncio.create_task(
                _notify_im_approval_pending(reply_chat_id, title, request_id, scope_key, captured_turn_token),
                name=f"agent.acp.notify_approval.{request_id[:8]}",
            )
            self._notify_tasks.add(notify_task)
            notify_task.add_done_callback(self._on_notify_task_done)

        try:
            decision, chosen_option_id = await waiter
        except asyncio.CancelledError:
            return {"outcome": {"outcome": "cancelled"}}
        finally:
            self.waiters.pop(request_id, None)
            session.pending_permission_ids.discard(request_id)
            agent.tracker.remove_pending_permission(request_id)
            agent._pulse_prompt_activity(scope_key)

        if self._is_stale(session_id, scope_key, captured_turn_token):
            return {"outcome": {"outcome": "cancelled"}}

        if chosen_option_id:
            return {"outcome": {"outcome": "selected", "optionId": chosen_option_id}}
        response, _matched_kind = select_permission_option(options, decision)
        return response

    def resolve(
        self,
        request_id: str,
        decision: PermissionDecision,
        *,
        option_id: str = "",
    ) -> Dict[str, Any]:
        """响应一条挂起的 ACP 工具权限请求（保留原始 optionId 且严格校验其 kind 与 decision 一致）。"""
        entry = self.waiters.get(request_id)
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
        agent = self._agent
        agent.tracker.remove_pending_permission(request_id)
        session = agent._sessions.get(scope_key)
        if session is not None:
            session.pending_permission_ids.discard(request_id)
            if not agent.tracker.has_pending_permissions(scope_key):
                session.approval_notified = False
        agent._pulse_prompt_activity(scope_key)
        return {
            "resolved": True,
            "request_id": request_id,
            "decision": decision,
            "option_id": option_id,
            "scope_key": scope_key,
            "chat_id": agent.chat_id_for_scope(scope_key),
        }

    def cancel_scope(self, scope_key: str) -> None:
        agent = self._agent
        for req_id, (req_scope, future, _options) in list(self.waiters.items()):
            if req_scope != scope_key:
                continue
            self.waiters.pop(req_id, None)
            if not future.done():
                future.cancel()
        session = agent._sessions.get(scope_key)
        if session is not None:
            session.pending_permission_ids.clear()
        agent.tracker.clear_scope_permissions(scope_key)
        agent._pulse_prompt_activity(scope_key)

    def cancel_all(self) -> None:
        agent = self._agent
        affected_scopes: Set[str] = set()
        for req_id, (req_scope, future, _options) in list(self.waiters.items()):
            affected_scopes.add(req_scope)
            self.waiters.pop(req_id, None)
            if not future.done():
                future.cancel()
            agent.tracker.remove_pending_permission(req_id)
        for req_scope in affected_scopes:
            session = agent._sessions.get(req_scope)
            if session is not None:
                session.pending_permission_ids.clear()
            agent._pulse_prompt_activity(req_scope)

    def _on_notify_task_done(self, task: asyncio.Task[None]) -> None:
        self._notify_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("IM 审批通知后台任务异常: %s", exc, exc_info=exc)

    async def close(self) -> None:
        """取消挂起审批并等待托管中的 IM 审批通知后台任务收尾。"""
        self.cancel_all()
        tasks = list(self._notify_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._notify_tasks.clear()
