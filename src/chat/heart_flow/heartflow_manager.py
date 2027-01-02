from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, Optional

import asyncio
import time

from src.chat.message_receive.chat_manager import BotChatSession, chat_manager
from src.chat.replyer.replyer_manager import replyer_manager
from src.common.logger import get_logger
from src.core.bot_mute import bot_mute_manager
from src.core.chat_pause import chat_pause_state
from src.core.local_operator import LOCAL_PLATFORM_BOT_IDS
from src.maisaka.focus import focus_mode_manager
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.tool_result_store import tool_result_store
from src.platform_io.manager import get_platform_io_manager
from src.platform_io.types import RouteKey

logger = get_logger("heartflow")

HEARTFLOW_ACTIVE_RETENTION_SECONDS = 24 * 60 * 60
HEARTFLOW_MAX_ACTIVE_CHATS = 100
HARD_MAX_ACTIVE_SESSIONS = 150
HEARTFLOW_IDLE_SWEEP_INTERVAL_SECONDS = 10 * 60


class HeartflowPolicyDeniedError(PermissionError):
    """适配器名单拒绝创建聊天运行实例。"""


class ChatPausedError(PermissionError):
    """管理命令暂停了聊天回复，仍允许接收消息和执行管理命令。"""


class HeartflowManager:
    """管理 session 级别的 Maisaka 心流实例。"""

    def __init__(
        self,
        *,
        max_active_chats: int = HEARTFLOW_MAX_ACTIVE_CHATS,
        hard_max_active_sessions: int = HARD_MAX_ACTIVE_SESSIONS,
        active_retention_seconds: float = HEARTFLOW_ACTIVE_RETENTION_SECONDS,
        idle_sweep_interval_seconds: float = HEARTFLOW_IDLE_SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self.heartflow_chat_list: OrderedDict[str, MaisakaHeartFlowChatting] = OrderedDict()
        self._chat_create_locks: Dict[str, asyncio.Lock] = {}
        self._chat_lock_refs: Dict[str, int] = {}
        self._chat_last_active_at: Dict[str, float] = {}
        self._stopping = False
        self.max_active_chats = max_active_chats
        self.hard_max_active_sessions = hard_max_active_sessions
        self.active_retention_seconds = active_retention_seconds
        self.idle_sweep_interval_seconds = idle_sweep_interval_seconds
        self._idle_sweep_task: Optional[asyncio.Task[None]] = None

    @asynccontextmanager
    async def _session_lock(self, session_id: str) -> AsyncIterator[None]:
        """按会话串行化创建与淘汰，引用归零且会话不活跃时回收锁对象。"""
        lock = self._chat_create_locks.setdefault(session_id, asyncio.Lock())
        self._chat_lock_refs[session_id] = self._chat_lock_refs.get(session_id, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._chat_lock_refs.get(session_id, 1) - 1
            if remaining <= 0:
                self._chat_lock_refs.pop(session_id, None)
                if session_id not in self.heartflow_chat_list:
                    self._chat_create_locks.pop(session_id, None)
            else:
                self._chat_lock_refs[session_id] = remaining

    async def get_or_create_heartflow_chat(self, session_id: str) -> MaisakaHeartFlowChatting:
        """获取或创建指定会话对应的 Maisaka runtime。"""
        focus_mode_manager.bind_loop()
        self._ensure_running()
        self._ensure_idle_sweep_started()
        try:
            self._ensure_chat_online(session_id)
            chat = self.heartflow_chat_list.get(session_id)
            if chat is not None and not chat.stop_pending:
                self._touch_chat(session_id)
                return chat

            created_new = False
            async with self._session_lock(session_id):
                self._ensure_running()
                self._ensure_chat_online(session_id)
                if chat := self.heartflow_chat_list.get(session_id):
                    if not chat.stop_pending:
                        self._touch_chat(session_id)
                        return chat
                    # 上次清理中断的实例已关闭入站，先完成清理才能为新消息重建。
                    self.heartflow_chat_list.pop(session_id)
                    await self._stop_detached_chat(session_id, chat)
                    tool_result_store.clear_session(session_id)
                    replyer_manager.evict(session_id)
                    self._ensure_running()
                    self._ensure_chat_online(session_id)

                chat_session = chat_manager.get_session_by_session_id(session_id)
                if not chat_session:
                    raise ValueError(f"未找到 session_id={session_id} 对应的聊天流")
                if not await self._is_session_allowed(chat_session):
                    raise HeartflowPolicyDeniedError(f"适配器名单禁止创建聊天运行实例: {session_id}")
                self._ensure_running()
                self._ensure_chat_online(session_id)

                new_chat = MaisakaHeartFlowChatting(session_id=session_id)
                await new_chat.start()
                try:
                    self._ensure_running()
                    self._ensure_chat_online(session_id)
                except BaseException:
                    await self._stop_detached_chat(session_id, new_chat)
                    raise
                self.heartflow_chat_list[session_id] = new_chat
                self._touch_chat(session_id)
                created_new = True

            if created_new:
                await self._evict_over_limit_chats(protected_session_id=session_id)
            return new_chat
        except ChatPausedError:
            raise
        except HeartflowPolicyDeniedError as exc:
            logger.warning(str(exc))
            raise
        except Exception as exc:
            logger.error(f"创建心流聊天 {session_id} 失败: {exc}", exc_info=True)
            raise

    @staticmethod
    def _ensure_chat_online(session_id: str) -> None:
        from src.services.chat_migration_gate import chat_migration_gate

        if session_id in chat_migration_gate.blocked:
            raise ChatPausedError("聊天数据迁移中")
        if bot_mute_manager.is_muted(session_id):
            raise ChatPausedError(f"机器人在该群已被禁言，暂停聊天回复: {session_id}")
        session = chat_manager.get_session_by_session_id(session_id)
        if session is not None and chat_pause_state.is_paused(session_id, session.is_group_session):
            raise ChatPausedError(f"聊天回复已暂停: {session_id}")

    async def _stop_detached_chat(self, session_id: str, chat: Optional[MaisakaHeartFlowChatting]) -> None:
        """持有会话锁时停止已摘除的实例。失败时保留实例供重试，避免重建后仍有旧任务运行。"""
        previous_active = self._chat_last_active_at.pop(session_id, None)
        if chat is None:
            return
        try:
            await chat.stop()
        except BaseException:
            self.heartflow_chat_list[session_id] = chat
            if previous_active is not None:
                self._chat_last_active_at[session_id] = previous_active
            raise

    async def stop_migrating_chats(self, session_ids: set[str]) -> None:
        """仅停止迁移双方，保留其他聊天流及其任务。"""
        for session_id in session_ids:
            async with self._session_lock(session_id):
                chat = self.heartflow_chat_list.pop(session_id, None)
                await self._stop_detached_chat(session_id, chat)

    async def stop_paused_chats(self) -> None:
        """等待在途创建结束，再停止暂停会话的思考、回复和唤醒任务。"""
        candidate_ids = set(self._chat_create_locks.keys()) | set(self.heartflow_chat_list.keys())
        for session_id in candidate_ids:
            async with self._session_lock(session_id):
                chat = self.heartflow_chat_list.get(session_id)
                if chat is None or not (
                    chat_pause_state.is_paused(session_id, chat.chat_stream.is_group_session)
                    or bot_mute_manager.is_muted(session_id)
                ):
                    continue
                # 先摘除再停止，防止无锁快路径拿到正在停止的实例。
                self.heartflow_chat_list.pop(session_id, None)
                await self._stop_detached_chat(session_id, chat)

    def _ensure_running(self) -> None:
        if self._stopping:
            raise RuntimeError("心流管理器正在关停，不能创建聊天运行实例")

    async def shutdown(self) -> None:
        """关闭创建入口，等待在途创建完成，再并发停止所有会话及其工具。"""
        self._stopping = True
        await self._cancel_idle_sweep()
        for lock in list(self._chat_create_locks.values()):
            async with lock:
                pass
        chats = list(self.heartflow_chat_list.values())
        results = await asyncio.gather(*(chat.stop() for chat in chats), return_exceptions=True)
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            raise RuntimeError(f"{len(failures)} 个聊天运行实例未能停止") from failures[0]
        self.heartflow_chat_list.clear()
        self._chat_last_active_at.clear()
        self._chat_create_locks.clear()
        self._chat_lock_refs.clear()

    def _touch_chat(self, session_id: str) -> None:
        """记录会话最近活跃时间，并维护心流实例的 LRU 顺序。"""
        self._chat_last_active_at[session_id] = time.time()
        self.heartflow_chat_list.move_to_end(session_id)

    def _ensure_idle_sweep_started(self) -> None:
        if self._stopping:
            return
        task = self._idle_sweep_task
        if task is not None and not task.done():
            return
        if task is not None and not task.cancelled():
            sweep_error = task.exception()
            if sweep_error is not None:
                logger.error(
                    f"心流空闲巡检已退出: {sweep_error}",
                    exc_info=(type(sweep_error), sweep_error, sweep_error.__traceback__),
                )
        self._idle_sweep_task = asyncio.create_task(self._idle_sweep_loop())

    async def _cancel_idle_sweep(self) -> None:
        task = self._idle_sweep_task
        self._idle_sweep_task = None
        if task is None:
            return
        if task.done():
            if not task.cancelled():
                sweep_error = task.exception()
                if sweep_error is not None:
                    logger.error(
                        f"心流空闲巡检已异常退出: {sweep_error}",
                        exc_info=(type(sweep_error), sweep_error, sweep_error.__traceback__),
                    )
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error(f"停止心流空闲巡检任务时发生异常: {exc}", exc_info=True)

    async def _idle_sweep_loop(self) -> None:
        while not self._stopping:
            await asyncio.sleep(self.idle_sweep_interval_seconds)
            if self._stopping:
                return
            try:
                await self._sweep_idle_chats()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("心流空闲巡检执行失败")

    async def _sweep_idle_chats(self) -> None:
        """回收超过活跃保护期的静默会话，并继续守住硬上限。"""

        expire_before = time.time() - self.active_retention_seconds
        stale_session_ids = [
            session_id
            for session_id in list(self.heartflow_chat_list)
            if self._chat_last_active_at.get(session_id, 0.0) <= expire_before
        ]
        for session_id in stale_session_ids:
            if session_id in self.heartflow_chat_list:
                try:
                    await self._evict_chat(session_id, reason="idle_sweep")
                except Exception:
                    logger.exception(f"空闲巡检回收心流聊天失败: session_id={session_id}")
        await self._evict_over_limit_chats(protected_session_id="", isolate_errors=True)

    async def _evict_over_limit_chats(self, *, protected_session_id: str, isolate_errors: bool = False) -> None:
        """软上限只淘汰超出 24 小时保护期的会话；硬上限按 LRU 强制淘汰。"""
        skipped_ids = {protected_session_id} if protected_session_id else set()
        while len(self.heartflow_chat_list) > self.hard_max_active_sessions:
            session_id = self._oldest_session_id(skipped_ids=skipped_ids)
            if session_id is None:
                break
            try:
                await self._evict_chat(session_id, reason="hard_limit")
            except Exception:
                if not isolate_errors:
                    raise
                skipped_ids.add(session_id)
                logger.exception(f"空闲巡检强制淘汰心流聊天失败: session_id={session_id}")
        while len(self.heartflow_chat_list) > self.max_active_chats:
            session_id = self._find_evictable_session_id(skipped_ids=skipped_ids)
            if session_id is None:
                return
            try:
                await self._evict_chat(session_id, reason="cache_limit")
            except Exception:
                if not isolate_errors:
                    raise
                skipped_ids.add(session_id)
                logger.exception(f"空闲巡检淘汰超限心流聊天失败: session_id={session_id}")

    def _oldest_session_id(self, *, skipped_ids: set[str]) -> str | None:
        """返回最久未活跃、且未在本轮淘汰中跳过的会话。"""

        for session_id in self.heartflow_chat_list:
            if session_id in skipped_ids:
                continue
            return session_id
        return None

    def _find_evictable_session_id(self, *, skipped_ids: set[str]) -> str | None:
        """按 LRU 查找超过活跃保护窗口的可淘汰会话。"""
        expire_before = time.time() - self.active_retention_seconds
        for session_id in self.heartflow_chat_list:
            if session_id in skipped_ids:
                continue
            last_active_at = self._chat_last_active_at.get(session_id, 0.0)
            if last_active_at <= expire_before:
                return session_id
        return None

    async def _evict_chat(self, session_id: str, *, reason: str) -> bool:
        """在会话锁保护下停止并移除心流实例，防止与并发重建重叠或误清新建实例缓存。"""
        async with self._session_lock(session_id):
            if reason == "idle_sweep":
                last_active = self._chat_last_active_at.get(session_id, 0.0)
                if session_id in self.heartflow_chat_list and last_active > time.time() - self.active_retention_seconds:
                    return False
            chat = self.heartflow_chat_list.pop(session_id, None)
            if chat is None and reason != "clear_context_command":
                return False
            try:
                if reason in {"clear_context_command", "adapter_policy_block"}:
                    await focus_mode_manager.clear_context(session_id)
            finally:
                await self._stop_detached_chat(session_id, chat)
                tool_result_store.clear_session(session_id)
                replyer_manager.evict(session_id)
                chat_manager.evict_last_message(session_id)
                if chat is not None:
                    logger.info(f"已淘汰心流聊天 {session_id}: reason={reason}")
            return chat is not None

    async def clear_chat_history_context(self, session_id: str) -> bool:
        """停止并移除当前会话运行时，使其短期历史上下文立即失效。"""

        from src.agent.planner_state import reset_planner_session

        # 尚在启动的实例还没进入缓存，也必须等同一把会话锁。
        had_runtime = await self._evict_chat(session_id, reason="clear_context_command")
        await reset_planner_session(session_id)
        return had_runtime

    async def close_policy_blocked_chats(self) -> None:
        """策略变更后停止并注销被禁用的运行实例，取消思考和所有唤醒任务。"""
        for session_id, chat in list(self.heartflow_chat_list.items()):
            if not await self._is_session_allowed(chat.chat_stream):
                await self._evict_chat(session_id, reason="adapter_policy_block")

    async def _is_session_allowed(self, session: BotChatSession) -> bool:
        """在运行实例的创建和注销入口检查适配器名单。"""
        # 本地控制台和 WebUI 聊天室不属于外部适配器名单。
        if session.platform in LOCAL_PLATFORM_BOT_IDS or session.platform in {"internal", "webui"}:
            return True
        manager = get_platform_io_manager()
        await manager.ensure_send_pipeline_ready()
        return await manager.is_target_allowed(
            RouteKey(platform=session.platform, account_id=session.account_id, scope=session.scope),
            chat_type="group" if session.is_group_session else "private",
            target_id=(session.group_id if session.is_group_session else session.user_id) or "",
        )

    def adjust_talk_frequency(self, session_id: str, frequency: float) -> None:
        """调整指定聊天流的说话频率。"""
        chat = self.heartflow_chat_list.get(session_id)
        if chat:
            self._touch_chat(session_id)
            chat.adjust_talk_frequency(frequency)
            logger.info(f"已调整聊天 {session_id} 的说话频率为 {frequency}")
        else:
            logger.warning(f"无法调整频率，未找到 session_id={session_id} 的聊天流")


heartflow_manager = HeartflowManager()
