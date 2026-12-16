"""按真实聊天流持久化 ACP 会话身份及已同步内容。"""

from collections import Counter, OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Tuple
from weakref import WeakValueDictionary

import asyncio
import hashlib
import json

from src.common.async_work import run_sync_work
from src.common.json_storage import read_json, write_json
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.llm_models.payload_content.context_item import ContextItem, SystemMessageItem
from src.llm_models.payload_content.context_snapshot import serialize_context_item_snapshot

logger = get_logger("agent.planner_state")

_MAX_SEEN_KEYS = 4096
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_active: Dict[str, asyncio.Task[Any]] = {}


def _bound_seen(seen: Dict[str, int]) -> OrderedDict[str, int]:
    ordered = OrderedDict(seen)
    while len(ordered) > _MAX_SEEN_KEYS:
        ordered.popitem(last=False)
    return ordered


class PlannerState:
    def __init__(self, session_id: str) -> None:
        # 哈希仅作安全文件名；归属仍使用调用方传入的真实聊天流 ID。
        name = hashlib.sha256(session_id.encode()).hexdigest()
        self.path = get_instance_root() / "data/agent/planner" / f"{name}.json"
        self.session_id = session_id
        self.lock = _locks.setdefault(str(self.path), asyncio.Lock())
        self.data: Dict[str, Any] = {}

    async def load(self) -> None:
        def read() -> Dict[str, Any]:
            return (
                read_json(self.path)
                if self.path.exists()
                else {
                    "chat_id": self.session_id,
                    "seen": {},
                    "policy": "",
                    "pending": None,
                }
            )

        self.data = await run_sync_work(read)
        if self.data["chat_id"] != self.session_id:
            raise ValueError("外接会话归属不匹配")
        seen = self.data.get("seen")
        if isinstance(seen, dict):
            self.data["seen"] = _bound_seen(seen)

    async def save(self) -> None:
        def write() -> None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json(self.path, self.data)

        # 取消时必须等原子提交结束，才能释放同一聊天的锁。
        await run_sync_work(write)

    def bind(self) -> None:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("外接 Planner 状态必须在任务中绑定")
        _active[str(self.path)] = task

    def unbind(self) -> None:
        _active.pop(str(self.path), None)


def _content_key(item: ContextItem, include_history_id: bool) -> str:
    payload = serialize_context_item_snapshot(item)
    del payload["meta"]
    if include_history_id:
        payload["history_id"] = item.meta.item_id
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def content_keys(items: Sequence[ContextItem], history_item_ids: Sequence[str] = ()) -> List[str]:
    stable_ids = set(history_item_ids)
    return [_content_key(item, item.meta.item_id in stable_ids) for item in items]


def select_delta(
    items: Sequence[ContextItem],
    seen: Dict[str, int],
    previous_system: Sequence[str] = (),
    history_item_ids: Sequence[str] = (),
    previous_transient: Optional[Dict[str, int]] = None,
) -> Tuple[List[ContextItem], Dict[str, int], List[str], Dict[str, int]]:
    """保留相同内容在同一上下文中的出现次数，不按集合误吞重复消息。"""
    counts: Counter[str] = Counter()
    updated = _bound_seen(seen)
    delta = []
    stable_ids = set(history_item_ids)
    keys: List[str] = []
    system_keys: List[str] = []
    transient_counts: Dict[str, int] = {}
    for item in items:
        is_history = item.meta.item_id in stable_ids
        key = _content_key(item, is_history)
        keys.append(key)
        if isinstance(item, SystemMessageItem):
            system_keys.append(key)
        if not is_history:
            transient_counts[key] = transient_counts.get(key, 0) + 1
    system_changed = system_keys != list(previous_system)
    for item, key in zip(items, keys, strict=True):
        counts[key] += 1
        known = seen if item.meta.item_id in stable_ids or previous_transient is None else previous_transient
        if counts[key] > known.get(key, 0) or (system_changed and isinstance(item, SystemMessageItem)):
            delta.append(item)
        updated[key] = max(counts[key], updated.get(key, 0))
        updated.move_to_end(key)
    while len(updated) > _MAX_SEEN_KEYS:
        updated.popitem(last=False)
    return delta, updated, system_keys, transient_counts


async def reset_planner_session(session_id: str) -> None:
    state = PlannerState(session_id)
    task = _active.get(str(state.path))
    if task is not None and task is not asyncio.current_task():
        task.cancel()
        current = asyncio.current_task()
        cancelling_before = current.cancelling() if current is not None else 0
        try:
            await task
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancelling_before:
                raise
        except Exception:
            logger.warning("重置外接 Planner 会话时在途任务异常结束，继续清理状态文件", exc_info=True)
    async with state.lock:
        # 保留外部历史供人工查看；解除绑定后下一次输入建立新的空会话。
        await run_sync_work(state.path.unlink, missing_ok=True)
