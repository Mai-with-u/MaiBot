"""机器人群禁言静默状态管理；独立于 chat_pause_state，支持持久化与到期自动恢复。"""

from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Dict, Literal, Mapping, Optional, Tuple, cast

import asyncio
import json
import os
import time

from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.config.config import config_manager

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage

logger = get_logger("bot_mute")

PLATFORM_EVENT_KEY = "platform_event"
EVENT_GROUP_MUTE = "group_mute"
EVENT_GROUP_UNMUTE = "group_unmute"
MuteTarget = Literal["self", "all"]
_VALID_TARGETS = frozenset({"self", "all"})
_DUPLICATE_JITTER_SECONDS = 10


def _parse_int_seconds(value: Any, *, minimum: int = 0) -> Optional[int]:
    """解析非布尔整数秒数或 Unix 时间戳。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = int(value)
        return parsed if parsed >= minimum else None
    return None


@dataclass(slots=True)
class MuteEvent:
    """适配器上报的平台无关群禁言 / 解禁事件。"""

    event_type: Literal["group_mute", "group_unmute"]
    target: MuteTarget
    group_id: str
    duration: int = 0
    lift_time: Optional[int] = None
    is_replay: bool = False


@dataclass(slots=True)
class MuteEntry:
    """单一维度的禁言状态；lift_time 为 None 表示时长未知，等待解除事件。"""

    lift_time: Optional[int] = None

    def is_expired(self, now: float) -> bool:
        return self.lift_time is not None and now >= self.lift_time


@dataclass(slots=True)
class BotMuteRecord:
    """单个群会话的禁言状态，独立跟踪自身被禁言与全体禁言。"""

    session_id: str
    targets: Dict[MuteTarget, MuteEntry] = field(default_factory=dict)

    def purge_expired(self, now: float) -> bool:
        """清理已过期的维度，有移除时返回 True。"""
        if not any(entry.is_expired(now) for entry in self.targets.values()):
            return False
        self.targets = {target: entry for target, entry in self.targets.items() if not entry.is_expired(now)}
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "targets": {
                target: {"lift_time": entry.lift_time}
                for target, entry in sorted(self.targets.items())
            },
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> Optional["BotMuteRecord"]:
        session_id = str(raw.get("session_id") or "").strip()
        raw_targets = raw.get("targets")
        if not session_id or not isinstance(raw_targets, Mapping):
            return None

        targets: Dict[MuteTarget, MuteEntry] = {}
        for raw_target, raw_entry in raw_targets.items():
            target_str = str(raw_target or "").strip()
            if target_str not in _VALID_TARGETS or not isinstance(raw_entry, Mapping):
                continue
            raw_lift = raw_entry.get("lift_time")
            if raw_lift is not None and (isinstance(raw_lift, bool) or not isinstance(raw_lift, (int, float))):
                continue
            lift_time = int(raw_lift) if raw_lift is not None and int(raw_lift) > 0 else None
            targets[cast(MuteTarget, target_str)] = MuteEntry(lift_time=lift_time)
        if not targets:
            return None
        return cls(session_id=session_id, targets=targets)


def parse_mute_event(message: "SessionMessage") -> Optional[MuteEvent]:
    """从消息附加字段解析平台无关禁言事件，不读取任何平台原生字段。"""
    message_info = message.message_info
    group_info = message_info.group_info
    if group_info is None:
        return None
    msg_group_id = str(group_info.group_id or "").strip()
    if not msg_group_id:
        return None

    additional_config = message_info.additional_config
    if not isinstance(additional_config, Mapping):
        return None
    raw_event = additional_config.get(PLATFORM_EVENT_KEY)
    if not isinstance(raw_event, Mapping):
        return None

    event_type = str(raw_event.get("type") or "").strip()
    if event_type not in (EVENT_GROUP_MUTE, EVENT_GROUP_UNMUTE):
        return None
    target = str(raw_event.get("target") or "").strip()
    if target not in _VALID_TARGETS:
        return None

    raw_group_id = raw_event.get("group_id")
    if raw_group_id is not None and str(raw_group_id).strip() != msg_group_id:
        return None

    duration = _parse_int_seconds(raw_event.get("duration"), minimum=0) or 0
    lift_time = _parse_int_seconds(raw_event.get("lift_time"), minimum=1)
    is_replay = bool(raw_event.get("is_replay", False))
    return MuteEvent(
        event_type=cast(Literal["group_mute", "group_unmute"], event_type),
        target=cast(MuteTarget, target),
        group_id=msg_group_id,
        duration=duration,
        lift_time=lift_time,
        is_replay=is_replay,
    )


class BotMuteManager:
    """维护群聊禁言静默状态；内存判定零 I/O，状态变更在线程池原子落盘。"""

    def __init__(self, storage_path: Optional[Path] = None) -> None:
        self._storage_path_override = storage_path
        self._lock = RLock()
        self._records: Dict[str, BotMuteRecord] = {}
        self._loaded = False
        self._dirty = False
        self._mutation_seq = 0
        self._io_lock: Optional[asyncio.Lock] = None
        self._io_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._reload_persist_task: Optional[asyncio.Task[None]] = None
        self._reload_registered = False

    def _storage_path(self) -> Path:
        if self._storage_path_override is not None:
            return self._storage_path_override
        return get_instance_root() / "data" / "bot_mute_state.json"

    def _get_io_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._io_lock is None or self._io_lock_loop is not loop:
            self._io_lock = asyncio.Lock()
            self._io_lock_loop = loop
        return self._io_lock

    @staticmethod
    def _is_enabled() -> bool:
        global_cfg = config_manager.global_config
        return True if global_cfg is None else global_cfg.chat.bot_mute_pause

    @staticmethod
    def has_mute_event(message: "SessionMessage") -> bool:
        """判断消息是否携带平台无关禁言 / 解禁事件。"""
        return parse_mute_event(message) is not None

    def is_muted(self, session_id: str) -> bool:
        """纯内存判断会话当前是否处于禁言静默，同时惰性清理已到期记录。"""
        if not session_id or not self._is_enabled():
            return False
        now = time.time()
        with self._lock:
            record = self._records.get(session_id)
            if record is None:
                return False
            if record.purge_expired(now):
                self._dirty = True
                self._mutation_seq += 1
                if not record.targets:
                    del self._records[session_id]
                    return False
            return bool(record.targets)

    async def start(self) -> None:
        """在启动阶段加载持久化状态并监听配置热重载。"""
        await self.load()
        if not self._reload_registered:
            config_manager.register_reload_callback(self._on_config_reloaded, sections=("chat",))
            self._reload_registered = True

    async def stop(self) -> None:
        """停机前注销回调并等待未落盘的变更写入磁盘。"""
        if self._reload_registered:
            config_manager.unregister_reload_callback(self._on_config_reloaded)
            self._reload_registered = False
        if self._reload_persist_task is not None:
            task = self._reload_persist_task
            self._reload_persist_task = None
            await task
        if self._dirty:
            await self.persist()

    async def load(self) -> None:
        """从磁盘恢复未到期且带明确解除时间的禁言记录，避免启动阻塞事件循环。"""
        async with self._get_io_lock():
            if self._loaded:
                return
            loaded, cleaned = await asyncio.to_thread(self._load_from_disk_sync, time.time())
            if not self._is_enabled() and loaded:
                loaded.clear()
                cleaned = True
            with self._lock:
                self._records = loaded
                self._loaded = True
                if cleaned:
                    self._dirty = True
                    self._mutation_seq += 1
            if cleaned:
                await self._persist_locked()

    async def persist(self) -> None:
        """将待写入的禁言状态原子持久化到磁盘。"""
        async with self._get_io_lock():
            await self._persist_locked()

    def _load_from_disk_sync(self, now: float) -> Tuple[Dict[str, BotMuteRecord], bool]:
        path = self._storage_path()
        if not path.is_file():
            return {}, False
        try:
            raw_text = path.read_text(encoding="utf-8")
            raw_payload = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"读取机器人禁言状态文件失败，将忽略旧记录: {exc}")
            return {}, False

        if not isinstance(raw_payload, list):
            logger.warning("机器人禁言状态文件格式非法，将忽略旧记录")
            return {}, True

        loaded: Dict[str, BotMuteRecord] = {}
        cleaned = False
        for item in raw_payload:
            if not isinstance(item, Mapping):
                cleaned = True
                continue
            record = BotMuteRecord.from_mapping(item)
            if record is None:
                cleaned = True
                continue
            if record.purge_expired(now):
                cleaned = True
            # 未知到期时间的禁言无法在重启后确认是否仍有效，交由适配器重放当前生效禁言来恢复。
            if any(entry.lift_time is None for entry in record.targets.values()):
                record.targets = {
                    target: entry for target, entry in record.targets.items() if entry.lift_time is not None
                }
                cleaned = True
            if record.targets:
                loaded[record.session_id] = record
        return loaded, cleaned

    def _write_file_sync(self, payload: list[Dict[str, Any]]) -> None:
        path = self._storage_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise

    async def _persist_locked(self) -> None:
        while self._dirty:
            with self._lock:
                seq = self._mutation_seq
                payload = [
                    record.to_dict()
                    for record in sorted(self._records.values(), key=lambda item: item.session_id)
                ]
            try:
                await asyncio.to_thread(self._write_file_sync, payload)
            except OSError as exc:
                logger.warning(f"机器人禁言状态持久化失败，保留脏标记待后续重试: {exc}")
                return
            with self._lock:
                if self._mutation_seq == seq:
                    self._dirty = False
                    return

    def _on_config_reloaded(self, *_args: object) -> None:
        if self._is_enabled():
            return
        with self._lock:
            if not self._records:
                return
            self._records.clear()
            self._dirty = True
            self._mutation_seq += 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._reload_persist_task is None or self._reload_persist_task.done():
            self._reload_persist_task = loop.create_task(self.persist())

    async def on_message(self, message: "SessionMessage") -> bool:
        """消费禁言 / 解禁事件；仅在状态发生实质变更时返回 True 并持久化。"""
        event = parse_mute_event(message)
        if event is None or not message.session_id:
            return False

        if not self._loaded:
            await self.load()

        if not self._is_enabled():
            should_flush = False
            with self._lock:
                if self._records:
                    self._records.clear()
                    self._dirty = True
                    self._mutation_seq += 1
                    should_flush = True
            if should_flush:
                await self.persist()
            return False

        now = time.time()
        changed = False
        should_stop = False

        with self._lock:
            if event.event_type == EVENT_GROUP_MUTE:
                changed, should_stop = self._apply_mute_locked(message.session_id, event, now)
            else:
                changed = self._apply_unmute_locked(message.session_id, event, now)

            if changed:
                self._dirty = True
                self._mutation_seq += 1
            should_persist = self._dirty

        if should_persist:
            await self.persist()
        if should_stop:
            from src.chat.heart_flow.heartflow_manager import heartflow_manager

            await heartflow_manager.stop_paused_chats()
        return changed

    def _apply_mute_locked(self, session_id: str, event: MuteEvent, now: float) -> Tuple[bool, bool]:
        if event.lift_time is not None:
            incoming_lift: Optional[int] = event.lift_time
        elif event.duration > 0:
            incoming_lift = int(now) + event.duration
        else:
            incoming_lift = None

        record = self._records.get(session_id)
        purged = record.purge_expired(now) if record is not None else False
        if purged:
            self._dirty = True
            self._mutation_seq += 1
        if record is not None and not record.targets:
            del self._records[session_id]
            record = None

        if incoming_lift is not None and incoming_lift <= now:
            return False, False

        if record is None:
            record = BotMuteRecord(session_id=session_id)
            self._records[session_id] = record

        existing = record.targets.get(event.target)
        if existing is None:
            record.targets[event.target] = MuteEntry(lift_time=incoming_lift)
            return True, True

        if event.is_replay:
            # 重放消息可能只剩残余秒数：仅补录未知到期时间的记录，绝不覆盖已有定时到期时间。
            if existing.lift_time is None and incoming_lift is not None:
                existing.lift_time = incoming_lift
                return True, False
            return False, False

        if incoming_lift is None:
            return False, False
        if existing.lift_time is None:
            existing.lift_time = incoming_lift
            return True, False
        if event.lift_time is not None:
            if incoming_lift != existing.lift_time:
                existing.lift_time = incoming_lift
                return True, False
            return False, False
        if abs(incoming_lift - existing.lift_time) > _DUPLICATE_JITTER_SECONDS:
            existing.lift_time = incoming_lift
            return True, False
        return False, False

    def _apply_unmute_locked(self, session_id: str, event: MuteEvent, now: float) -> bool:
        record = self._records.get(session_id)
        if record is None:
            return False
        changed = record.purge_expired(now)
        if record.targets.pop(event.target, None) is not None:
            changed = True
        if not record.targets:
            del self._records[session_id]
        return changed


bot_mute_manager = BotMuteManager()
