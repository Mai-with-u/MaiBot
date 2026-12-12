"""独立于桌宠窗口的单次日程调度，向真实聊天流投递内部任务。"""

from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, TypeVar
from weakref import WeakValueDictionary

import asyncio
import json

from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.prompt_i18n import load_prompt

from .repository import ScheduleRepository, schedules_directory

logger = get_logger("schedule")
T = TypeVar("T")
# 限制一轮内同时唤醒的聊天数，写盘操作仍由唯一写入方串行执行。
MAX_DISPATCH_SESSIONS = 8


class ScheduleService:
    def __init__(self, path: Optional[Path] = None, legacy_path: Optional[Path] = None) -> None:
        self._path = path
        self._legacy_path = legacy_path
        self._store: Optional[ScheduleRepository] = None
        self._lock = asyncio.Lock()
        self._item_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._worker: Optional[asyncio.Task[None]] = None
        self._operations: Set[asyncio.Task[Any]] = set()
        # 回执已执行但写盘失败时按会话暂存；下轮先补回执，再投递同批尚未开始的后续项。
        self._pending_receipts: Dict[str, List[Dict[str, Any]]] = {}
        self._pending_dispatches: Dict[str, List[Dict[str, Any]]] = {}

    async def start(self) -> None:
        async with self._lock:
            if self._store is None:
                path = self._path if self._path is not None else schedules_directory()
                legacy_path = self._legacy_path
                if self._path is None and legacy_path is None:
                    legacy_path = get_instance_root() / "data/plugins/sengokucola.desktop-pet/todos.json"
                self._store = await asyncio.to_thread(ScheduleRepository, path, legacy_path)
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._run(), name="chat-schedules")

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        # 文件提交不可取消，关机前等待唯一写入方完成提交。
        await asyncio.gather(*self._operations, return_exceptions=True)

    @property
    def _repository(self) -> ScheduleRepository:
        if self._store is None:
            raise RuntimeError("日程服务尚未启动")
        return self._store

    def _execute(self, command: Dict[str, Any], session_id: Optional[str]) -> Dict[str, Any]:
        if session_id is not None:
            from src.desktop_pet.chat_tools import is_owner_chat

            actions = {"add", "list", "update", "cancel", "complete", "claim_due"}
            if is_owner_chat(session_id):
                actions.update({"delete", "claim_condition", "finish"})
            if command["action"] not in actions:
                raise ValueError("不支持的日程操作")
        return self._repository.execute(command, session_id)

    def _item_lock(self, todo_id: str) -> asyncio.Lock:
        return self._item_locks.setdefault(todo_id, asyncio.Lock())

    async def _commit(self, work: Callable[[], T], todo_id: Optional[str] = None) -> T:
        async def commit() -> T:
            async with self._item_lock(todo_id) if todo_id is not None else nullcontext():
                async with self._lock:
                    return await asyncio.to_thread(work)

        operation = asyncio.create_task(commit())
        self._operations.add(operation)

        def finished(task: asyncio.Task[Any]) -> None:
            self._operations.discard(task)
            if not task.cancelled():
                task.exception()

        operation.add_done_callback(finished)
        return await asyncio.shield(operation)

    async def command(self, command: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        result = await self._commit(partial(self._execute, command, session_id), command.get("todo_id"))
        if command["action"] not in {"list", "image", "claim_due"}:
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
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("日程调度检查失败")
            await asyncio.sleep(1)

    async def tick(self) -> None:
        from src.desktop_pet.service import desktop_pet_service

        # 用户桌面提醒离线时保留 pending；Bot 日程始终可投递。
        kind = None if desktop_pet_service.status()["ready"] else "bot"
        async with self._lock:
            due = await asyncio.to_thread(self._repository.due_sessions, kind)
        sessions = set(due) | self._pending_receipts.keys() | self._pending_dispatches.keys()
        if not sessions:
            return
        # 各会话独立领取、投递和确认。失败留给本轮汇总，不影响其他会话。
        pending = iter(sorted(sessions))
        failures: List[Exception] = []

        async def worker() -> None:
            for session_id in pending:
                try:
                    await self._tick_session(session_id, kind)
                except Exception as exc:
                    exc.add_note(f"日程调度失败: session={session_id}")
                    failures.append(exc)

        await asyncio.gather(*(worker() for _ in range(min(len(sessions), MAX_DISPATCH_SESSIONS))))
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("多个会话的日程调度失败", failures)

    async def _tick_session(self, session_id: str, kind: Optional[str]) -> None:
        pending = self._pending_receipts.get(session_id, [])
        while pending:
            await self._write_receipt(session_id, pending[0])
            pending.pop(0)
        self._pending_receipts.pop(session_id, None)

        # 领取成功后再移出上轮队列，写入失败不会遗失已领取的事项。
        claimed = await self.command({"action": "claim_due", "kind": kind}, session_id=session_id)
        queue = self._pending_dispatches.pop(session_id, [])
        queue.extend(claimed["items"])
        for idx, item in enumerate(queue):
            try:
                await self.deliver(item)
            except asyncio.CancelledError:
                # 取消可能发生于领取后，恢复 pending 由下一次启动重新投递。
                raise
            except Exception:
                logger.exception("日程投递或确认失败: session=%s id=%s", session_id, item["id"])
                if session_id in self._pending_receipts:
                    remaining = queue[idx + 1 :]
                    if remaining:
                        self._pending_dispatches[session_id] = remaining
                    break

    async def deliver(self, item: Dict[str, Any]) -> None:
        """定时和条件日程共用投递结果，失败即使没有异常文本也须记为失败。"""
        receipt = {"todo_id": item["id"], "revision": item["revision"], "error": "", "failed": False}
        try:
            await self.dispatch(item)
        except Exception as exc:
            receipt.update(failed=True, error=str(exc).strip() or type(exc).__name__)
            await self._finish(item["session_id"], receipt)
            raise
        await self._finish(item["session_id"], receipt)

    async def _finish(self, session_id: str, receipt: Dict[str, Any]) -> None:
        try:
            await self._write_receipt(session_id, receipt)
        except Exception:
            self._pending_receipts.setdefault(session_id, []).append(receipt)
            logger.warning("日程回执将于下轮补写: session=%s id=%s", session_id, receipt["todo_id"], exc_info=True)
            raise

    async def _write_receipt(self, session_id: str, receipt: Dict[str, Any]) -> None:
        saved = await self._commit(partial(self._repository.finish_dispatch, session_id, receipt), receipt["todo_id"])
        if saved:
            self._refresh_desktop()
        else:
            logger.info("日程已删除或版本已失效，结束确认: session=%s id=%s", session_id, receipt["todo_id"])

    async def dispatch(self, item: Dict[str, Any]) -> None:
        from src.chat.heart_flow.heartflow_manager import heartflow_manager
        from src.chat.message_receive.chat_manager import chat_manager
        from src.desktop_pet.service import desktop_pet_service

        # 只串行化同一事项的编辑、取消、完成和投递。等待桌宠或聊天流时允许其他事项读写。
        async with self._item_lock(item["id"]):
            snapshot = await self.command({"action": "list"}, session_id=item["session_id"])
            if not any(
                entry["id"] == item["id"] and entry["revision"] == item["revision"] and entry["status"] == "dispatching"
                for entry in snapshot["items"]
            ):
                raise ValueError("待办已修改或删除，本次触发取消")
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
            payload = json.dumps(
                {key: item[key] for key in ("id", "text", "due_at", "trigger_people")}, ensure_ascii=False
            )
            text = await asyncio.to_thread(load_prompt, "schedule_due", schedule=payload)
            runtime.enqueue_internal_task(source_kind="schedule", text=text.strip(), reason="日程到期")
            logger.info("日程已投递: id=%s session=%s", item["id"], item["session_name"])


schedule_service = ScheduleService()
