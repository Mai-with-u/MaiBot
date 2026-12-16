"""外接 Agent 的完整执行记录；图片单独保存。"""

from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from uuid import uuid4

import asyncio
import base64
import hashlib
import json
import os
import threading

from src.common.async_work import run_sync_work
from src.common.atomic_file import write_bytes_atomic
from src.common.logger import get_logger
from src.llm_models.payload_content.context_item import ContextItem
from src.llm_models.payload_content.context_snapshot import (
    deserialize_context_item_snapshot,
    serialize_context_item_snapshot,
)

logger = get_logger("agent.history")


class AgentHistory:
    MAX_IN_MEMORY_RECORDS = 1000
    MAX_PENDING_STREAMS = 32
    STREAM_FLUSH_DELAY = 0.5

    def __init__(self, root: Path) -> None:
        self.root = root
        self.records: List[Dict[str, Any]] = []
        self._record_ids: Set[str] = set()
        self._base_index: int = 0
        self._generation: str = uuid4().hex
        self._state_lock = threading.Lock()
        self._write_lock = asyncio.Lock()
        self._pending: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._flush_task: Optional[asyncio.Task[None]] = None
        self._flush_error: Optional[BaseException] = None

    @property
    def generation(self) -> str:
        with self._state_lock:
            return self._generation

    @property
    def base_index(self) -> int:
        with self._state_lock:
            return self._base_index

    @property
    def next_index(self) -> int:
        with self._state_lock:
            return self._base_index + len(self.records)

    def load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / "rollout.jsonl"
        lines = self._tail_lines(path, self.MAX_IN_MEMORY_RECORDS) if path.exists() else []
        loaded = [json.loads(line) for line in lines]
        with self._state_lock:
            self.records = loaded
            self._record_ids = {record["id"] for record in loaded}
            self._base_index = 0
            self._generation = uuid4().hex

    @staticmethod
    def _tail_lines(path: Path, limit: int) -> List[str]:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            if position == 0:
                return []
            chunks: List[bytes] = []
            newlines = 0
            while position > 0 and newlines <= limit:
                step = min(65536, position)
                position -= step
                handle.seek(position)
                chunk = handle.read(step)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
            data = b"".join(reversed(chunks))
        if position > 0:
            data = data.split(b"\n", 1)[1]
        lines = [line.decode("utf-8") for line in data.splitlines() if line]
        return lines[-limit:]

    def pack(self, items: Sequence[ContextItem]) -> List[Dict[str, Any]]:
        snapshots = [serialize_context_item_snapshot(item) for item in items]
        for raw in snapshots:
            for part in raw.get("parts", []):
                if part["type"] == "image":
                    data = base64.b64decode(part.pop("image_base64"), validate=True)
                    filename = hashlib.sha256(data).hexdigest() + "." + part["image_format"]
                    folder = self.root / "images"
                    folder.mkdir(parents=True, exist_ok=True)
                    write_bytes_atomic(folder / filename, data)
                    part["image_file"] = filename
        return snapshots

    def unpack(self, snapshots: Sequence[Dict[str, Any]]) -> List[ContextItem]:
        restored = deepcopy(snapshots)
        for raw in restored:
            for part in raw.get("parts", []):
                if part["type"] == "image":
                    filename = part.pop("image_file")
                    part["image_base64"] = base64.b64encode((self.root / "images" / filename).read_bytes()).decode()
        return [deserialize_context_item_snapshot(raw) for raw in restored]

    async def append(self, record: Dict[str, Any], *, stream_key: Optional[str] = None) -> None:
        # ACP 通知与输入消费可能同时提交；取消必须等落盘完成后才释放提交锁。
        async with self._write_lock:
            if stream_key is None:
                target_scope = record.get("scope_key")
                if isinstance(target_scope, str) and target_scope:
                    keys_to_flush = [
                        key
                        for key, pending_rec in list(self._pending.items())
                        if pending_rec.get("scope_key") == target_scope or not pending_rec.get("scope_key")
                    ]
                else:
                    keys_to_flush = list(self._pending.keys())
                for key in keys_to_flush:
                    await self._flush_key_locked(key)
                await run_sync_work(self._append, record)
                return
            if stream_key not in self._pending and len(self._pending) >= self.MAX_PENDING_STREAMS:
                oldest_key = next(iter(self._pending))
                await self._flush_key_locked(oldest_key)
            self._buffer_stream(stream_key, record)
            self._ensure_flush_task()

    async def flush(self) -> None:
        async with self._write_lock:
            while self._flush_task is not None:
                task = self._flush_task
                self._flush_task = None
                if not task.done():
                    task.cancel()
                current = asyncio.current_task()
                cancelling_before = current.cancelling() if current is not None else 0
                try:
                    await task
                except asyncio.CancelledError:
                    if current is not None and current.cancelling() > cancelling_before:
                        raise
                except BaseException as exc:
                    if self._flush_error is exc:
                        self._flush_error = None
                    raise
            if self._flush_error is not None:
                err = self._flush_error
                self._flush_error = None
                raise err
            await self._flush_pending_locked()

    def _ensure_flush_task(self) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            return
        task = asyncio.create_task(self._flush_after_delay(), name="agent.history.flush")
        self._flush_task = task
        task.add_done_callback(self._on_flush_task_done)

    def _on_flush_task_done(self, task: asyncio.Task[None]) -> None:
        if self._flush_task is task:
            self._flush_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._flush_error = exc
            logger.error("AgentHistory 后台延迟落盘失败: %s", exc, exc_info=exc)

    async def _flush_after_delay(self) -> None:
        await asyncio.sleep(self.STREAM_FLUSH_DELAY)
        async with self._write_lock:
            await self._flush_pending_locked()

    async def _flush_pending_locked(self) -> None:
        for key in list(self._pending.keys()):
            await self._flush_key_locked(key)
        self._flush_error = None

    async def _flush_key_locked(self, stream_key: str) -> None:
        record = self._pending.get(stream_key)
        if record is None:
            return
        try:
            await run_sync_work(self._append, record)
        finally:
            with self._state_lock:
                already_committed = record["id"] in self._record_ids
            if already_committed and self._pending.get(stream_key) is record:
                self._pending.pop(stream_key, None)

    def _buffer_stream(self, stream_key: str, record: Dict[str, Any]) -> None:
        existing = self._pending.get(stream_key)
        if existing is None:
            self._pending[stream_key] = record
            return
        self._merge_record(existing, record)
        self._pending.move_to_end(stream_key)

    @staticmethod
    def _merge_record(target: Dict[str, Any], incoming: Dict[str, Any]) -> None:
        left_items = target.get("items") or []
        right_items = incoming.get("items") or []
        if len(left_items) != 1 or len(right_items) != 1:
            left_items.extend(right_items)
            target["items"] = left_items
            return
        left, right = left_items[0], right_items[0]
        if left.get("item_type") != right.get("item_type"):
            left_items.append(right)
            return
        left_text = left.get("text_parts")
        right_text = right.get("text_parts")
        if isinstance(left_text, list) and isinstance(right_text, list) and len(left_text) == len(right_text) == 1:
            left_text[0] += right_text[0]
            return
        left_parts = left.get("parts")
        right_parts = right.get("parts")
        if (
            isinstance(left_parts, list)
            and isinstance(right_parts, list)
            and len(left_parts) == len(right_parts) == 1
            and left_parts[0].get("type") == "text"
            and right_parts[0].get("type") == "text"
        ):
            left_parts[0]["text"] += right_parts[0]["text"]
            return
        left_items.append(right)

    def _append(self, record: Dict[str, Any]) -> None:
        # pending 写入与 rollout 提交之间即使进程中断，也不会重复提交同一回合。
        with self._state_lock:
            if record["id"] in self._record_ids:
                return
        with (self.root / "rollout.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps(record, ensure_ascii=False) + "\n")
            output.flush()
        with self._state_lock:
            if record["id"] in self._record_ids:
                return
            self.records.append(record)
            self._record_ids.add(record["id"])
            overflow = len(self.records) - self.MAX_IN_MEMORY_RECORDS
            if overflow > 0:
                dropped = self.records[:overflow]
                del self.records[:overflow]
                self._base_index += overflow
                for old in dropped:
                    self._record_ids.discard(old["id"])

    @staticmethod
    def _format_records(records: Sequence[Dict[str, Any]], start_index: int) -> List[Dict[str, Any]]:
        output: List[Dict[str, Any]] = []
        for idx, record in enumerate(records, start=start_index):
            event: Dict[str, Any] = {
                "index": idx,
                "id": record["id"],
                "time": record["time"],
                "kind": record["kind"],
                "items": [
                    {
                        **{key: value for key, value in item.items() if key != "meta"},
                        "logical_turn_id": item["meta"]["logical_turn_id"],
                    }
                    for item in record["items"]
                ],
            }
            if "scope_key" in record:
                event["scope_key"] = record["scope_key"]
            chat_id = record.get("chat_id") or record.get("reply_to")
            if isinstance(chat_id, str) and chat_id:
                event["chat_id"] = chat_id
            output.append(event)
        return output

    def snapshot_events(
        self,
        after: int = 0,
        *,
        client_generation: str = "",
    ) -> Tuple[List[Dict[str, Any]], int, int, bool, str]:
        """在同一锁快照下原子返回增量事件、边界游标与代次，避免并发追加或重载导致漏事件。"""
        with self._state_lock:
            base_idx = self._base_index
            next_idx = base_idx + len(self.records)
            gen = self._generation
            generation_mismatch = bool(client_generation and client_generation != gen)
            history_reset = generation_mismatch or after > next_idx or (after > 0 and after < base_idx)
            effective_after = 0 if history_reset else after
            start_offset = max(0, effective_after - base_idx)
            sliced = list(self.records[start_offset:])
            start_index = base_idx + start_offset
        return self._format_records(sliced, start_index), base_idx, next_idx, history_reset, gen

    def events(self, after: int = 0) -> List[Dict[str, Any]]:
        with self._state_lock:
            base_idx = self._base_index
            start_offset = max(0, after - base_idx)
            sliced = list(self.records[start_offset:])
            start_index = base_idx + start_offset
        return self._format_records(sliced, start_index)
