"""Focus 共享组的配置解析与运行时归属。"""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Dict, Optional

import asyncio
import json

from src.chat.message_receive.chat_manager import chat_manager
from src.common.utils.utils_config import ChatConfigUtils
from src.maisaka.scenes.factory import get_scene
from src.config.config import config_manager, global_config
from src.maisaka.context.messages import SessionBackedMessage

if TYPE_CHECKING:
    from src.maisaka.runtime import MaisakaHeartFlowChatting
    from .group_runtime import FocusGroupRuntime


class FocusModeManager:
    """同一 bot 循环内维护每个共享组唯一的 Planner。"""

    def __init__(self) -> None:
        self.groups: Dict[str, FocusGroupRuntime] = {}
        self._lock: Optional[asyncio.Lock] = None
        self._owner_loop: Optional[asyncio.AbstractEventLoop] = None
        self._reload_registered = False

    def bind_loop(self) -> None:
        """配置可从 WebUI 循环重载，运行时变更必须投递回 bot 所属循环。"""
        loop = asyncio.get_running_loop()
        if self._owner_loop is not loop:
            if self.groups:
                raise RuntimeError("Focus 共享组不能跨事件循环修改")
            self._owner_loop = loop
            self._lock = None
        if not self._reload_registered:
            config_manager.register_reload_callback(self.reconcile_all, sections=("experimental", "chat.reply_timing"))
            self._reload_registered = True

    async def reconcile_all(self) -> None:
        if self._owner_loop is None or not self._owner_loop.is_running():
            return
        if asyncio.get_running_loop() is not self._owner_loop:
            future = asyncio.run_coroutine_threadsafe(self._reconcile_all_on_owner(), self._owner_loop)
            await asyncio.wrap_future(future)
            return
        await self._reconcile_all_on_owner()

    async def _reconcile_all_on_owner(self) -> None:
        from src.chat.heart_flow.heartflow_manager import heartflow_manager

        for runtime in list(heartflow_manager.heartflow_chat_list.values()):
            await self.reconcile(runtime)

    def is_enabled_for_session(self, session_id: str, *, is_group_chat: Optional[bool] = None) -> bool:
        if not session_id:
            return False
        if is_group_chat is None:
            session = chat_manager.get_session_by_session_id(session_id)
            if session is None:
                return False
            is_group_chat = session.is_group_session
        if not global_config.experimental.focus_mode:
            return False
        if not get_scene(is_group_chat).allows_focus(session_id):
            return False
        targets = global_config.experimental.focus_chat_whitelist
        if targets and not any(
            ChatConfigUtils.target_matches_session(target, session_id, is_group_chat) for target in targets
        ):
            return False
        return self.get_focus_scope_key(session_id) is not None

    def get_focus_scope_key(self, session_id: str) -> Optional[str]:
        """只解析显式共享组；组身份基于规则内容，不因列表排序而改变，不作为业务 session_id。"""
        session = chat_manager.get_session_by_session_id(session_id)
        if session is None:
            raise ValueError(f"Focus 聊天流不存在：{session_id}")
        groups = global_config.experimental.focus_groups
        for group in groups:
            if any(
                ChatConfigUtils.target_matches_session(target, session_id, session.is_group_session)
                for target in group.targets
            ):
                rules = [target.model_dump(mode="json") for target in group.targets]
                canonical = json.dumps(sorted(rules, key=lambda rule: json.dumps(rule, sort_keys=True)), sort_keys=True)
                return "group:" + sha256(canonical.encode()).hexdigest()[:24]
        return None

    async def attach(self, runtime: MaisakaHeartFlowChatting) -> "FocusGroupRuntime":
        from .group_runtime import FocusGroupRuntime

        self.bind_loop()
        if self._lock is None:
            self._lock = asyncio.Lock()
        created = False
        async with self._lock:
            scope = self.get_focus_scope_key(runtime.session_id)
            if scope is None:
                raise ValueError(f"聊天流未匹配 Focus 共享组：{runtime.session_id}")
            group = self.groups.get(scope)
            restored_session_ids: set[str] = set()
            if group is None:
                group = FocusGroupRuntime(scope)
                group._hydrating = True
                restored_session_ids = await group.restore()
                self.groups[scope] = group
                created = True
            group.add_member(runtime)
            runtime._focus_group = group
        await group.publish_monitor_session()
        if created:
            try:
                # 新版检查点里的其他真实会话按需恢复服务，工具可以继续指向它们，
                # 无须等这些聊天再次发消息；此处不持有组锁，避免递归注册死锁。
                from src.chat.heart_flow.heartflow_manager import ChatPausedError, heartflow_manager

                for sid in restored_session_ids:
                    if sid not in group.members:
                        session = chat_manager.get_session_by_session_id(sid)
                        if session is not None and await heartflow_manager._is_session_allowed(session):
                            try:
                                await heartflow_manager.get_or_create_heartflow_chat(sid)
                            except ChatPausedError:
                                # 暂停或禁言只是临时静默，保留共享上下文，仅清理被跳过成员遗留的等待态。
                                if group._wait_session_id == sid:
                                    group._finish_wait("发起等待的聊天已暂停或被禁言")
                        else:
                            group.entries = [entry for entry in group.entries if sid not in entry.session_ids]
            finally:
                group._hydrating = False
            group._ensure_worker()
        return group

    async def detach(self, runtime: MaisakaHeartFlowChatting, *, clear_context: bool = False) -> None:
        if runtime._focus_group is None:
            return
        if self._lock is None:
            raise RuntimeError("Focus 成员存在但共享组归属锁未初始化")
        async with self._lock:
            await self._detach_member(runtime, clear_context=clear_context)

    async def _detach_member(self, runtime: MaisakaHeartFlowChatting, *, clear_context: bool) -> None:
        group = runtime._focus_group
        if group is None:
            return
        runtime._focus_group = None
        await group.remove_member(runtime.session_id, clear_context=clear_context)
        if not group.members:
            await group.stop()
            self.groups.pop(group.scope_id, None)

    async def clear_context(self, session_id: str) -> None:
        from .context import FocusCheckpointStore

        if (
            self._owner_loop is not None
            and self._owner_loop.is_running()
            and asyncio.get_running_loop() is not self._owner_loop
        ):
            future = asyncio.run_coroutine_threadsafe(self.clear_context(session_id), self._owner_loop)
            await asyncio.wrap_future(future)
            return
        for group in list(self.groups.values()):
            runtime = group.members.get(session_id)
            if runtime is not None:
                async with runtime._message_ingest_lock:
                    await self.detach(runtime, clear_context=True)
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            for group in list(self.groups.values()):
                if session_id in group.members:
                    # 释放入站锁后该会话已重新接入共享组，跳过避免破坏有效归属。
                    continue
                if any(session_id in entry.session_ids for entry in group.entries):
                    await group.remove_member(session_id, clear_context=True)
                    if not group.members:
                        await group.stop()
                        self.groups.pop(group.scope_id, None)
            excluded = {group._store.path for group in self.groups.values()}
            await asyncio.to_thread(FocusCheckpointStore.purge_session, session_id, excluded)

    async def reconcile(self, runtime: MaisakaHeartFlowChatting) -> None:
        """在入站与配置刷新边界交接归属，避免普通循环与共享循环同时处理同一聊天。"""
        async with runtime._message_ingest_lock:
            if runtime._running:
                await self._reconcile_member(runtime)

    async def _reconcile_member(self, runtime: MaisakaHeartFlowChatting) -> None:
        enabled = self.is_enabled_for_session(runtime.session_id, is_group_chat=runtime.chat_stream.is_group_session)
        group = runtime._focus_group
        pending = []
        if group is not None and (not enabled or group.scope_id != self.get_focus_scope_key(runtime.session_id)):
            pending = await group.unprocessed_messages(runtime.session_id)
            await runtime._stop_background_subagents()
            await self.detach(runtime, clear_context=True)
            if not enabled:
                runtime._enter_stop_state()
        if enabled and runtime._focus_group is None:
            if runtime._internal_loop_task is not None:
                runtime._internal_loop_task.cancel()
                await asyncio.gather(runtime._internal_loop_task, return_exceptions=True)
                runtime._internal_loop_task = None
            runtime._end_logical_turn()
            focus_group = await self.attach(runtime)
            pending.extend(runtime.message_cache[runtime._last_processed_index :])
            existing_ids = {msg.message_id for msg in runtime._chat_history if isinstance(msg, SessionBackedMessage)}
            for message in {message.message_id: message for message in pending}.values():
                history = runtime._reasoning_engine._build_history_message(message)
                if history is not None and (
                    not isinstance(history, SessionBackedMessage) or history.message_id not in existing_ids
                ):
                    runtime._reasoning_engine._insert_chat_history_message(history)
                    if isinstance(history, SessionBackedMessage):
                        existing_ids.add(history.message_id)
                await focus_group.register_message(runtime, message, history)
            runtime._collect_pending_messages()
            runtime._clear_forced_turn_state()
        elif not enabled:
            if pending:
                pending_ids = {message.message_id for message in pending}
                runtime._chat_history = [
                    message
                    for message in runtime._chat_history
                    if not isinstance(message, SessionBackedMessage) or message.message_id not in pending_ids
                ]
                runtime._last_processed_index = len(runtime.message_cache)
                runtime.message_cache.extend(pending)
            runtime._ensure_background_tasks_running()
            if pending:
                runtime._schedule_message_turn()


focus_mode_manager = FocusModeManager()
