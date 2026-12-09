from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, cast

import asyncio

from sqlalchemy import case, desc, func, or_
from sqlmodel import col, select

from src.common.database.database import get_db_session
from src.common.database.database_model import Messages, ModelUsage, OnlineTime, ToolRecord
from src.common.logger import get_logger
from src.common.message_repository import count_messages, message_time_expression
from src.services.statistics_cache_files import dashboard_statistics_cache, detailed_statistics_cache
from src.webui.schemas.statistics import (
    DashboardData,
    DetailedStatisticsData,
    ModelStatistics,
    StatisticsSummary,
    TimeSeriesData,
)

logger = get_logger("statistics_service")

DASHBOARD_STATISTICS_CACHE_VERSION = 7
DEFAULT_DASHBOARD_CACHE_MAX_AGE_SECONDS = 20 * 60
DEFAULT_DASHBOARD_CACHE_HOURS = (24, 168, 720)
_SPARSE_TIME_SERIES_FIELDS = ("hourly_data", "daily_data")
MODEL_USAGE_BATCH_SIZE = 1000


def _select(*entities: Any) -> Any:
    """sqlmodel.select 的重载只覆盖到 4 列，更多列的查询运行时行为不变。"""
    return cast(Callable[..., Any], select)(*entities)

_detailed_statistics_snapshot: DetailedStatisticsData | None = None


def get_detailed_statistics_snapshot() -> DetailedStatisticsData | None:
    """返回最近一次统计生成的详细统计快照。

    重启后内存里还没有快照时，读取上一轮落盘的文件，不必等本轮统计跑完。
    """

    global _detailed_statistics_snapshot
    if _detailed_statistics_snapshot is None:
        raw_snapshot = detailed_statistics_cache.load()
        if raw_snapshot is not None:
            try:
                _detailed_statistics_snapshot = DetailedStatisticsData.model_validate(raw_snapshot)
            except Exception as e:
                logger.warning(f"上一轮的详细统计快照无法读取，等待本轮统计重新生成: {e}")
    return _detailed_statistics_snapshot


def store_detailed_statistics_snapshot(snapshot: DetailedStatisticsData) -> None:
    """保存详细统计快照，供 WebUI 原生页面读取，并落盘给下次启动使用。"""

    global _detailed_statistics_snapshot
    _detailed_statistics_snapshot = snapshot
    detailed_statistics_cache.save(snapshot.model_dump(mode="json"))


def _window_usage_items(start_time: datetime, end_time: datetime, end_inclusive: bool, usage_hourly: Any):
    """小时汇总就绪时返回窗口内的用量条目，否则返回 None（调用方继续用 SQL 直接查明细）。"""
    if usage_hourly is None or not getattr(usage_hourly, "ready", False):
        return None
    from src.services.statistics_usage_hourly import window_usage

    return window_usage(start_time, end_time, end_inclusive=end_inclusive, cursor=usage_hourly.cursor)


def _usage_totals(items: list[Any]) -> dict[str, Any]:
    """与摘要 SQL 同口径：次数、花费、token、缓存、核心任务的缓存、平均响应时间（AVG(time_cost)）。"""
    totals = {
        "total_requests": 0, "total_cost": 0.0, "input_tokens": 0, "output_tokens": 0,
        "cache_hit_tokens": 0, "cache_miss_tokens": 0, "core_cache_hit_tokens": 0, "core_cache_miss_tokens": 0,
        "response_time_count": 0, "response_time_sum": 0.0,
    }
    for _timestamp, key, metrics in items:
        totals["total_requests"] += metrics[0]
        totals["input_tokens"] += metrics[1]
        totals["output_tokens"] += metrics[2]
        totals["cache_hit_tokens"] += metrics[3]
        totals["cache_miss_tokens"] += metrics[4]
        totals["total_cost"] += metrics[5]
        totals["response_time_count"] += metrics[9]
        totals["response_time_sum"] += metrics[10]
        if key.task_name == "planner":
            totals["core_cache_hit_tokens"] += metrics[3]
            totals["core_cache_miss_tokens"] += metrics[4]
    count = totals["response_time_count"]
    totals["avg_response_time"] = totals["response_time_sum"] / count if count else 0.0
    return totals


async def get_dashboard_statistics(hours: int = 24, *, use_cache: bool = True) -> DashboardData:
    """获取 WebUI 仪表盘统计数据。"""
    if use_cache:
        cached_data = await asyncio.to_thread(get_cached_dashboard_statistics, hours)
        if cached_data is not None:
            return cached_data

    data = await compute_dashboard_statistics(hours=hours)
    if use_cache:
        await asyncio.to_thread(update_dashboard_statistics_cache_entry, hours, data)
    return data


def build_empty_dashboard_statistics() -> DashboardData:
    """构造空的 WebUI 仪表盘统计数据。"""
    return DashboardData(
        summary=StatisticsSummary(
            total_requests=0,
            total_cost=0.0,
            total_tokens=0,
            input_tokens=0,
            output_tokens=0,
            cache_hit_tokens=0,
            cache_miss_tokens=0,
            cache_hit_rate=None,
            core_cache_hit_tokens=0,
            core_cache_miss_tokens=0,
            core_cache_hit_rate=None,
            online_time=0.0,
            total_messages=0,
            total_replies=0,
            avg_response_time=0.0,
            cost_per_hour=0.0,
            tokens_per_hour=0.0,
        ),
        model_stats=[],
        hourly_data=[],
        daily_data=[],
        recent_activity=[],
    )


async def compute_dashboard_statistics(hours: int = 24, *, usage_hourly: Any = None) -> DashboardData:
    """获取 WebUI 仪表盘统计数据；小时汇总就绪时用量部分读汇总，结果与直接查明细一致。"""
    now = datetime.now()
    start_time = now - timedelta(hours=hours)
    usage_items = await asyncio.to_thread(_window_usage_items, start_time, now, True, usage_hourly)

    summary = await get_summary_statistics(start_time, now, usage_items=usage_items)
    model_stats = await get_model_statistics(start_time, now, usage_items=usage_items)
    hourly_data = await get_hourly_statistics(start_time, now, usage_items=usage_items)
    hourly_online_seconds = await get_hourly_online_seconds(start_time, now)
    for item in hourly_data:
        item.online_seconds = hourly_online_seconds.get(item.timestamp, 0.0)
    daily_data = await get_daily_statistics(start_time, now, usage_items=usage_items)
    recent_activity = await get_recent_activity(start_time=start_time, end_time=now, limit=10)

    return DashboardData(
        summary=summary,
        model_stats=model_stats,
        hourly_data=hourly_data,
        daily_data=daily_data,
        recent_activity=recent_activity,
    )


def get_cached_dashboard_statistics(
    hours: int = 24,
    *,
    max_age_seconds: int = DEFAULT_DASHBOARD_CACHE_MAX_AGE_SECONDS,
) -> DashboardData | None:
    """从本地快照读取 WebUI 仪表盘统计数据。"""
    raw_cache = dashboard_statistics_cache.load()
    if not isinstance(raw_cache, dict):
        return None
    if raw_cache.get("version") != DASHBOARD_STATISTICS_CACHE_VERSION:
        return None

    generated_at = raw_cache.get("generated_at")
    if not isinstance(generated_at, (int, float)):
        return None
    if datetime.now().timestamp() - float(generated_at) > max_age_seconds:
        return None

    entries = raw_cache.get("entries")
    if not isinstance(entries, dict):
        return None

    entry = entries.get(str(hours))
    if not isinstance(entry, dict):
        return None

    try:
        expanded_entry = _expand_dashboard_cache_entry(entry, hours=hours, generated_at=float(generated_at))
        return DashboardData.model_validate(expanded_entry)
    except Exception as e:
        logger.warning(f"读取 WebUI 统计缓存失败，将实时计算: {e}")
        return None


def store_dashboard_statistics_cache(
    entries: dict[int, DashboardData], *, generated_at: datetime | None = None
) -> None:
    """保存 WebUI 仪表盘统计数据快照。"""
    snapshot_time = generated_at or datetime.now()
    dashboard_statistics_cache.save(
        {
            "version": DASHBOARD_STATISTICS_CACHE_VERSION,
            "generated_at": snapshot_time.timestamp(),
            "entries": {str(hours): _compact_dashboard_cache_entry(data) for hours, data in entries.items()},
        }
    )


def update_dashboard_statistics_cache_entry(
    hours: int,
    data: DashboardData,
    *,
    generated_at: datetime | None = None,
) -> None:
    """更新单个 WebUI 仪表盘统计缓存条目。"""
    raw_cache = dashboard_statistics_cache.load()
    entries: dict[str, Any] = {}
    if isinstance(raw_cache, dict) and isinstance(raw_cache.get("entries"), dict):
        entries.update(raw_cache["entries"])

    snapshot_time = generated_at or datetime.now()
    entries[str(hours)] = _compact_dashboard_cache_entry(data)
    dashboard_statistics_cache.save(
        {
            "version": DASHBOARD_STATISTICS_CACHE_VERSION,
            "generated_at": snapshot_time.timestamp(),
            "entries": entries,
        }
    )


async def refresh_dashboard_statistics_cache(
    hours_values: tuple[int, ...] = DEFAULT_DASHBOARD_CACHE_HOURS, *, usage_hourly: Any = None,
) -> None:
    """刷新 WebUI 仪表盘统计数据快照。"""
    cache_entries: dict[int, DashboardData] = {}
    for hours in hours_values:
        cache_entries[hours] = await compute_dashboard_statistics(hours=hours, usage_hourly=usage_hourly)
    await asyncio.to_thread(store_dashboard_statistics_cache, cache_entries)


def _compact_dashboard_cache_entry(data: DashboardData) -> dict[str, Any]:
    """压缩 WebUI 仪表盘缓存条目，去掉全 0 时间桶。"""
    entry = data.model_dump(mode="json")
    for field_name in _SPARSE_TIME_SERIES_FIELDS:
        series = entry.get(field_name)
        if isinstance(series, list):
            entry[field_name] = [item for item in series if not _is_empty_time_series_item(item)]
    entry["sparse"] = True
    return entry


def _expand_dashboard_cache_entry(entry: dict[str, Any], *, hours: int, generated_at: float) -> dict[str, Any]:
    """将稀疏缓存条目展开为前端需要的完整时间序列。"""
    if entry.get("sparse") is not True:
        return entry

    expanded = dict(entry)
    generated_datetime = datetime.fromtimestamp(generated_at)
    expanded["hourly_data"] = _expand_time_series(
        sparse_series=entry.get("hourly_data"),
        start_time=generated_datetime - timedelta(hours=hours),
        end_time=generated_datetime,
        step=timedelta(hours=1),
        timestamp_format="%Y-%m-%dT%H:00:00",
    )
    expanded["daily_data"] = _expand_time_series(
        sparse_series=entry.get("daily_data"),
        start_time=generated_datetime - timedelta(hours=hours),
        end_time=generated_datetime,
        step=timedelta(days=1),
        timestamp_format="%Y-%m-%dT00:00:00",
    )
    expanded.pop("sparse", None)
    return expanded


def _expand_time_series(
    *,
    sparse_series: Any,
    start_time: datetime,
    end_time: datetime,
    step: timedelta,
    timestamp_format: str,
) -> list[dict[str, Any]]:
    sparse_items = sparse_series if isinstance(sparse_series, list) else []
    sparse_by_timestamp = {
        item.get("timestamp"): item
        for item in sparse_items
        if isinstance(item, dict) and isinstance(item.get("timestamp"), str)
    }

    result: list[dict[str, Any]] = []
    current = _floor_time_for_format(start_time, timestamp_format)
    while current <= end_time:
        timestamp = current.strftime(timestamp_format)
        item = sparse_by_timestamp.get(timestamp)
        if isinstance(item, dict):
            result.append(item)
        else:
            result.append(
                {
                    "timestamp": timestamp,
                    "online_seconds": 0.0,
                    "requests": 0,
                    "cost": 0.0,
                    "tokens": 0,
                }
            )
        current += step
    return result


def _floor_time_for_format(value: datetime, timestamp_format: str) -> datetime:
    if "%H" in timestamp_format:
        return value.replace(minute=0, second=0, microsecond=0)
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _is_empty_time_series_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return (
        int(item.get("requests") or 0) == 0
        and float(item.get("cost") or 0.0) == 0.0
        and int(item.get("tokens") or 0) == 0
        and float(item.get("online_seconds") or 0.0) == 0.0
    )


def _cache_hit_tokens_expression():
    """只聚合启用了 Prompt Cache 的命中 token。"""
    return case(
        (
            col(ModelUsage.prompt_cache_enabled).is_(True),
            func.max(col(ModelUsage.prompt_cache_hit_tokens), 0),
        ),
        else_=0,
    )


def _cache_miss_tokens_expression():
    """按详细统计相同口径补全供应商未返回的缓存未命中 token。"""
    prompt_tokens = col(ModelUsage.prompt_tokens)
    hit_tokens = func.max(col(ModelUsage.prompt_cache_hit_tokens), 0)
    miss_tokens = func.max(col(ModelUsage.prompt_cache_miss_tokens), 0)
    normalized_miss_tokens = case(
        (miss_tokens > 0, miss_tokens),
        (
            hit_tokens > 0,
            case((prompt_tokens > hit_tokens, prompt_tokens - hit_tokens), else_=0),
        ),
        (prompt_tokens > 0, prompt_tokens),
        else_=0,
    )
    return case(
        (col(ModelUsage.prompt_cache_enabled).is_(True), normalized_miss_tokens),
        else_=0,
    )


def _calculate_cache_hit_rate(hit_tokens: Any, miss_tokens: Any) -> float | None:
    """计算缓存命中率；没有可统计缓存 token 时返回 None。"""
    normalized_hit_tokens = int(hit_tokens or 0)
    normalized_miss_tokens = int(miss_tokens or 0)
    cache_token_total = normalized_hit_tokens + normalized_miss_tokens
    if cache_token_total <= 0:
        return None
    return normalized_hit_tokens / cache_token_total


def _normalize_cache_tokens(
    prompt_tokens: int,
    cache_enabled: bool,
    hit_tokens: int,
    miss_tokens: int,
) -> tuple[int, int]:
    """规范化单条调用的缓存 token，供最近活动展示使用。"""
    if not cache_enabled:
        return 0, 0
    normalized_hit_tokens = max(hit_tokens, 0)
    normalized_miss_tokens = max(miss_tokens, 0)
    if normalized_miss_tokens == 0 and normalized_hit_tokens > 0:
        normalized_miss_tokens = max(prompt_tokens - normalized_hit_tokens, 0)
    if normalized_hit_tokens + normalized_miss_tokens == 0 and prompt_tokens > 0:
        normalized_miss_tokens = prompt_tokens
    return normalized_hit_tokens, normalized_miss_tokens


async def get_summary_statistics(
    start_time: datetime, end_time: datetime, *, usage_items: list[Any] | None = None,
) -> StatisticsSummary:
    """获取指定时间范围内的摘要统计数据。"""
    return await asyncio.to_thread(_get_summary_statistics_sync, start_time, end_time, usage_items)


def _get_summary_statistics_sync(
    start_time: datetime, end_time: datetime, usage_items: list[Any] | None = None,
) -> StatisticsSummary:
    """在线程中同步查询指定时间范围内的摘要统计数据。"""
    summary = StatisticsSummary(
        total_requests=0,
        total_cost=0.0,
        total_tokens=0,
        input_tokens=0,
        output_tokens=0,
        cache_hit_tokens=0,
        cache_miss_tokens=0,
        cache_hit_rate=None,
        core_cache_hit_tokens=0,
        core_cache_miss_tokens=0,
        core_cache_hit_rate=None,
        online_time=0.0,
        total_messages=0,
        total_replies=0,
        avg_response_time=0.0,
        cost_per_hour=0.0,
        tokens_per_hour=0.0,
    )

    if usage_items is not None:
        totals = _usage_totals(usage_items)
        result = (
            totals["total_requests"], totals["total_cost"], totals["input_tokens"], totals["output_tokens"],
            totals["cache_hit_tokens"], totals["cache_miss_tokens"], totals["core_cache_hit_tokens"],
            totals["core_cache_miss_tokens"], totals["avg_response_time"],
        )
    else:
        result = _summary_usage_row(start_time, end_time)
    _apply_summary_usage(summary, result)
    _apply_summary_activity(summary, start_time, end_time)
    return summary


def _summary_usage_row(start_time: datetime, end_time: datetime) -> Any:
    with get_db_session(auto_commit=False) as session:
        cache_hit_tokens_expr = _cache_hit_tokens_expression()
        cache_miss_tokens_expr = _cache_miss_tokens_expression()
        is_core_task = col(ModelUsage.task_name) == "planner"
        statement = _select(
            func.count().label("total_requests"),
            func.sum(col(ModelUsage.cost)).label("total_cost"),
            func.sum(col(ModelUsage.prompt_tokens)).label("input_tokens"),
            func.sum(col(ModelUsage.completion_tokens)).label("output_tokens"),
            func.sum(cache_hit_tokens_expr).label("cache_hit_tokens"),
            func.sum(cache_miss_tokens_expr).label("cache_miss_tokens"),
            func.sum(case((is_core_task, cache_hit_tokens_expr), else_=0)).label("core_cache_hit_tokens"),
            func.sum(case((is_core_task, cache_miss_tokens_expr), else_=0)).label("core_cache_miss_tokens"),
            func.avg(col(ModelUsage.time_cost)).label("avg_response_time"),
        ).where(col(ModelUsage.timestamp) >= start_time, col(ModelUsage.timestamp) <= end_time)
        return session.exec(statement).first()


def _apply_summary_usage(summary: StatisticsSummary, result: Any) -> None:
    if result:
        (
            total_requests,
            total_cost,
            input_tokens,
            output_tokens,
            cache_hit_tokens,
            cache_miss_tokens,
            core_cache_hit_tokens,
            core_cache_miss_tokens,
            avg_response_time,
        ) = result
        summary.total_requests = total_requests or 0
        summary.total_cost = float(total_cost or 0.0)
        summary.input_tokens = int(input_tokens or 0)
        summary.output_tokens = int(output_tokens or 0)
        summary.total_tokens = summary.input_tokens + summary.output_tokens
        summary.cache_hit_tokens = int(cache_hit_tokens or 0)
        summary.cache_miss_tokens = int(cache_miss_tokens or 0)
        summary.cache_hit_rate = _calculate_cache_hit_rate(
            summary.cache_hit_tokens,
            summary.cache_miss_tokens,
        )
        summary.core_cache_hit_tokens = int(core_cache_hit_tokens or 0)
        summary.core_cache_miss_tokens = int(core_cache_miss_tokens or 0)
        summary.core_cache_hit_rate = _calculate_cache_hit_rate(
            summary.core_cache_hit_tokens,
            summary.core_cache_miss_tokens,
        )
        summary.avg_response_time = float(avg_response_time or 0.0)


def _apply_summary_activity(summary: StatisticsSummary, start_time: datetime, end_time: datetime) -> None:
    with get_db_session(auto_commit=False) as session:
        statement = select(OnlineTime).where(
            or_(
                col(OnlineTime.start_timestamp) >= start_time,
                col(OnlineTime.end_timestamp) >= start_time,
            )
        )
        online_records = session.exec(statement).all()

    for record in online_records:
        start = max(record.start_timestamp, start_time)
        end = min(record.end_timestamp, end_time)
        if end > start:
            summary.online_time += (end - start).total_seconds()

    summary.total_messages = count_messages(
        start_time=start_time.timestamp(), end_time=end_time.timestamp(), time_field="statistics_time"
    )
    summary.total_replies = count_messages(
        start_time=start_time.timestamp(),
        end_time=end_time.timestamp(),
        has_reply_to=True,
        time_field="statistics_time",
    )

    if summary.online_time > 0:
        online_hours = summary.online_time / 3600.0
        summary.cost_per_hour = summary.total_cost / online_hours
        summary.tokens_per_hour = summary.total_tokens / online_hours


def fetch_window_usage_totals(start_time: datetime, end_time: datetime, *, usage_hourly: Any = None) -> Dict[str, Any]:
    """汇总 [start_time, end_time) 内的模型调用与在线时长，供详细统计计算上一周期环比。"""
    usage_items = _window_usage_items(start_time, end_time, False, usage_hourly)
    with get_db_session(auto_commit=False) as session:
        usage_row = None
        if usage_items is None:
            usage_row = session.exec(
                _select(
                    func.count().label("total_requests"),
                    func.sum(col(ModelUsage.cost)).label("total_cost"),
                    func.sum(col(ModelUsage.prompt_tokens)).label("input_tokens"),
                    func.sum(col(ModelUsage.completion_tokens)).label("output_tokens"),
                    func.sum(_cache_hit_tokens_expression()).label("cache_hit_tokens"),
                    func.sum(_cache_miss_tokens_expression()).label("cache_miss_tokens"),
                ).where(col(ModelUsage.timestamp) >= start_time, col(ModelUsage.timestamp) < end_time)
            ).one()
        online_records = session.exec(
            select(OnlineTime).where(
                col(OnlineTime.end_timestamp) >= start_time,
                col(OnlineTime.start_timestamp) < end_time,
            )
        ).all()

    online_time = 0.0
    for record in online_records:
        overlap_start = max(record.start_timestamp, start_time)
        overlap_end = min(record.end_timestamp, end_time)
        if overlap_end > overlap_start:
            online_time += (overlap_end - overlap_start).total_seconds()

    if usage_items is not None:
        totals = _usage_totals(usage_items)
        row = tuple(totals[name] for name in (
            "total_requests", "total_cost", "input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens",
        ))
    elif usage_row is None:
        raise RuntimeError("用量汇总查询未返回结果")
    else:
        row = usage_row
    total_requests, total_cost, input_tokens, output_tokens, cache_hit_tokens, cache_miss_tokens = row
    return {
        "total_requests": int(total_requests or 0),
        "total_cost": float(total_cost or 0.0),
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cache_hit_tokens": int(cache_hit_tokens or 0),
        "cache_miss_tokens": int(cache_miss_tokens or 0),
        "online_time": online_time,
    }


async def get_model_statistics(
    start_time: datetime, end_time: datetime | None = None, *, usage_items: list[Any] | None = None,
) -> List[ModelStatistics]:
    """获取指定时间范围内的模型统计数据。"""
    return await asyncio.to_thread(_get_model_statistics_sync, start_time, end_time, usage_items)


def _model_statistics_from_items(usage_items: list[Any]) -> List[ModelStatistics]:
    grouped: dict[str, list[float]] = {}
    for _timestamp, key, metrics in usage_items:
        totals = grouped.setdefault(key.model_name, [0, 0.0, 0, 0, 0, 0, 0, 0.0])
        totals[0] += metrics[0]
        totals[1] += metrics[5]
        totals[2] += metrics[1]
        totals[3] += metrics[2]
        totals[4] += metrics[3]
        totals[5] += metrics[4]
        totals[6] += metrics[9]
        totals[7] += metrics[10]
    ranked = sorted(grouped.items(), key=lambda item: (-item[1][0], item[0]))[:10]
    return [
        ModelStatistics(
            model_name=model_name,
            request_count=int(totals[0]),
            total_cost=float(totals[1]),
            total_tokens=int(totals[2]) + int(totals[3]),
            input_tokens=int(totals[2]),
            output_tokens=int(totals[3]),
            cache_hit_tokens=int(totals[4]),
            cache_miss_tokens=int(totals[5]),
            cache_hit_rate=_calculate_cache_hit_rate(totals[4], totals[5]),
            avg_response_time=float(totals[7] / totals[6]) if totals[6] else 0.0,
        )
        for model_name, totals in ranked
    ]


def _get_model_statistics_sync(
    start_time: datetime, end_time: datetime | None = None, usage_items: list[Any] | None = None,
) -> List[ModelStatistics]:
    """在线程中同步查询指定时间范围内的模型统计数据。"""
    if usage_items is not None:
        return _model_statistics_from_items(usage_items)
    model_name_expr = func.coalesce(col(ModelUsage.model_assign_name), col(ModelUsage.model_name), "unknown")
    cache_hit_tokens_expr = _cache_hit_tokens_expression()
    cache_miss_tokens_expr = _cache_miss_tokens_expression()
    statement = (
        _select(
            model_name_expr.label("model_name"),
            func.count().label("request_count"),
            func.sum(col(ModelUsage.cost)).label("total_cost"),
            func.sum(col(ModelUsage.prompt_tokens)).label("input_tokens"),
            func.sum(col(ModelUsage.completion_tokens)).label("output_tokens"),
            func.sum(cache_hit_tokens_expr).label("cache_hit_tokens"),
            func.sum(cache_miss_tokens_expr).label("cache_miss_tokens"),
            func.avg(col(ModelUsage.time_cost)).label("avg_response_time"),
        )
        .where(col(ModelUsage.timestamp) >= start_time)
        .group_by(model_name_expr)
        # 调用次数相同时按模型名排序，结果稳定，也与小时汇总的计算方式一致
        .order_by(desc(func.count()), model_name_expr)
        .limit(10)
    )
    if end_time is not None:
        statement = statement.where(col(ModelUsage.timestamp) <= end_time)

    with get_db_session(auto_commit=False) as session:
        rows = session.exec(statement).all()

    return [
        ModelStatistics(
            model_name=row[0] or "unknown",
            request_count=int(row[1] or 0),
            total_cost=float(row[2] or 0.0),
            total_tokens=int(row[3] or 0) + int(row[4] or 0),
            input_tokens=int(row[3] or 0),
            output_tokens=int(row[4] or 0),
            cache_hit_tokens=int(row[5] or 0),
            cache_miss_tokens=int(row[6] or 0),
            cache_hit_rate=_calculate_cache_hit_rate(row[5], row[6]),
            avg_response_time=float(row[7] or 0.0),
        )
        for row in rows
    ]


async def get_hourly_online_seconds(start_time: datetime, end_time: datetime) -> Dict[str, float]:
    """按小时聚合麦麦在线时间。"""
    return await asyncio.to_thread(_get_hourly_online_seconds_sync, start_time, end_time)


def _get_hourly_online_seconds_sync(start_time: datetime, end_time: datetime) -> Dict[str, float]:
    """在线程中查询在线区间，并拆分到对应的小时桶。"""
    statement = select(OnlineTime.start_timestamp, OnlineTime.end_timestamp).where(
        col(OnlineTime.start_timestamp) <= end_time,
        col(OnlineTime.end_timestamp) >= start_time,
    )
    with get_db_session(auto_commit=False) as session:
        online_intervals = session.exec(statement).all()

    clipped_intervals = sorted(
        (
            max(record_start, start_time),
            min(record_end, end_time),
        )
        for record_start, record_end in online_intervals
        if min(record_end, end_time) > max(record_start, start_time)
    )
    merged_intervals: list[tuple[datetime, datetime]] = []
    for interval_start, interval_end in clipped_intervals:
        if merged_intervals and interval_start <= merged_intervals[-1][1]:
            previous_start, previous_end = merged_intervals[-1]
            merged_intervals[-1] = (previous_start, max(previous_end, interval_end))
        else:
            merged_intervals.append((interval_start, interval_end))

    hourly_seconds: Dict[str, float] = {}
    for interval_start, interval_end in merged_intervals:
        current = interval_start
        while current < interval_end:
            hour_start = current.replace(minute=0, second=0, microsecond=0)
            next_hour = hour_start + timedelta(hours=1)
            segment_end = min(interval_end, next_hour)
            hour_key = hour_start.strftime("%Y-%m-%dT%H:00:00")
            hourly_seconds[hour_key] = hourly_seconds.get(hour_key, 0.0) + (
                segment_end - current
            ).total_seconds()
            current = segment_end

    return hourly_seconds


async def get_hourly_statistics(
    start_time: datetime, end_time: datetime, *, usage_items: list[Any] | None = None,
) -> List[TimeSeriesData]:
    """按小时聚合 LLM 请求、费用和 token。"""
    return await asyncio.to_thread(_get_hourly_statistics_sync, start_time, end_time, usage_items)


def _series_rows_from_items(usage_items: list[Any], label_format: str) -> dict[str, tuple]:
    """按时间标签分组，返回与 SQL 分组同形的行：(标签, 次数, 花费, 输入, 输出, 缓存命中, 缓存未命中)。"""
    grouped: dict[str, list[float]] = {}
    for timestamp, _key, metrics in usage_items:
        label = timestamp.strftime(label_format)
        totals = grouped.setdefault(label, [0, 0.0, 0, 0, 0, 0])
        totals[0] += metrics[0]
        totals[1] += metrics[5]
        totals[2] += metrics[1]
        totals[3] += metrics[2]
        totals[4] += metrics[3]
        totals[5] += metrics[4]
    return {label: (label, *totals) for label, totals in grouped.items()}


def _get_hourly_statistics_sync(
    start_time: datetime, end_time: datetime, usage_items: list[Any] | None = None,
) -> List[TimeSeriesData]:
    """在线程中同步执行按小时聚合。"""
    if usage_items is not None:
        return _hourly_series(start_time, end_time, _series_rows_from_items(usage_items, "%Y-%m-%dT%H:00:00"))
    hour_expr = func.strftime("%Y-%m-%dT%H:00:00", col(ModelUsage.timestamp))
    cache_hit_tokens_expr = _cache_hit_tokens_expression()
    cache_miss_tokens_expr = _cache_miss_tokens_expression()
    statement = (
        _select(
            hour_expr.label("hour"),
            func.count().label("requests"),
            func.sum(col(ModelUsage.cost)).label("cost"),
            func.sum(col(ModelUsage.prompt_tokens)).label("input_tokens"),
            func.sum(col(ModelUsage.completion_tokens)).label("output_tokens"),
            func.sum(cache_hit_tokens_expr).label("cache_hit_tokens"),
            func.sum(cache_miss_tokens_expr).label("cache_miss_tokens"),
        )
        .where(col(ModelUsage.timestamp) >= start_time, col(ModelUsage.timestamp) <= end_time)
        .group_by(hour_expr)
    )

    with get_db_session(auto_commit=False) as session:
        rows = session.exec(statement).all()
    return _hourly_series(start_time, end_time, {row[0]: row for row in rows})


def _hourly_series(start_time: datetime, end_time: datetime, data_dict: dict) -> List[TimeSeriesData]:
    result = []
    current = start_time.replace(minute=0, second=0, microsecond=0)
    while current <= end_time:
        hour_str = current.strftime("%Y-%m-%dT%H:00:00")
        if hour_str in data_dict:
            row = data_dict[hour_str]
            result.append(
                TimeSeriesData(
                    timestamp=hour_str,
                    online_seconds=0.0,
                    requests=row[1] or 0,
                    cost=float(row[2] or 0.0),
                    tokens=int(row[3] or 0) + int(row[4] or 0),
                    input_tokens=int(row[3] or 0),
                    output_tokens=int(row[4] or 0),
                    cache_hit_tokens=int(row[5] or 0),
                    cache_miss_tokens=int(row[6] or 0),
                )
            )
        else:
            result.append(TimeSeriesData(timestamp=hour_str, online_seconds=0.0, requests=0, cost=0.0, tokens=0))
        current += timedelta(hours=1)

    return result


async def get_daily_statistics(
    start_time: datetime, end_time: datetime, *, usage_items: list[Any] | None = None,
) -> List[TimeSeriesData]:
    """按天聚合 LLM 请求、费用和 token。"""
    return await asyncio.to_thread(_get_daily_statistics_sync, start_time, end_time, usage_items)


def _get_daily_statistics_sync(
    start_time: datetime, end_time: datetime, usage_items: list[Any] | None = None,
) -> List[TimeSeriesData]:
    """在线程中同步执行按天聚合。"""
    if usage_items is not None:
        return _daily_series(start_time, end_time, _series_rows_from_items(usage_items, "%Y-%m-%dT00:00:00"))
    day_expr = func.strftime("%Y-%m-%dT00:00:00", col(ModelUsage.timestamp))
    cache_hit_tokens_expr = _cache_hit_tokens_expression()
    cache_miss_tokens_expr = _cache_miss_tokens_expression()
    statement = (
        _select(
            day_expr.label("day"),
            func.count().label("requests"),
            func.sum(col(ModelUsage.cost)).label("cost"),
            func.sum(col(ModelUsage.prompt_tokens)).label("input_tokens"),
            func.sum(col(ModelUsage.completion_tokens)).label("output_tokens"),
            func.sum(cache_hit_tokens_expr).label("cache_hit_tokens"),
            func.sum(cache_miss_tokens_expr).label("cache_miss_tokens"),
        )
        .where(col(ModelUsage.timestamp) >= start_time, col(ModelUsage.timestamp) <= end_time)
        .group_by(day_expr)
    )

    with get_db_session(auto_commit=False) as session:
        rows = session.exec(statement).all()
    return _daily_series(start_time, end_time, {row[0]: row for row in rows})


def _daily_series(start_time: datetime, end_time: datetime, data_dict: dict) -> List[TimeSeriesData]:
    result = []
    current = start_time.replace(hour=0, minute=0, second=0, microsecond=0)
    while current <= end_time:
        day_str = current.strftime("%Y-%m-%dT00:00:00")
        if day_str in data_dict:
            row = data_dict[day_str]
            result.append(
                TimeSeriesData(
                    timestamp=day_str,
                    online_seconds=0.0,
                    requests=row[1] or 0,
                    cost=float(row[2] or 0.0),
                    tokens=int(row[3] or 0) + int(row[4] or 0),
                    input_tokens=int(row[3] or 0),
                    output_tokens=int(row[4] or 0),
                    cache_hit_tokens=int(row[5] or 0),
                    cache_miss_tokens=int(row[6] or 0),
                )
            )
        else:
            result.append(TimeSeriesData(timestamp=day_str, online_seconds=0.0, requests=0, cost=0.0, tokens=0))
        current += timedelta(days=1)

    return result


async def get_recent_activity(
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """获取指定时间范围内最近的 LLM 调用记录。"""
    return await asyncio.to_thread(_get_recent_activity_sync, start_time, end_time, limit)


def _get_recent_activity_sync(
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """在线程中同步查询指定时间范围内最近的 LLM 调用记录。"""
    with get_db_session(auto_commit=False) as session:
        statement = select(ModelUsage)
        if start_time is not None:
            statement = statement.where(col(ModelUsage.timestamp) >= start_time)
        if end_time is not None:
            statement = statement.where(col(ModelUsage.timestamp) <= end_time)
        statement = statement.order_by(desc(col(ModelUsage.timestamp))).limit(limit)
        records = session.exec(statement).all()

    activities = []
    for record in records:
        input_tokens = record.prompt_tokens
        output_tokens = record.completion_tokens
        cache_hit_tokens, cache_miss_tokens = _normalize_cache_tokens(
            prompt_tokens=input_tokens,
            cache_enabled=record.prompt_cache_enabled,
            hit_tokens=record.prompt_cache_hit_tokens,
            miss_tokens=record.prompt_cache_miss_tokens,
        )
        activities.append(
            {
                "timestamp": record.timestamp.isoformat(),
                "model": record.model_assign_name or record.model_name,
                "request_type": record.request_type,
                "tokens": input_tokens + output_tokens,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_hit_tokens": cache_hit_tokens,
                "cache_miss_tokens": cache_miss_tokens,
                "cost": record.cost or 0.0,
                "time_cost": record.time_cost or 0.0,
                "status": None,
            }
        )

    return activities


def fetch_online_time_since(query_start_time: datetime) -> list[tuple[datetime, datetime]]:
    """获取指定时间之后仍有覆盖的在线时间区间。"""
    with get_db_session(auto_commit=False) as session:
        statement = select(OnlineTime).where(col(OnlineTime.end_timestamp) >= query_start_time)
        records = session.exec(statement).all()
        return [(record.start_timestamp, record.end_timestamp) for record in records]


def fetch_model_usage_since(
    query_start_time: datetime,
    batch_size: int = MODEL_USAGE_BATCH_SIZE,
) -> Iterator[dict[str, object]]:
    """分批获取指定时间之后的 LLM 使用记录，避免一次性物化全部明细。"""
    if batch_size <= 0:
        raise ValueError("batch_size 必须大于 0")

    with get_db_session(auto_commit=False) as session:
        bounds = session.exec(
            select(func.min(col(ModelUsage.id)), func.max(col(ModelUsage.id))).where(
                col(ModelUsage.timestamp) >= query_start_time
            )
        ).first()
    if bounds is None:
        return
    min_id, max_id = bounds[0], bounds[1]
    if not isinstance(min_id, int) or not isinstance(max_id, int):
        return

    last_id = min_id - 1
    while last_id < max_id:
        with get_db_session(auto_commit=False) as session:
            statement = (
                _select(
                    col(ModelUsage.id),
                    col(ModelUsage.timestamp),
                    col(ModelUsage.request_type),
                    col(ModelUsage.model_api_provider_name),
                    col(ModelUsage.model_assign_name),
                    col(ModelUsage.model_name),
                    col(ModelUsage.session_id),
                    col(ModelUsage.prompt_tokens),
                    col(ModelUsage.completion_tokens),
                    col(ModelUsage.prompt_cache_enabled),
                    col(ModelUsage.prompt_cache_hit_tokens),
                    col(ModelUsage.prompt_cache_miss_tokens),
                    col(ModelUsage.cost),
                    col(ModelUsage.time_cost),
                    col(ModelUsage.task_name),
                )
                .where(
                    col(ModelUsage.timestamp) >= query_start_time,
                    col(ModelUsage.id) > last_id,
                    col(ModelUsage.id) <= max_id,
                )
                .order_by(col(ModelUsage.id))
                .limit(batch_size)
            )
            records = session.exec(statement).all()
        if not records:
            return

        for record in records:
            yield {
                "timestamp": record[1],
                "request_type": record[2],
                "model_api_provider_name": record[3],
                "model_assign_name": record[4],
                "model_name": record[5],
                "session_id": record[6],
                "prompt_tokens": record[7],
                "completion_tokens": record[8],
                "prompt_cache_enabled": record[9],
                "prompt_cache_hit_tokens": record[10],
                "prompt_cache_miss_tokens": record[11],
                "cost": record[12],
                "time_cost": record[13],
                "task_name": record[14],
            }

        last_id = int(records[-1][0])


def fetch_model_duration_aggregates_since(query_start_time: datetime) -> list[dict[str, object]]:
    """在数据库内聚合指定时间之后的模型耗时统计。"""
    with get_db_session(auto_commit=False) as session:
        statement = (
            _select(
                col(ModelUsage.request_type),
                col(ModelUsage.model_api_provider_name),
                col(ModelUsage.model_assign_name),
                col(ModelUsage.model_name),
                func.count().label("request_count"),
                func.sum(col(ModelUsage.time_cost)).label("time_cost_sum"),
                func.sum(col(ModelUsage.time_cost) * col(ModelUsage.time_cost)).label("time_cost_sq_sum"),
                col(ModelUsage.task_name),
            )
            .where(
                col(ModelUsage.timestamp) >= query_start_time,
                col(ModelUsage.time_cost) > 0,
            )
            .group_by(
                col(ModelUsage.task_name),
                col(ModelUsage.request_type),
                col(ModelUsage.model_api_provider_name),
                col(ModelUsage.model_assign_name),
                col(ModelUsage.model_name),
            )
        )
        records = session.exec(statement).all()

    return [
        {
            "request_type": record[0],
            "model_api_provider_name": record[1],
            "model_assign_name": record[2],
            "model_name": record[3],
            "count": int(record[4] or 0),
            "sum": float(record[5] or 0.0),
            "sum_sq": float(record[6] or 0.0),
            "task_name": record[7],
        }
        for record in records
    ]


class StatisticsMessageRow(NamedTuple):
    """统计任务所需的消息行投影。

    仅保留统计实际使用的字段：整实体 select(Messages) 会在消息量达到
    数十万条时把全部列（含 raw_content 二进制与 additional_config 长文本）
    物化为 ORM 实例，造成内存暴增。
    """

    timestamp: datetime
    platform: str
    user_id: str
    group_id: str | None
    group_name: str | None
    user_nickname: str | None
    received_at: datetime | None = None

    @property
    def statistics_time(self) -> datetime:
        """新入站按接收时间分桶；旧记录、出站仍保留历史消息计数。"""
        return self.received_at if self.received_at is not None else self.timestamp


def iter_messages_since(
    query_start_time: datetime, batch_size: int = 1000,
) -> Iterator[StatisticsMessageRow]:
    """单次查询、分批读取统计所需字段，不物化全部消息明细。"""
    if batch_size <= 0:
        raise ValueError("batch_size 必须大于 0")
    with get_db_session(auto_commit=False) as session:
        statement = _select(
            col(Messages.timestamp),
            col(Messages.platform),
            col(Messages.user_id),
            col(Messages.group_id),
            col(Messages.group_name),
            col(Messages.user_nickname),
            col(Messages.received_at),
        ).where(message_time_expression("statistics_time") >= query_start_time)
        for batch in session.exec(statement.execution_options(yield_per=batch_size)).partitions(batch_size):
            for row in batch:
                yield StatisticsMessageRow(*row)


def fetch_tool_records_since(query_start_time: datetime) -> list[ToolRecord]:
    """获取指定时间之后的工具调用记录。"""
    with get_db_session(auto_commit=False) as session:
        statement = select(ToolRecord).where(col(ToolRecord.timestamp) >= query_start_time)
        return list(session.exec(statement).all())


def get_earliest_statistics_time(fallback_time: datetime) -> datetime:
    """获取统计数据中最早的记录时间。"""
    try:
        with get_db_session(auto_commit=False) as session:
            start_times = [
                session.exec(select(func.min(ModelUsage.timestamp))).first(),
                session.exec(select(func.min(message_time_expression("statistics_time")))).first(),
                session.exec(select(func.min(OnlineTime.start_timestamp))).first(),
                session.exec(select(func.min(ToolRecord.timestamp))).first(),
            ]
    except Exception as e:
        logger.warning(f"获取全量统计起始时间失败，将使用回退时间: {e}")
        return fallback_time

    valid_start_times = [item for item in start_times if isinstance(item, datetime)]
    if valid_start_times:
        return min(valid_start_times)
    return fallback_time
