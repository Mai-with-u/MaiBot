from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import json
import threading
import uuid

from src.common.atomic_file import write_bytes_atomic
from src.common.logger import get_logger

logger = get_logger("expressor")

REVIEW_LOG_PATH = Path("logs/expression_review/review_logs.json")
REVIEW_LOG_JSONL_PATH = Path("logs/expression_review/review_logs.jsonl")
REVIEW_LOG_MAX_ENTRIES = 5000
AI_REVIEW_EVENT = "ai_review"
MANUAL_RESCUE_EVENT = "manual_rescue"

_REVIEW_LOG_LOCK = threading.Lock()
# 缓存 (文件字节数, 行数)，避免每次追加都重读整个 JSONL 文件。
_JSONL_LINE_STATE: Dict[Path, Tuple[int, int]] = {}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _trim_threshold() -> int:
    if REVIEW_LOG_MAX_ENTRIES <= 0:
        return 0
    # 生产上限较大时留出批量余量，按量节流重写；单测调小上限时仍立即裁剪。
    headroom = min(REVIEW_LOG_MAX_ENTRIES // 10, 256) if REVIEW_LOG_MAX_ENTRIES >= 100 else 0
    return REVIEW_LOG_MAX_ENTRIES + headroom


def _append_log_entry(entry: Dict[str, Any]) -> None:
    line_bytes = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with _REVIEW_LOG_LOCK:
        path = REVIEW_LOG_JSONL_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        pre_size = path.stat().st_size if path.exists() else 0
        cached = _JSONL_LINE_STATE.get(path)
        if pre_size == 0:
            line_count = 0
        elif cached is not None and cached[0] == pre_size:
            line_count = cached[1]
        else:
            line_count = path.read_bytes().count(b"\n")

        with path.open("ab") as log_file:
            log_file.write(line_bytes)

        new_size = pre_size + len(line_bytes)
        new_lines = line_count + 1
        _JSONL_LINE_STATE[path] = (new_size, new_lines)

        threshold = _trim_threshold()
        if threshold > 0 and new_lines > threshold:
            _trim_jsonl_review_log_locked(path)


def _trim_jsonl_review_log_locked(path: Path) -> None:
    """超过阈值时原子重写 JSONL 尾部，不回写旧的 review_logs.json。"""

    if REVIEW_LOG_MAX_ENTRIES <= 0 or not path.exists():
        return
    with path.open("rb") as log_file:
        lines = [line for line in log_file if line.strip()]
    if len(lines) <= REVIEW_LOG_MAX_ENTRIES:
        _JSONL_LINE_STATE[path] = (path.stat().st_size, len(lines))
        return
    kept = lines[-REVIEW_LOG_MAX_ENTRIES:]
    payload = b"".join(kept)
    write_bytes_atomic(path, payload)
    _JSONL_LINE_STATE[path] = (len(payload), len(kept))


def append_ai_review_log(
    *,
    session_id: str,
    situation: str,
    style: str,
    passed: bool,
    reason: str,
    source: str,
    expression_id: Optional[int] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """记录一次表达方式 AI 审核结果，供 WebUI 回看和人工救回。"""

    entry: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "event": AI_REVIEW_EVENT,
        "created_at": _now_iso(),
        "expression_id": expression_id,
        "session_id": session_id.strip(),
        "passed": bool(passed),
        "reason": reason.strip(),
        "situation": situation.strip(),
        "style": style.strip(),
        "source": source,
    }
    if error:
        entry["error"] = str(error)

    _append_log_entry(entry)
    logger.debug(
        "表达方式优化记录已写入 "
        f"{REVIEW_LOG_JSONL_PATH.as_posix()}: passed={entry['passed']} "
        f"session_id={entry['session_id']} reason={entry['reason']}"
    )
    return entry


def append_manual_rescue_log(
    *,
    review_log_id: str,
    expression_id: int,
) -> Dict[str, Any]:
    """记录一次从 AI 审核日志中人工恢复表达方式的操作。"""

    entry: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "event": MANUAL_RESCUE_EVENT,
        "created_at": _now_iso(),
        "review_log_id": str(review_log_id),
        "expression_id": int(expression_id),
    }
    _append_log_entry(entry)
    return entry


def parse_review_log_datetime(value: str) -> float:
    """按 Unix 时间排序和展示审核记录，无时区的旧记录沿用本地时间。"""

    return datetime.fromisoformat(value).timestamp()


def _decode_review_json(raw: bytes, location: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{location} 审核日志解析失败，{exc}") from exc


def _review_entry(value: Any, location: str) -> Tuple[float, Dict[str, Any]]:
    if not isinstance(value, dict):
        raise ValueError(f"{location} 应为 JSON 对象")
    try:
        timestamp = parse_review_log_datetime(value["created_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{location} 的 created_at 缺失或格式错误") from exc
    return timestamp, value


def _iter_review_entries() -> Iterator[Tuple[float, Dict[str, Any]]]:
    """先读取旧版 JSON 数组，再逐行读取追加的 JSONL。"""
    entries: List[Tuple[float, Dict[str, Any]]] = []
    with _REVIEW_LOG_LOCK:
        if REVIEW_LOG_PATH.exists():
            legacy = _decode_review_json(REVIEW_LOG_PATH.read_bytes(), str(REVIEW_LOG_PATH))
            if not isinstance(legacy, list):
                raise ValueError(f"{REVIEW_LOG_PATH} 应为 JSON 数组")
            for index, entry in enumerate(legacy, start=1):
                entries.append(_review_entry(entry, f"{REVIEW_LOG_PATH} 第 {index} 项"))

        if REVIEW_LOG_JSONL_PATH.exists():
            with REVIEW_LOG_JSONL_PATH.open("rb") as log_file:
                for number, line in enumerate(log_file, start=1):
                    if line.strip():
                        location = f"{REVIEW_LOG_JSONL_PATH} 第 {number} 行"
                        entries.append(_review_entry(_decode_review_json(line, location), location))
    return iter(entries)


def read_review_log_entries() -> List[Dict[str, Any]]:
    """按原始写入顺序读取全部表达方式审核日志。"""

    return [entry for _, entry in _iter_review_entries()]


def _review_history() -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """按时间倒序列出审核记录，每条审核只关联最近一次人工救回。"""

    reviews: List[Dict[str, Any]] = []
    rescues: Dict[str, Dict[str, Any]] = {}
    for _, entry in sorted(_iter_review_entries(), key=lambda row: row[0], reverse=True):
        event = entry.get("event", AI_REVIEW_EVENT)
        if event == MANUAL_RESCUE_EVENT and (review_id := str(entry.get("review_log_id") or "").strip()):
            rescues.setdefault(review_id, entry)
        elif event == AI_REVIEW_EVENT and str(entry.get("id") or "").strip():
            reviews.append(entry)
    return reviews, rescues


def _with_rescue_state(entry: Dict[str, Any], rescue_entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    enriched_entry = dict(entry)
    enriched_entry["rescued"] = rescue_entry is not None
    enriched_entry["rescued_expression_id"] = rescue_entry.get("expression_id") if rescue_entry else None
    enriched_entry["rescued_at"] = rescue_entry.get("created_at") if rescue_entry else None
    return enriched_entry


def get_recent_ai_review_logs(
    *,
    limit: int = 50,
    passed: Optional[bool] = None,
    session_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """返回最近的表达方式 AI 审核记录。"""

    review_entries, rescues = _review_history()
    normalized_session_id = (session_id or "").strip()
    if passed is not None:
        review_entries = [entry for entry in review_entries if bool(entry.get("passed")) is passed]

    if normalized_session_id:
        review_entries = [
            entry for entry in review_entries if str(entry.get("session_id") or "").strip() == normalized_session_id
        ]

    normalized_limit = max(1, int(limit))
    return [
        _with_rescue_state(entry, rescues.get(str(entry["id"]).strip())) for entry in review_entries[:normalized_limit]
    ]


def get_ai_review_log(review_log_id: str) -> Optional[Dict[str, Any]]:
    """按日志 ID 获取一条表达方式 AI 审核记录。"""

    normalized_id = review_log_id.strip()
    if not normalized_id:
        return None

    reviews, rescues = _review_history()
    for entry in reviews:
        if str(entry["id"]).strip() == normalized_id:
            return _with_rescue_state(entry, rescues.get(normalized_id))
    return None
