"""ACP 工具安全证据追踪、权限审批请求处理、写锁守卫与 WebUI 审批应答。"""

from collections import OrderedDict
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from uuid import uuid4

import asyncio

from src.common.logger import get_logger

from .acp_helpers import format_permission_detail
from .policy import (
    MUTATION_TOOL_KINDS,
    READ_TOOL_KINDS,
    ChangedPaths,
    PermissionDecision,
    auto_allow_decision,
    extract_changed_paths,
    has_exec_evidence,
    has_write_or_exec_evidence,
    merge_changed_paths,
    pick_permission_option,
    resolve_tool_kind,
    select_permission_option,
)

if TYPE_CHECKING:
    from .acp_helpers import _AcpAgentTypingBase as _MixinBase
else:
    _MixinBase = object

logger = get_logger("agent.acp")

_MAX_SECURITY_EVIDENCE_IDS = 8192


class _AcpPermissionMixin(_MixinBase):
    """封装 ACP 工具调用安全证据追踪、权限策略判定、写锁复核与 WebUI 人工审批流程。"""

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

        eval_policy = self._evaluate_permission_policy_fn()
        disposition, within_ws = await asyncio.to_thread(
            eval_policy,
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
            detail=format_permission_detail(enriched_call, params),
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

            async def _notify_im_approval_pending(
                target_chat: str, op_title: str, req_id: str, req_scope: str, req_turn_token: str
            ) -> None:
                try:
                    from .messaging import report_approval_pending

                    await report_approval_pending(
                        self.service,
                        target_chat,
                        op_title,
                        request_id=req_id,
                        scope_key=req_scope,
                        turn_token=req_turn_token,
                    )
                except Exception:
                    logger.debug("发送 IM 待审批提示失败: chat=%s", target_chat, exc_info=True)

            asyncio.create_task(
                _notify_im_approval_pending(reply_chat_id, title, request_id, scope_key, captured_turn_token),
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
