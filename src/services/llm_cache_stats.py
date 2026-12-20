"""LLM prompt cache 摘要 JSONL 追加器。"""

from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Dict

import asyncio
import hashlib
import json
import uuid

from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.common.logger import get_logger

logger = get_logger("llm_cache_stats")

FOCUSED_TASK_NAMES = frozenset({"replyer", "planner"})
EXCLUDED_REQUEST_TYPES = frozenset(
    {
        "A_Memorix.ChatSummarization",
        "expression.learner",
        "jargon.learner",
        "reply.effect_judge",
    }
)
CACHE_STATS_DIR = Path("logs") / "llm_cache_stats"
RUN_ID = f"{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:8]}"
_WRITE_LOCK = Lock()


def _normalize_cache_tokens(
    *,
    prompt_tokens: int,
    prompt_cache_hit_tokens: int,
    prompt_cache_miss_tokens: int,
) -> tuple[int, int, bool]:
    hit_tokens = max(int(prompt_cache_hit_tokens or 0), 0)
    miss_tokens = max(int(prompt_cache_miss_tokens or 0), 0)
    has_cache_report = hit_tokens > 0 or miss_tokens > 0

    if miss_tokens == 0 and hit_tokens > 0:
        miss_tokens = max(prompt_tokens - hit_tokens, 0)
    elif hit_tokens == 0 and miss_tokens == 0 and prompt_tokens > 0:
        miss_tokens = prompt_tokens

    return hit_tokens, miss_tokens, has_cache_report


def _compute_prefix_hash(result: LLMResponseResult) -> str:
    if result.request_wire_payload is None:
        return ""
    serialized = json.dumps(
        {
            "wire_protocol": result.wire_protocol,
            "request": result.request_wire_payload,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _append_jsonl_line(summary: Dict[str, Any]) -> None:
    file_path = CACHE_STATS_DIR / f"usage_{datetime.now():%Y%m%d}.jsonl"
    line = json.dumps(summary, ensure_ascii=False) + "\n"
    try:
        with _WRITE_LOCK:
            CACHE_STATS_DIR.mkdir(parents=True, exist_ok=True)
            with file_path.open("a", encoding="utf-8") as file:
                file.write(line)
    except Exception as exc:
        logger.warning(f"写入 LLM prompt cache 明细失败: {exc}")


async def record_llm_cache_usage(
    result: LLMResponseResult,
    task_name: str,
    request_type: str,
    session_id: str,
) -> None:
    """记录单次聚焦 LLM 请求的缓存命中摘要，关闭状态下零开销短路。"""
    from src.config.config import global_config

    if not global_config.debug.enable_llm_cache_stats or task_name not in FOCUSED_TASK_NAMES:
        return
    normalized_request_type = request_type.strip() or "unknown"
    if normalized_request_type in EXCLUDED_REQUEST_TYPES:
        return

    prompt_tokens = max(result.prompt_tokens, 0)
    hit_tokens, miss_tokens, cache_reported = _normalize_cache_tokens(
        prompt_tokens=prompt_tokens,
        prompt_cache_hit_tokens=result.prompt_cache_hit_tokens,
        prompt_cache_miss_tokens=result.prompt_cache_miss_tokens,
    )
    total_cache_tokens = hit_tokens + miss_tokens
    hit_rate = round(hit_tokens / total_cache_tokens * 100, 2) if total_cache_tokens > 0 else 0.0

    def _record_sync() -> None:
        summary: Dict[str, Any] = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "run_id": RUN_ID,
            "task_name": task_name,
            "request_type": normalized_request_type,
            "model_name": result.model_name.strip() or "unknown",
            "session_id": session_id.strip() or "unknown",
            "prompt_tokens": prompt_tokens,
            "prompt_cache_hit_tokens": hit_tokens,
            "prompt_cache_miss_tokens": miss_tokens,
            "prompt_cache_hit_rate": hit_rate,
            "cache_reported": cache_reported,
            "wire_protocol": result.wire_protocol,
            "prefix_hash": _compute_prefix_hash(result),
        }
        _append_jsonl_line(summary)

    await asyncio.to_thread(_record_sync)
