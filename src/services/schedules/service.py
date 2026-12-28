"""独立于桌宠窗口的日程调度，向真实聊天流投递内部任务。"""

from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any, Dict, Optional
from weakref import WeakValueDictionary

import asyncio
import json

from src.common.async_work import run_sync_work
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.prompt_i18n import load_prompt

from .recurrence import NO_REPEAT
from .repository import ScheduleRepository, schedules_directory

logger = get_logger("schedule")
# 限制一轮内同时唤醒的聊天数，每个会话只写入自己的日程文件。
MAX_DISPATCH_SESSIONS = 8


class ScheduleService:
    def __init__(self, path: Optional[Path] = None, legacy_path: Optional[Path] = None) -> None:
        self._path = path
        self._legacy_path = legacy_path
        self._store: Optional[ScheduleRepository] = None
        self._lock = asyncio.Lock()
        self._item_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._worker: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        async with self._lock:
            if self._store is None:
                path = self._path if self._path is not None else schedules_directory()
                legacy_path = self._legacy_path
                if self._path is None and legacy_path is None:
                    legacy_path = get_instance_root() / "data/plugins/sengokucola.desktop-pet/todos.json"
                self._store = await run_sync_work(ScheduleRepository, path, legacy_path)
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._run(), name="chat-schedules")

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None
        async with self._lock:
            if self._store is not None:
                await run_sync_work(self._store.flush_receipts)

    @property
    def _repository(self) -> ScheduleRepository:
        if self._store is None:
            raise RuntimeError("日程服务尚未启动")
        return self._store

    def _execute(self, command: Dict[str, Any], session_id: Optional[str]) -> Dict[str, Any]:
        if session_id is not None:
            from src.desktop_pet.chat_tools import is_owner_chat

            actions = {"add", "list", "update", "cancel", "complete"}
            if is_owner_chat(session_id):
                actions.update({"delete", "claim_condition"})
            if command["action"] not in actions:
                raise ValueError("不支持的日程操作")
        return self._repository.execute(command, session_id)

    def _item_lock(self, todo_id: str) -> asyncio.Lock:
        return self._item_locks.setdefault(todo_id, asyncio.Lock())

    async def command(self, command: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        todo_id = command.get("todo_id")
        async with self._item_lock(todo_id) if todo_id is not None else nullcontext():
            async with self._lock:
                result = await run_sync_work(self._execute, command, session_id)
        if command["action"] not in {"list", "image"}:
            self._refresh_desktop()
        return result

    @staticmethod
    def _refresh_desktop() -> None:
        from src.desktop_pet.service import desktop_pet_service

        if desktop_pet_service.status()["ready"]:
            desktop_pet_service._observe(desktop_pet_service._command({"type": "todo_refresh"}))

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("日程调度检查失败")
            await asyncio.sleep(1)

    async def tick(self) -> None:
        from src.desktop_pet.service import desktop_pet_service

        # 用户桌面提醒离线时保留 pending；Bot 日程始终可投递。
        kind = None if desktop_pet_service.status()["ready"] else "bot"
        async with self._lock:
            due, failures = await run_sync_work(self._repository.due_sessions, kind)
        # 各会话独立领取、投递和确认。失败留给本轮汇总，不影响其他会话。
        pending = iter(due)

        async def worker() -> None:
            for session_id in pending:
                store = self._repository.store(session_id)
                try:
                    items = await run_sync_work(store.claim_due, kind)
                except Exception as exc:
                    exc.add_note(f"领取日程失败: session={session_id}")
                    failures.append(exc)
                    continue
                for item in items:
                    try:
                        await self.deliver(item)
                    except OSError:
                        logger.exception("日程投递或写盘失败: session=%s id=%s", session_id, item["id"])
                    except Exception as exc:
                        exc.add_note(f"日程调度失败: session={session_id} id={item['id']}")
                        failures.append(exc)

        await asyncio.gather(*(worker() for _ in range(min(len(due), MAX_DISPATCH_SESSIONS))))
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("多个日程调度失败", failures)

    async def deliver(self, item: Dict[str, Any]) -> None:
        """定时和条件日程共用投递结果，失败即使没有异常文本也须记为失败。"""
        store = self._repository.store(item["session_id"])
        # 同一事项的投递和回执不可被编辑打断。等待桌宠或聊天流时允许其他事项读写。
        async with self._item_lock(item["id"]):
            current = await run_sync_work(store.get, item["id"])
            if current is None or current["revision"] != item["revision"] or current["status"] != "dispatching":
                if item["condition"]:
                    raise ValueError("待办已修改或删除，本次触发取消")
                logger.info("待办已修改或删除，取消投递: id=%s", item["id"])
                return
            try:
                await self.dispatch(item)
            except Exception as exc:
                await run_sync_work(store.finish, item["id"], item["revision"], str(exc).strip() or type(exc).__name__)
                self._refresh_desktop()
                if item["condition"]:
                    raise
                logger.exception("日程投递失败: session=%s id=%s", item["session_id"], item["id"])
            else:
                await run_sync_work(store.finish, item["id"], item["revision"], "")
                self._refresh_desktop()

    async def dispatch(self, item: Dict[str, Any]) -> None:
        from src.chat.heart_flow.heartflow_manager import heartflow_manager
        from src.chat.message_receive.chat_manager import chat_manager
        from src.desktop_pet.service import desktop_pet_service

        if item["kind"] == "user":
            await desktop_pet_service.control("show")
            await desktop_pet_service._command(
                {
                    "type": "reply",
                    "parts": [
                        {"kind": "text", "text": "⏰ 提醒：" + item["text"]},
                    ],
                }
            )
            return
        session = chat_manager.get_session_by_session_id(item["session_id"])
        if session is None:
            raise ValueError("日程所属聊天流已不存在")
        if not await heartflow_manager._is_session_allowed(session):
            raise PermissionError("当前策略禁止唤醒日程所属聊天流")
        runtime = await heartflow_manager.get_or_create_heartflow_chat(session.session_id)
        keys = ["id", "text", "due_at", "trigger_people"]
        prompt = "schedule_due"
        if item["repeat"] != NO_REPEAT:
            # 单次日程的指令会要求处理后变更状态，重复日程照做会把后面的提醒一起停掉。
            keys.extend(["repeat", "repeat_weekdays"])
            prompt = "schedule_due_repeat"
        payload = json.dumps({key: item[key] for key in keys}, ensure_ascii=False)
        text = await asyncio.to_thread(load_prompt, prompt, schedule=payload)
        runtime.enqueue_internal_task(source_kind="schedule", text=text.strip(), reason="日程到期")
        logger.info("日程已投递: id=%s session=%s", item["id"], item["session_name"])


schedule_service = ScheduleService()
