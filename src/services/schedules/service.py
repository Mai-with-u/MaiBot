"""独立于桌宠窗口的单次日程调度，向真实聊天流投递内部任务。"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import asyncio
import json

from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.prompt_i18n import load_prompt

from .repository import ScheduleRepository, schedules_directory

logger = get_logger("schedule")


class ScheduleService:
    def __init__(self, path: Optional[Path] = None, legacy_path: Optional[Path] = None) -> None:
        self._path = path
        self._legacy_path = legacy_path
        self._store: Optional[ScheduleRepository] = None
        self._lock = asyncio.Lock()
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

    def _execute(self, command: Dict[str, Any], session_id: Optional[str]) -> Dict[str, Any]:
        store = self._store
        if store is None:
            raise RuntimeError("日程服务尚未启动")
        if session_id is not None:
            from src.desktop_pet.chat_tools import is_owner_chat

            actions = {"add", "list", "update", "cancel", "complete", "claim_due"}
            if is_owner_chat(session_id):
                actions.update({"delete", "claim_condition", "finish"})
            if command["action"] not in actions:
                raise ValueError("不支持的日程操作")
        return store.execute(command, session_id)

    async def command(self, command: Dict[str, Any], *, session_id: Optional[str] = None) -> Dict[str, Any]:
        async def commit() -> Dict[str, Any]:
            async with self._lock:
                return await asyncio.to_thread(self._execute, command, session_id)

        operation = asyncio.create_task(commit())
        self._operations.add(operation)

        def finished(task: asyncio.Task[Any]) -> None:
            self._operations.discard(task)
            if not task.cancelled():
                task.exception()

        operation.add_done_callback(finished)
        result = await asyncio.shield(operation)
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
        command: Dict[str, Any] = {"action": "claim_due"}
        if not desktop_pet_service.status()["ready"]:
            command["kind"] = "bot"
        snapshot = await self.command({"action": "list"})
        session_ids = sorted(
            {item["session_id"] for item in snapshot["items"]}
            | set(self._pending_receipts)
            | set(self._pending_dispatches)
        )
        # 每个会话领取后立即投递，后续文件写入失败不会遗留前一个会话的已领取任务。
        for session_id in session_ids:
            if not await self._flush_pending_receipts(session_id):
                continue
            queue = self._pending_dispatches.pop(session_id, [])
            try:
                claimed = await self.command(command, session_id=session_id)
            except Exception:
                if queue:
                    self._pending_dispatches[session_id] = queue
                raise
            queue.extend(claimed["items"])
            for idx, item in enumerate(queue):
                try:
                    await self.dispatch(item)
                except asyncio.CancelledError:
                    # 取消可能发生于领取后，恢复 pending 由下一次启动重新投递。
                    raise
                except Exception as exc:
                    logger.exception("日程 %s 触发失败", item["id"])
                    error_message = str(exc).strip() or type(exc).__name__
                    receipt = {
                        "todo_id": item["id"],
                        "revision": item["revision"],
                        "error": error_message,
                        "failed": True,
                    }
                else:
                    receipt = {"todo_id": item["id"], "revision": item["revision"], "error": "", "failed": False}
                try:
                    await self.command({"action": "finish", **receipt})
                except Exception:
                    self._pending_receipts.setdefault(session_id, []).append(receipt)
                    remaining = queue[idx + 1 :]
                    if remaining:
                        self._pending_dispatches[session_id] = remaining
                    logger.warning("日程 %s 回执写入失败，将在后续轮次补写", item["id"], exc_info=True)
                    break

    async def _flush_pending_receipts(self, session_id: str) -> bool:
        """补写已投递但回执落盘失败的事项。再次 OSError 时保留队列并返回 False。"""
        pending = self._pending_receipts.get(session_id, [])
        while pending:
            try:
                await self.command({"action": "finish", **pending[0]})
            except OSError:
                return False
            pending.pop(0)
        self._pending_receipts.pop(session_id, None)
        return True

    async def dispatch(self, item: Dict[str, Any]) -> None:
        from src.chat.heart_flow.heartflow_manager import heartflow_manager
        from src.chat.message_receive.chat_manager import chat_manager
        from src.desktop_pet.service import desktop_pet_service

        # 编辑、取消、完成和投递按同一把锁排序，旧版本不能覆盖新计划。
        async with self._lock:
            snapshot = await asyncio.to_thread(self._execute, {"action": "list"}, item["session_id"])
            if not any(
                entry["id"] == item["id"] and entry["revision"] == item["revision"] and entry["status"] == "dispatching"
                for entry in snapshot["items"]
            ):
                return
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
