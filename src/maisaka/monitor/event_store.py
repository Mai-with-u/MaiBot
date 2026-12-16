"""麦麦观察事件账本。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select as select_columns, text
from sqlalchemy.engine import CursorResult
from sqlmodel import Session, col, select

import json
import threading
import time

from src.common.database.database import get_db_session
from src.common.database.database_model import ImageType, Images, MaisakaMonitorEventRecord
from src.common.logger import get_logger
from src.maisaka.utils.tool_record_payload import (
    EXPLICIT_MEDIA_KEYS,
    build_omitted_media_marker,
    is_inline_media_data_uri,
    is_large_base64_blob,
)
from .planner_delta import PLANNER_EVENTS
from .voice_media import VOICE_MEDIA_SCHEMA_VERSION, restore_legacy_voice_media

logger = get_logger("maisaka_monitor_event_store")

MONITOR_EVENT_SCHEMA_VERSION = VOICE_MEDIA_SCHEMA_VERSION
MAX_MONITOR_EVENT_RECORDS = 10000
MAX_MONITOR_EVENT_AGE_HOURS = 72
DEFAULT_REPLAY_LIMIT = 1000
MAX_REPLAY_LIMIT = MAX_MONITOR_EVENT_RECORDS
DEFAULT_HISTORY_PAGE_SIZE = 100
MAX_HISTORY_PAGE_SIZE = 500
MAX_SUBAGENT_HISTORY_EVENTS = 500
SESSION_MESSAGE_EVENT_TYPES = ("message.ingested", "message.sent")
# 子代理面板由这些事件累积而成；session.start 用于把上一个进程遗留的任务标记为已终止。
SUBAGENT_HISTORY_EVENT_TYPES = (
    "session.start",
    "subagent.started",
    "subagent.round",
    "subagent.tool_result",
    "subagent.finished",
)
CLEANUP_CHECK_INTERVAL_RECORDS = 200
CLEANUP_CHECK_INTERVAL_SECONDS = 60



@dataclass
class MonitorEventPage:
    """单个聊天流的一页历史事件，``events`` 按 ``event_id`` 升序排列。"""

    events: list[dict[str, Any]]
    oldest_event_id: int
    has_more: bool


_cleanup_lock = threading.Lock()
_records_since_cleanup = 0
_last_cleanup_at = 0.0


def record_monitor_event(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """写入一条麦麦观察时间线事件，并返回带 ``event_id`` 的清洗后 payload。"""

    now = time.time()
    with get_db_session() as session:
        cleaned_payload = sanitize_monitor_payload(payload, session=session)
        timestamp = _coerce_float(cleaned_payload.get("timestamp"), default=now)
        if event_type in ("message.ingested", "message.updated"):
            # 媒体处理完成可能很晚，账本按最初接收时刻索引；payload 的源时间仍原样保留。
            timestamp = _coerce_float(cleaned_payload.get("received_at"), default=timestamp)
        session_id = str(cleaned_payload.get("session_id") or "")
        cleaned_payload["schema_version"] = MONITOR_EVENT_SCHEMA_VERSION
        record = MaisakaMonitorEventRecord(
            event_type=event_type,
            session_id=session_id,
            timestamp=timestamp,
            schema_version=MONITOR_EVENT_SCHEMA_VERSION,
            payload_json=json.dumps(cleaned_payload, ensure_ascii=False, separators=(",", ":")),
            created_at=datetime.now(),
        )
        session.add(record)
        session.flush()

        if record.event_id is None:
            raise RuntimeError("麦麦观察事件写入后未获得 event_id")

        cleaned_payload["event_id"] = record.event_id

        if _should_cleanup_monitor_events():
            cleanup_monitor_events(session)

        return cleaned_payload


def replay_monitor_events(*, since_event_id: int = 0, limit: int = DEFAULT_REPLAY_LIMIT) -> list[dict[str, Any]]:
    """按 ``event_id`` 返回可重放的麦麦观察事件。"""

    normalized_limit = max(1, min(limit, MAX_REPLAY_LIMIT))
    event_id = col(MaisakaMonitorEventRecord.event_id)
    with get_db_session(auto_commit=False) as session:
        if since_event_id > 0:
            statement = (
                select(MaisakaMonitorEventRecord)
                .where(event_id > since_event_id)
                .order_by(event_id)
                .limit(normalized_limit)
            )
            records = list(session.exec(statement).all())
        else:
            statement = (
                select(MaisakaMonitorEventRecord)
                .order_by(event_id.desc())
                .limit(normalized_limit)
            )
            records = list(reversed(session.exec(statement).all()))

        events = [_record_to_replay_event(record) for record in records]
        restore_legacy_voice_media(session, events)
    valid_events = [event for event in events if _is_replayable_event(event)]
    skipped_count = len(events) - len(valid_events)
    if skipped_count > 0:
        logger.warning(f"回放时跳过 {skipped_count} 条缺少 run_id 的旧版 Planner 事件")
    return valid_events


def load_session_event_page(
    *,
    session_id: str,
    before_event_id: int = 0,
    limit: int = DEFAULT_HISTORY_PAGE_SIZE,
) -> MonitorEventPage:
    """读取某个聊天流早于 ``before_event_id`` 的最近一页事件；为 0 时读取最新一页。"""

    normalized_limit = max(1, min(limit, MAX_HISTORY_PAGE_SIZE))
    event_id = col(MaisakaMonitorEventRecord.event_id)
    with get_db_session(auto_commit=False) as session:
        statement = select(MaisakaMonitorEventRecord).where(MaisakaMonitorEventRecord.session_id == session_id)
        if before_event_id > 0:
            statement = statement.where(event_id < before_event_id)
        # 多取一条用于判断是否还有更早的记录。
        statement = statement.order_by(event_id.desc()).limit(normalized_limit + 1)
        records = list(session.exec(statement).all())

        has_more = len(records) > normalized_limit
        page_records = list(reversed(records[:normalized_limit]))
        events = [_record_to_replay_event(record) for record in page_records]
        restore_legacy_voice_media(session, events)
    return MonitorEventPage(
        events=[event for event in events if _is_replayable_event(event)],
        oldest_event_id=int(page_records[0].event_id or 0) if page_records else 0,
        has_more=has_more,
    )


def load_session_subagent_events(
    *,
    session_id: str,
    before_event_id: int,
    limit: int = MAX_SUBAGENT_HISTORY_EVENTS,
) -> list[dict[str, Any]]:
    """读取某个聊天流早于 ``before_event_id`` 的子代理事件，按 ``event_id`` 升序返回。

    分页只加载最新一页时间线，仍在运行的子代理可能开始于更早的页；
    这些事件数量很少，随首页一并补发，保证子代理面板完整。
    """

    event_id = col(MaisakaMonitorEventRecord.event_id)
    with get_db_session(auto_commit=False) as session:
        statement = (
            select(MaisakaMonitorEventRecord)
            .where(MaisakaMonitorEventRecord.session_id == session_id)
            .where(col(MaisakaMonitorEventRecord.event_type).in_(SUBAGENT_HISTORY_EVENT_TYPES))
            .where(event_id < before_event_id)
            .order_by(event_id.desc())
            .limit(max(1, limit))
        )
        records = list(reversed(session.exec(statement).all()))
    return [_record_to_replay_event(record) for record in records]


def load_session_summaries() -> list[dict[str, Any]]:
    """汇总账本中每个聊天流的概要：事件数、最近活动、最近一次启动事件与最新一条消息。"""

    message_types = ", ".join(f"'{event_type}'" for event_type in SESSION_MESSAGE_EVENT_TYPES)
    with get_db_session(auto_commit=False) as session:
        rows = session.execute(
            text(
                f"""
                SELECT
                    session_id,
                    COUNT(*) AS event_count,
                    MAX(event_id) AS last_event_id,
                    MAX(timestamp) AS last_activity,
                    MAX(CASE WHEN event_type = 'session.start' THEN event_id END) AS start_event_id,
                    MAX(CASE WHEN event_type IN ({message_types}) THEN event_id END) AS message_event_id
                FROM maisaka_monitor_events
                WHERE session_id != ''
                GROUP BY session_id
                """
            )
        ).all()
        detail_event_ids = [
            event_id for row in rows for event_id in (row.start_event_id, row.message_event_id) if event_id is not None
        ]
        detail_events: dict[int, dict[str, Any]] = {}
        if detail_event_ids:
            statement = select(MaisakaMonitorEventRecord).where(
                col(MaisakaMonitorEventRecord.event_id).in_(detail_event_ids)
            )
            for record in session.exec(statement).all():
                if record.event_id is not None:
                    detail_events[record.event_id] = _record_to_replay_event(record)
            restore_legacy_voice_media(session, list(detail_events.values()))

    summaries: list[dict[str, Any]] = []
    for row in rows:
        start_event = detail_events.get(row.start_event_id)
        summaries.append(
            {
                "session_id": row.session_id,
                "event_count": int(row.event_count),
                "last_event_id": int(row.last_event_id),
                "last_activity": float(row.last_activity),
                "session_start": start_event["data"] if start_event is not None else None,
                "latest_message": detail_events.get(row.message_event_id),
            }
        )
    return summaries


def cleanup_monitor_events(session: Optional[Session] = None) -> int:
    """清理超出保留策略的麦麦观察事件记录。"""

    if session is None:
        with get_db_session() as managed_session:
            return cleanup_monitor_events(managed_session)

    cutoff = datetime.now() - timedelta(hours=MAX_MONITOR_EVENT_AGE_HOURS)
    age_result = session.execute(
        text("DELETE FROM maisaka_monitor_events WHERE created_at < :cutoff"),
        {"cutoff": cutoff},
    )
    count_result = session.execute(
        text(
            """
            DELETE FROM maisaka_monitor_events
            WHERE event_id <= (
                SELECT event_id
                FROM maisaka_monitor_events
                ORDER BY event_id DESC
                LIMIT 1 OFFSET :max_records
            )
            """
        ),
        {"max_records": MAX_MONITOR_EVENT_RECORDS},
    )
    removed_count = _deleted_rowcount(age_result) + _deleted_rowcount(count_result)
    if removed_count > 0:
        logger.debug(f"麦麦观察事件账本清理完成，删除记录数={removed_count}")
    return removed_count


def _deleted_rowcount(result: object) -> int:
    if not isinstance(result, CursorResult):
        raise RuntimeError("清理事件未返回游标结果")
    return int(result.rowcount or 0)


_MediaItems = Dict[Tuple[ImageType, str], List[Dict[str, Any]]]


def sanitize_monitor_payload(payload: dict[str, Any], *, session: Optional[Session] = None) -> dict[str, Any]:
    """清洗监控事件 payload，避免持久化大体积内联二进制。"""

    media: _MediaItems = {}
    cleaned = _sanitize_payload_value(payload, media)
    if not isinstance(cleaned, dict):
        raise TypeError("麦麦观察事件 payload 必须是字典")
    if session is not None and media:
        _resolve_monitor_media(session, media)
    return cleaned


def _is_replayable_event(event: dict[str, Any]) -> bool:
    """旧版本写入的 Planner 事件没有 run_id，无法做增量编码，回放时丢弃。"""

    if event["event"] not in PLANNER_EVENTS:
        return True
    return bool(event["data"].get("run_id"))


def _record_to_replay_event(record: MaisakaMonitorEventRecord) -> dict[str, Any]:
    payload = json.loads(record.payload_json)
    if not isinstance(payload, dict):
        raise TypeError(f"麦麦观察事件 payload 不是字典: event_id={record.event_id}")
    payload.setdefault("event_id", record.event_id)
    payload.setdefault("schema_version", record.schema_version)
    return {
        "event": record.event_type,
        "data": payload,
    }


def _sanitize_payload_value(value: Any, media: _MediaItems) -> Any:
    if isinstance(value, str):
        if is_inline_media_data_uri(value) or is_large_base64_blob(value):
            return build_omitted_media_marker(value)
        return value
    if isinstance(value, dict):
        return _sanitize_payload_dict(value, media)
    if isinstance(value, (list, tuple)):
        return [_sanitize_payload_value(item, media) for item in value]
    return value


def _sanitize_payload_dict(value: dict[Any, Any], media: _MediaItems) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for raw_key, raw_item in value.items():
        key = str(raw_key)
        if key == "data_url" or (key in EXPLICIT_MEDIA_KEYS and isinstance(raw_item, str)):
            continue
        cleaned[key] = _sanitize_payload_value(raw_item, media)

    kind = str(cleaned.get("kind") or "")
    if kind in {"image", "emoji"} and (image_hash := str(cleaned.get("hash") or "").strip()):
        media.setdefault((ImageType(kind), image_hash), []).append(cleaned)

    return cleaned


def _resolve_monitor_media(session: Session, media: _MediaItems) -> None:
    """在事件入库线程一次读取路径和识别结果，只改写待持久化的媒体副本。"""

    hashes = list(dict.fromkeys(image_hash for _, image_hash in media))
    for start in range(0, len(hashes), 500):
        statement = select_columns(
            col(Images.image_type), col(Images.image_hash), col(Images.full_path),
            col(Images.description), col(Images.vlm_processed), col(Images.no_file_flag),
        ).where(col(Images.image_hash).in_(hashes[start : start + 500]))
        for kind, image_hash, path, description, processed, no_file in session.connection().execute(statement):
            items = media.pop((kind, image_hash), None)
            if not items or no_file:
                continue
            description = description.strip()
            for item in items:
                if path:
                    item["path"] = path
                if not description:
                    continue
                if kind == ImageType.IMAGE and processed and item.get("text") == "[图片，识别中.....]":
                    item["text"] = f"[图片：{description}]"
                elif kind == ImageType.EMOJI and item.get("text") == "[表情包]":
                    item["text"] = f"[表情包: {description}]"


def _coerce_float(value: Any, *, default: float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        normalized_value = value.strip()
        if normalized_value:
            return float(normalized_value)
    return default


def _should_cleanup_monitor_events() -> bool:
    global _last_cleanup_at, _records_since_cleanup

    with _cleanup_lock:
        _records_since_cleanup += 1
        now = time.time()
        if (
            _records_since_cleanup < CLEANUP_CHECK_INTERVAL_RECORDS
            and now - _last_cleanup_at < CLEANUP_CHECK_INTERVAL_SECONDS
        ):
            return False
        _records_since_cleanup = 0
        _last_cleanup_at = now
        return True
