"""机器人被禁言时的会话静默状态。

适配器把平台原生的群禁言通知映射为平台无关事件，写入入站消息的
``message_info.additional_config["platform_event"]``：

.. code-block:: json

    {"type": "group_mute", "target": "self", "group_id": "123", "duration": 600, "is_replay": false}
    {"type": "group_mute", "target": "all", "group_id": "123"}
    {"type": "group_unmute", "target": "self", "group_id": "123"}

``target="self"`` 表示机器人被单独禁言，``target="all"`` 表示群全体禁言；
``duration`` 为禁言时长（秒），0 或缺失表示未知/永久，等待解除事件或到期轮询。
核心只消费该平台无关事件，不解析任何平台原生字段。

禁言生效时只把该群会话标记为静默：入站消息仍正常入库、参与学习，但不再创建或
唤醒 Maisaka 聊天实例，避免被禁言期间持续调用 Planner、反复触发必然失败的发送。
静默状态独立持久化到 ``data/bot_mute_state.json``，与管理员手动暂停的
``chat_pause_state`` 互不写入，仅在判断会话是否应回复时取并集。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from src.common.logger import get_logger
from src.common.paths import get_instance_root

logger = get_logger("chat")

DEFAULT_STORAGE_PATH = get_instance_root() / "data" / "bot_mute_state.json"
_POLL_INTERVAL_SECONDS = 5.0

PLATFORM_EVENT_KEY = "platform_event"
GROUP_MUTE_EVENT = "group_mute"
GROUP_UNMUTE_EVENT = "group_unmute"
TARGET_SELF = "self"
TARGET_ALL = "all"


def _to_int(value: Any, default: int) -> int:
    """将任意值规范化为整数。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float) -> float:
    """将任意值规范化为浮点数。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_bool(value: Any) -> bool:
    """将 JSON/字符串中的布尔值规范化为 bool。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


@dataclass(frozen=True)
class GroupMuteEvent:
    """适配器上报的平台无关群禁言状态事件。"""

    event_type: str
    target: str
    group_id: str = ""
    duration: int = 0
    is_replay: bool = False


def parse_mute_event(additional_config: Any) -> Optional[GroupMuteEvent]:
    """从消息附加配置中解析平台无关的群禁言事件；无法识别时返回 ``None``。"""
    if not isinstance(additional_config, Mapping):
        return None
    payload = additional_config.get(PLATFORM_EVENT_KEY)
    if not isinstance(payload, Mapping):
        return None
    event_type = str(payload.get("type") or "").strip()
    target = str(payload.get("target") or "").strip()
    if event_type not in {GROUP_MUTE_EVENT, GROUP_UNMUTE_EVENT}:
        return None
    if target not in {TARGET_SELF, TARGET_ALL}:
        return None
    duration = 0
    if event_type == GROUP_MUTE_EVENT:
        duration = max(_to_int(payload.get("duration"), 0), 0)
    return GroupMuteEvent(
        event_type=event_type,
        target=target,
        group_id=str(payload.get("group_id") or "").strip(),
        duration=duration,
        is_replay=_to_bool(payload.get("is_replay", False)),
    )


@dataclass
class BotMuteRecord:
    """单个群会话的机器人禁言记录。"""

    session_id: str
    group_id: str
    self_ban: bool = False
    self_lift_time: int = -1  # -1 表示未知/永久，等待解除通知
    self_duration: int = 0  # 设置 self_lift_time 时的禁言时长（秒），0 表示未知
    whole_ban: bool = False
    whole_lift_time: int = -1
    whole_duration: int = 0
    updated_at: float = 0.0

    @property
    def muted(self) -> bool:
        """当前是否仍处于无法发言状态（不检查到期时间）。"""
        return self.self_ban or self.whole_ban

    def is_active(self, now: float) -> bool:
        """结合到期时间判断当前是否仍处于禁言状态。"""
        if self.self_ban and (self.self_lift_time <= 0 or self.self_lift_time > now):
            return True
        if self.whole_ban and (self.whole_lift_time <= 0 or self.whole_lift_time > now):
            return True
        return False

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Optional["BotMuteRecord"]:
        """从字典构造记录；缺少关键字段时返回 ``None``。"""
        session_id = str(data.get("session_id") or "").strip()
        group_id = str(data.get("group_id") or "").strip()
        if not session_id or not group_id:
            return None
        return cls(
            session_id=session_id,
            group_id=group_id,
            self_ban=bool(data.get("self_ban", False)),
            self_lift_time=_to_int(data.get("self_lift_time"), -1),
            self_duration=_to_int(data.get("self_duration"), 0),
            whole_ban=bool(data.get("whole_ban", False)),
            whole_lift_time=_to_int(data.get("whole_lift_time"), -1),
            whole_duration=_to_int(data.get("whole_duration"), 0),
            updated_at=_to_float(data.get("updated_at"), 0.0),
        )


class BotMuteManager:
    """跟踪机器人自身被禁言状态，并在判断会话能否回复时提供独立静默依据。"""

    def __init__(self, storage_path: Optional[Path] = None) -> None:
        self._storage_path = storage_path or DEFAULT_STORAGE_PATH
        self._records: Dict[str, BotMuteRecord] = {}
        self._lock = threading.RLock()
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._loaded = False
        self._disabled_cleaned = False
        self._needs_persist_after_load = False
        self._stop_pending = False

    async def start(self) -> None:
        """加载持久化记录并启动到期轮询；可重复、可并发调用。"""
        task = self._poll_task
        if task is not None and not task.done():
            return
        self._load()
        if not self._enabled():
            await self._clear_disabled_state()
            return

        # 先设置任务引用再 await，避免并发进入的第二次调用重复创建轮询任务。
        self._poll_task = asyncio.create_task(self._poll_loop(), name="bot_mute.poller")
        if self._needs_persist_after_load:
            self._needs_persist_after_load = False
            await self._persist()
        with self._lock:
            muted_count = sum(1 for record in self._records.values() if record.is_active(time.time()))
        if muted_count:
            if not await self._stop_paused_chats():
                self._stop_pending = True
            logger.info(f"机器人禁言静默状态已恢复，共 {muted_count} 个群会话仍处于静默")

    async def stop(self) -> None:
        """停止轮询并保存当前记录。"""
        task = self._poll_task
        self._poll_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # 未加载过持久化状态时不要用空记录覆盖磁盘上的有效状态。
        if self._loaded:
            await self._persist()

    def is_muted(self, session_id: str) -> bool:
        """该会话的机器人当前是否处于禁言静默。"""
        if not self._enabled():
            return False
        self._load()
        now = time.time()
        with self._lock:
            record = self._records.get(session_id)
            return bool(record is not None and record.is_active(now))

    async def on_message(self, message: Any) -> bool:
        """消费入站消息附带的平台无关禁言事件；更新状态时返回 ``True``。

        Args:
            message: 已完成轻量预处理的入站 ``SessionMessage``。
        """
        if not self._enabled():
            await self._clear_disabled_state()
            return False
        self._load()
        message_info = getattr(message, "message_info", None)
        event = parse_mute_event(getattr(message_info, "additional_config", None))
        if event is None:
            return False

        session_id = str(getattr(message, "session_id", "") or "").strip()
        group_info = getattr(message_info, "group_info", None)
        group_id = event.group_id or str(getattr(group_info, "group_id", "") or "").strip()
        if not session_id or not group_id:
            return False

        if event.event_type == GROUP_UNMUTE_EVENT:
            return await self._on_unmute(session_id, target=event.target)
        return await self._on_mute(
            session_id,
            group_id,
            target=event.target,
            duration=event.duration,
            is_replay=event.is_replay,
        )

    @staticmethod
    def _enabled() -> bool:
        """读取配置开关；读取失败时按启用处理。"""
        try:
            from src.config.config import global_config

            return bool(getattr(global_config.chat, "bot_mute_pause", True))
        except Exception:
            return True

    @staticmethod
    def _describe(record: BotMuteRecord) -> str:
        """描述当前禁言原因。"""
        reasons = []
        if record.self_ban:
            reasons.append("机器人被单独禁言")
        if record.whole_ban:
            reasons.append("群全体禁言")
        return "、".join(reasons)

    async def _clear_disabled_state(self) -> None:
        """开关关闭时清空内存状态并擦除旧的持久化记录，避免重新启用后复活。"""
        with self._lock:
            had_records = bool(self._records)
            self._records.clear()
            self._loaded = True
            had_file = self._storage_path.exists() and not self._disabled_cleaned
            if had_records or had_file:
                self._disabled_cleaned = True
        if had_records or had_file:
            await self._persist()

    @staticmethod
    def _clear_expired_flags(record: BotMuteRecord, now: int) -> bool:
        """清理单条记录中已经到期的标记，返回是否有改动。"""
        changed = False
        if record.self_ban and 0 < record.self_lift_time <= now:
            record.self_ban = False
            record.self_lift_time = -1
            record.self_duration = 0
            changed = True
        if record.whole_ban and 0 < record.whole_lift_time <= now:
            record.whole_ban = False
            record.whole_lift_time = -1
            record.whole_duration = 0
            changed = True
        return changed

    async def _on_mute(
        self,
        session_id: str,
        group_id: str,
        *,
        target: str,
        duration: int,
        is_replay: bool = False,
    ) -> bool:
        """记录一次禁言事件；同一轮禁言期间的重复推送保持幂等。"""
        now = time.time()
        now_int = int(now)
        changed = False
        with self._lock:
            record = self._records.get(session_id)
            if record is None:
                record = BotMuteRecord(session_id=session_id, group_id=group_id)
            elif self._clear_expired_flags(record, now_int):
                changed = True

            if target == TARGET_ALL:
                # 全体禁言平台通常不提供可靠时长；只有明确给出 duration 时才记录到期时间。
                lift_time = now_int + duration if duration > 0 else -1
                if not record.whole_ban:
                    record.whole_ban = True
                    record.whole_lift_time = lift_time
                    record.whole_duration = duration
                    changed = True
                elif lift_time > 0 and not is_replay:
                    if record.whole_lift_time <= 0:
                        # 之前只有未知时长，后续收到明确时长时补齐到期时间，便于自动恢复。
                        record.whole_lift_time = lift_time
                        record.whole_duration = duration
                        changed = True
                    elif duration != record.whole_duration:
                        # 同一轮禁言的重复推送不顺延；明确变更的时长（如再次禁言）更新到期时间。
                        record.whole_lift_time = lift_time
                        record.whole_duration = duration
                        changed = True
            else:
                lift_time = now_int + duration if duration > 0 else -1
                if not record.self_ban:
                    record.self_ban = True
                    record.self_lift_time = lift_time
                    record.self_duration = duration
                    changed = True
                elif lift_time > 0:
                    if record.self_lift_time <= 0:
                        # 首次只有未知时长，后续补到明确时长。
                        record.self_lift_time = lift_time
                        record.self_duration = duration
                        changed = True
                    elif duration != record.self_duration:
                        # 同一轮禁言的重复推送不顺延；明确变更的时长（如再次禁言）更新到期时间。
                        record.self_lift_time = lift_time
                        record.self_duration = duration
                        changed = True
                    # 时长相同视为重复推送，不后移到期时间；duration=0 也不覆盖已知到期时间。

            if changed:
                record.updated_at = now
                if record.muted:
                    self._records[session_id] = record
                else:
                    self._records.pop(session_id, None)

        if changed:
            if not await self._stop_paused_chats():
                self._stop_pending = True
            if record.muted:
                logger.info(
                    f"机器人无法发言（{self._describe(record)}），已暂停会话 {session_id} 的思考与回复；消息仍正常入库"
                )
            await self._persist()
        return True

    async def _on_unmute(self, session_id: str, *, target: str) -> bool:
        """处理一次禁言解除事件。"""
        changed = False
        resumed = False
        with self._lock:
            record = self._records.get(session_id)
            if record is None:
                return False
            if target == TARGET_ALL:
                if record.whole_ban or record.whole_lift_time != -1:
                    record.whole_ban = False
                    record.whole_lift_time = -1
                    changed = True
            else:
                if record.self_ban or record.self_lift_time != -1:
                    record.self_ban = False
                    record.self_lift_time = -1
                    changed = True
            if not record.muted:
                self._records.pop(session_id, None)
                changed = True
                resumed = True
            if changed:
                record.updated_at = time.time()
        if resumed:
            logger.info(f"机器人禁言已解除，已恢复会话 {session_id} 的回复")
        if changed:
            await self._persist()
        return True

    @staticmethod
    async def _stop_paused_chats() -> bool:
        """停掉已暂停或禁言静默会话正在运行的聊天实例，防止残留定时唤醒继续调用 Planner。"""
        try:
            from src.chat.heart_flow.heartflow_manager import heartflow_manager

            await heartflow_manager.stop_paused_chats()
            return True
        except Exception as exc:
            logger.warning(f"停止暂停会话的聊天实例失败: {exc}")
            return False

    async def _poll_loop(self) -> None:
        """后台轮询禁言到期。"""
        while True:
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
            try:
                await self._expire_records()
                if self._stop_pending and await self._stop_paused_chats():
                    self._stop_pending = False
            except Exception as exc:
                logger.warning(f"检查机器人禁言到期失败: {exc}")

    async def _expire_records(self) -> None:
        """清理已到期的禁言标记，并恢复不再受限的会话。"""
        if not self._enabled():
            await self._clear_disabled_state()
            return
        now = int(time.time())
        resumed: list[str] = []
        changed = False
        with self._lock:
            for session_id, record in list(self._records.items()):
                if not self._clear_expired_flags(record, now):
                    continue
                record.updated_at = float(now)
                changed = True
                if not record.muted:
                    self._records.pop(session_id, None)
                    resumed.append(session_id)
        for session_id in resumed:
            logger.info(f"机器人禁言已到期，已恢复会话 {session_id} 的回复")
        if changed:
            await self._persist()

    def _load(self) -> None:
        """从本地文件加载禁言记录，并清理已过期或无法验证的记录。"""
        with self._lock:
            if self._loaded:
                return
        loaded: Dict[str, BotMuteRecord] = {}
        cleaned = False
        if not self._enabled():
            with self._lock:
                self._loaded = True
                self._records = {}
            return
        if self._storage_path.exists():
            try:
                raw_payload = json.loads(self._storage_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning(f"机器人禁言状态文件读取失败，将忽略旧记录: {exc}")
                raw_payload = None
            if isinstance(raw_payload, list):
                now_int = int(time.time())
                for item in raw_payload:
                    if not isinstance(item, Mapping):
                        continue
                    record = BotMuteRecord.from_mapping(item)
                    if record is None:
                        continue
                    if self._clear_expired_flags(record, now_int):
                        cleaned = True
                    # 未知到期时间的禁言无法在重启后验证是否仍然有效，交给适配器重放
                    # 当前仍生效的禁言记录来恢复，避免解除通知丢失后永久静默。
                    if record.self_ban and record.self_lift_time <= 0:
                        record.self_ban = False
                        cleaned = True
                    if record.whole_ban and record.whole_lift_time <= 0:
                        record.whole_ban = False
                        cleaned = True
                    if record.muted:
                        loaded[record.session_id] = record
            elif raw_payload is not None:
                logger.warning("机器人禁言状态文件格式非法，将忽略旧记录")
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            self._records = loaded
            self._needs_persist_after_load = cleaned

    async def _persist(self) -> None:
        """将当前禁言记录持久化到本地文件。"""
        with self._lock:
            payload = [asdict(record) for record in sorted(self._records.values(), key=lambda item: item.session_id)]
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._storage_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(self._storage_path)
        except Exception as exc:
            logger.warning(f"机器人禁言状态持久化失败: {exc}")


bot_mute_manager = BotMuteManager()
