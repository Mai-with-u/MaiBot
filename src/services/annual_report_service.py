"""年度报告聚合与单飞缓存服务。"""

from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from sqlalchemy import func, text
from sqlalchemy.sql.dml import UpdateBase
from sqlmodel import Session, col, select
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, cast

import asyncio
import json
import math
import msgpack
import re
import threading

from src.A_memorix.host_service import a_memorix_host_service
from src.chat.message_receive.chat_manager import chat_manager
from src.common.data_models.llm_service_data_models import LLMGenerationOptions, LLMResponseResult
from src.common.data_models.person_info_data_model import parse_group_cardname_json
from src.common.database.database import get_db_session
from src.common.database.database_model import (
    ChatSession,
    Images,
    ImageType,
    Individual,
    Jargon,
    JargonLearningRecord,
    ModelUsage,
    OnlineTime,
    PersonInfo,
    StatisticsAggregationCursor,
    StatisticsToolHourly,
)
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.prompt_i18n import load_prompt
from src.config.config import Config, ModelConfig, config_manager
from src.core.local_operator import LOCAL_PLATFORM_BOT_IDS
from src.desktop_pet.service import desktop_pet_service
from src.desktop_pet.skins import BUILTIN as BUILTIN_PET_SKIN, find_skin
from src.learners import expression_review_store
from src.llm_models.payload_content.context_item import (
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    FunctionCallItem,
    FunctionCallOutputItem,
    RoleType,
)
from src.llm_models.payload_content.tool_option import ToolCall, ToolDefinitionInput, ToolOption
from src.services import bot_account_service
from src.services.llm_service import LLMServiceClient
from src.services.memory_service import memory_service
from src.services.schedules.repository import read_schedule_items, schedules_directory
from src.services.statistics_cache_files import STATISTICS_CACHE_DIRECTORY, StatisticsCacheFile
from src.services.statistics_usage_hourly import CURSOR_SOURCE
from src.services.statistics_usage_rules import sum_merged_interval_seconds
from src.webui.routers import avatar as avatar_router
from src.webui.routers import memory as memory_router
from src.webui.routers.expression import decode_expression_session_id
from src.webui.schemas.annual_report import (
    AnnualOwnerMessageResponse,
    AnnualReportMetaResponse,
    AnnualReportResponse,
    BondItem,
    BotProfile,
    ComputeModelItem,
    ComputeSection,
    DailyHeatmapItem,
    DataCoverage,
    EcoSection,
    EcoToolItem,
    EmojisSection,
    ExpressionsSection,
    JargonsSection,
    MemoriesSection,
    MessageHighlight,
    MidnightMoment,
    NicknameChangerItem,
    OverviewSection,
    PersonaScoreItem,
    PersonaSection,
    ReportTier,
    ReviewEgg,
    RhythmSection,
    SeasonalMoment,
    SocialSection,
    SoulSection,
    TopChatItem,
    TopEmojiItem,
    TopExpressionItem,
    TopFriendItem,
    TopJargonGroup,
    TopJargonItem,
    YearSummaryItem,
)
from src.webui.services.chat_display_resolver import load_chat_sessions, session_display_name

logger = get_logger("annual_report_service")

ANNUAL_REPORT_CACHE_VERSION = 1
DEFAULT_FALLBACK_YEAR = 2026
LOCAL_PLATFORMS = frozenset({"webui", "internal", "bot_console", "maisaka_cli", *LOCAL_PLATFORM_BOT_IDS.keys()})
_CACHE_FILE_PATTERN = re.compile(r"^annual_report_(\d{4})(?:_local)?\.json$")
_SNIPPET_MAX_LEN = 80
_TOP_LIMIT = 5
# SQLite 3.45 等版本在 strftime() 中会将微秒级时间戳四舍五入到毫秒，导致 23:59:59.999999 进位到次日/次年；
# 统一截断到秒（YYYY-MM-DD HH:MM:SS）再做年/日/时/周几提取，确保与字符串半开区间边界一致。
_MESSAGE_TS_SECOND_EXPR = "substr(COALESCE(received_at, timestamp), 1, 19)"

_year_locks_guard = threading.Lock()
_year_locks: Dict[Tuple[Path, int], threading.Lock] = {}
_cache_files_guard = threading.Lock()
_cache_files: Dict[Tuple[Path, int, bool], StatisticsCacheFile] = {}


def _get_year_lock(year: int) -> threading.Lock:
    """按实例目录与年份获取单飞互斥锁。"""
    key = (get_instance_root().resolve(), year)
    with _year_locks_guard:
        lock = _year_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _year_locks[key] = lock
        return lock


def _get_cache_file(year: int, include_local: bool) -> StatisticsCacheFile:
    """获取指定年份对应的原子统计缓存文件句柄。"""
    root = get_instance_root().resolve()
    filename = f"annual_report_{year}_local.json" if include_local else f"annual_report_{year}.json"
    key = (root, year, include_local)
    with _cache_files_guard:
        cache_file = _cache_files.get(key)
        if cache_file is None:
            cache_file = StatisticsCacheFile(filename)
            _cache_files[key] = cache_file
        return cache_file


def _clear_runtime_caches() -> None:
    """清空内存中的单飞锁与缓存句柄映射（供测试隔离使用）。"""
    with _cache_files_guard:
        for cache_file in _cache_files.values():
            cache_file.clear_memory()
        _cache_files.clear()
    with _year_locks_guard:
        _year_locks.clear()


def _get_global_config() -> Optional[Config]:
    """安全读取已加载的全局配置，未初始化时返回 None。"""
    return config_manager.global_config


def _get_model_config() -> Optional[ModelConfig]:
    """安全读取已加载的模型配置，未初始化时返回 None。"""
    return config_manager.model_config


def _classify_tier(message_count: int) -> ReportTier:
    """根据消息总量划分年度报告展示分级。"""
    if message_count <= 0:
        return "empty"
    if message_count < 5000:
        return "starter"
    if message_count < 50000:
        return "light"
    return "full"


def _year_bounds(year: int) -> Tuple[datetime, datetime, str, str]:
    """构造半开年份区间 [YYYY-01-01 00:00:00, (YYYY+1)-01-01 00:00:00)。"""
    start = datetime(year, 1, 1, 0, 0, 0)
    end = datetime(year + 1, 1, 1, 0, 0, 0)
    return start, end, start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def _coerce_datetime(value: Any) -> Optional[datetime]:
    """将数据库返回的日期时间字符串或对象解析为 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text_value = str(value).strip()
    if not text_value:
        return None
    return datetime.fromisoformat(text_value)


def _format_iso_timestamp(value: Any) -> Optional[str]:
    dt = _coerce_datetime(value)
    return dt.isoformat(timespec="seconds") if dt is not None else None


def _format_date_only(value: Any) -> Optional[str]:
    dt = _coerce_datetime(value)
    return dt.strftime("%Y-%m-%d") if dt is not None else None


def _local_message_sql_predicate(alias: str = "mai_messages") -> str:
    """本地调试流识别口径：本地内置平台或 WebUI 虚拟群组。"""
    local_list = ", ".join(f"'{item}'" for item in sorted(LOCAL_PLATFORMS))
    return (
        f"(LOWER(TRIM(COALESCE({alias}.platform, ''))) IN ({local_list}) "
        f"OR COALESCE({alias}.group_id, '') LIKE 'webui\\_virtual\\_group\\_%' ESCAPE '\\')"
    )


def _migration_dedupe_sql(table_name: str, alias: Optional[str] = None) -> str:
    """排除在线聊天迁移复制到目标表的重复账本行，避免双重计数。"""
    target_table = alias or table_name
    return (
        "NOT EXISTS ("
        "SELECT 1 FROM chat_migration_copies AS migration "
        f"WHERE migration.table_name = '{table_name}' "
        f"AND migration.target_key = CAST({target_table}.id AS TEXT)"
        ")"
    )


def _is_local_session(chat_session: Optional[ChatSession]) -> bool:
    if chat_session is None:
        return False
    platform = str(chat_session.platform or "").strip().lower()
    group_id = str(chat_session.group_id or "").strip()
    return platform in LOCAL_PLATFORMS or group_id.startswith("webui_virtual_group_")


def _bot_account_pairs() -> Set[Tuple[str, str]]:
    """获取规范化后的当前 Bot 全平台账号集合。"""
    pairs: Set[Tuple[str, str]] = set()
    for platform, account_id in bot_account_service.get_all_bot_account_pairs():
        norm_platform = bot_account_service.normalize_platform(platform)
        norm_account = bot_account_service.normalize_account_id(account_id)
        if norm_platform and norm_account:
            pairs.add((norm_platform, norm_account))
    return pairs


def _bot_match_sql_and_params(
    bot_pairs: Set[Tuple[str, str]],
    *,
    alias: str = "",
) -> Tuple[str, Dict[str, Any]]:
    """构造无长度限制、防碰撞的 Bot 发送者 SQL 判定表达式。"""
    if not bot_pairs:
        return "0", {}
    prefix = f"{alias}." if alias else ""
    bot_keys = sorted(f"{platform}\x1f{account_id}" for platform, account_id in bot_pairs)
    expr = (
        f"(LOWER(TRIM(COALESCE({prefix}platform, ''))) || char(31) || TRIM(COALESCE({prefix}user_id, ''))) "
        "IN (SELECT value FROM json_each(:bot_keys_json))"
    )
    return expr, {"bot_keys_json": json.dumps(bot_keys, ensure_ascii=False)}


def _resolve_bot_profile(db_session: Session) -> BotProfile:
    """构建对外安全的 Bot 档案，不暴露裸 account_id。"""
    cfg = _get_global_config()
    nickname = (cfg.bot.nickname.strip() if cfg is not None else "") or "麦麦"

    bot_pairs = _bot_account_pairs()
    external_pairs = sorted(
        (platform, account_id)
        for platform, account_id in bot_pairs
        if platform not in LOCAL_PLATFORMS and account_id != "0"
    )

    avatar_url: Optional[str] = None
    if external_pairs:
        preferred_platform = bot_account_service.normalize_platform(cfg.bot.platform) if cfg is not None else ""
        chosen_pair = next(
            (pair for pair in external_pairs if pair[0] == preferred_platform),
            external_pairs[0],
        )
        avatar_url = avatar_router.build_webui_avatar_url(chosen_pair[0], chosen_pair[1])
    elif avatar_router._find_cached_avatar_path("internal", "self", "user") is not None:
        avatar_url = avatar_router.build_webui_avatar_url("internal", "self")

    observed_rows = db_session.exec(
        cast(
            UpdateBase,
            text(
                f"""
                SELECT DISTINCT LOWER(TRIM(COALESCE(platform, ''))) AS norm_platform
                FROM mai_messages
                WHERE message_id != 'notice'
                  AND TRIM(COALESCE(platform, '')) != ''
                  AND {_migration_dedupe_sql("mai_messages")}
                """
            ),
        )
    ).all()
    observed_platforms = {str(row[0]).strip() for row in observed_rows if row[0]}
    external_platforms = {platform for platform, _ in external_pairs} | {
        platform for platform in observed_platforms if platform not in LOCAL_PLATFORMS
    }
    if external_platforms:
        platforms = sorted(external_platforms)
    else:
        platforms = sorted(observed_platforms)

    return BotProfile(nickname=nickname, avatar_url=avatar_url, platforms=platforms)


def _scan_cached_years() -> List[int]:
    """扫描实例目录下已存在且格式有效的年度报告缓存年份。"""
    cache_dir = get_instance_root() / STATISTICS_CACHE_DIRECTORY
    if not cache_dir.is_dir():
        return []
    years: Set[int] = set()
    for path in cache_dir.iterdir():
        match = _CACHE_FILE_PATTERN.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _validate_cached_payload(payload) is not None:
            years.add(int(match.group(1)))
    return sorted(years, reverse=True)


def _validate_cached_payload(raw_payload: Any) -> Optional[AnnualReportResponse]:
    """校验磁盘缓存结构与版本，版本不匹配时视作未命中以触发重算。"""
    if not isinstance(raw_payload, dict):
        return None
    if raw_payload.get("version") != ANNUAL_REPORT_CACHE_VERSION:
        return None
    data = raw_payload.get("data")
    if not isinstance(data, dict):
        return None
    try:
        return AnnualReportResponse.model_validate(data)
    except Exception as exc:
        logger.warning(f"年度报告磁盘缓存校验失败，将重新聚合: {exc}")
        return None


def _has_module_error(report: AnnualReportResponse) -> bool:
    """任意可选子模块报错时不落盘缓存，保证后续请求可重试恢复。"""
    return any(
        status == "error"
        for status in (
            report.soul.emojis.status,
            report.soul.jargons.status,
            report.soul.expressions.status,
            report.soul.memories.status,
            report.compute.status,
            report.compute.eco.status,
        )
    )


def _current_date() -> date:
    """获取当前本地日期（独立封装以支持跨年窗口测试）。"""
    return date.today()


def _resolve_preferred_report_year(today: Optional[date] = None) -> int:
    """计算年度总结的目标年份：12 月总结当年，1–11 月总结刚结束的上一年，且不早于起始年。"""
    current_date = today or _current_date()
    target_year = current_date.year if current_date.month == 12 else current_date.year - 1
    return max(DEFAULT_FALLBACK_YEAR, target_year)


def _select_default_year(
    year_summaries: Sequence[YearSummaryItem],
    *,
    today: Optional[date] = None,
) -> int:
    """选择年度总结默认年份：1–11 月优先展示刚结束的上一年，12 月起切换为当年。"""
    current_date = today or _current_date()
    preferred_year = _resolve_preferred_report_year(current_date)
    real_items = [item for item in year_summaries if item.real_messages > 0]
    if any(item.year == preferred_year for item in real_items):
        return preferred_year
    non_future_real = next((item.year for item in real_items if item.year <= current_date.year), None)
    if non_future_real is not None:
        return non_future_real
    if real_items:
        return real_items[0].year
    if any(item.year == preferred_year for item in year_summaries):
        return preferred_year
    return year_summaries[0].year


def get_annual_report_meta() -> AnnualReportMetaResponse:
    """读取可用年份、各年消息分级与 Bot 基础档案。"""
    today = _current_date()
    preferred_year = _resolve_preferred_report_year(today)
    local_expr = _local_message_sql_predicate()
    dedupe_expr = _migration_dedupe_sql("mai_messages")
    with get_db_session(auto_commit=False) as session:
        rows = session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT
                        CAST(strftime('%Y', {_MESSAGE_TS_SECOND_EXPR}) AS INTEGER) AS yr,
                        COALESCE(SUM(CASE WHEN {local_expr} THEN 0 ELSE 1 END), 0) AS real_messages,
                        COALESCE(SUM(CASE WHEN {local_expr} THEN 1 ELSE 0 END), 0) AS local_messages
                    FROM mai_messages
                    WHERE message_id != 'notice'
                      AND COALESCE(received_at, timestamp) IS NOT NULL
                      AND {dedupe_expr}
                    GROUP BY yr
                    ORDER BY yr DESC
                    """
                ),
            )
        ).all()
        bot_profile = _resolve_bot_profile(session)

    year_summaries: List[YearSummaryItem] = []
    for row in rows:
        raw_year = row[0]
        if raw_year is None:
            continue
        year_val = int(raw_year)
        if not 2000 <= year_val <= 2100:
            continue
        real_count = int(row[1] or 0)
        local_count = int(row[2] or 0)
        year_summaries.append(
            YearSummaryItem(
                year=year_val,
                tier=_classify_tier(real_count),
                real_messages=real_count,
                local_messages=local_count,
            )
        )

    if not year_summaries:
        year_summaries = [
            YearSummaryItem(
                year=preferred_year,
                tier="empty",
                real_messages=0,
                local_messages=0,
            )
        ]

    available_years = [item.year for item in year_summaries]
    default_year = _select_default_year(year_summaries, today=today)

    return AnnualReportMetaResponse(
        available_years=available_years,
        default_year=default_year,
        cached_years=_scan_cached_years(),
        bot_profile=bot_profile,
        year_summaries=year_summaries,
    )


def get_annual_report(
    year: int,
    *,
    include_local: bool = False,
    refresh: bool = False,
) -> AnnualReportResponse:
    """获取指定年份的年度报告；受单飞锁保护并优先命中磁盘缓存。"""
    lock = _get_year_lock(year)
    with lock:
        cache_file = _get_cache_file(year, include_local)
        if not refresh:
            if not cache_file.path.exists():
                cache_file.clear_memory()
            cached_raw = cache_file.load()
            cached_report = _validate_cached_payload(cached_raw)
            if cached_report is not None:
                return cached_report.model_copy(update={"from_cache": True})

        report = _compute_annual_report(year=year, include_local=include_local)
        if not _has_module_error(report):
            stored_copy = report.model_copy(update={"from_cache": True})
            cache_file.save(
                {
                    "version": ANNUAL_REPORT_CACHE_VERSION,
                    "data": stored_copy.model_dump(mode="json"),
                }
            )
        return report


def _build_snippet(raw_text: Optional[str]) -> str:
    collapsed = " ".join(str(raw_text or "").split()).strip()
    if not collapsed:
        return "[互动消息]"
    if len(collapsed) <= _SNIPPET_MAX_LEN:
        return collapsed
    return collapsed[: _SNIPPET_MAX_LEN - 3] + "..."


def _resolve_session_names(
    session_ids: Sequence[str],
    db_session: Session,
    *,
    bot_pairs: Set[Tuple[str, str]],
    chat_sessions_by_id: Optional[Dict[str, ChatSession]] = None,
    fallback_hints: Optional[Mapping[str, Tuple[bool, Optional[str]]]] = None,
) -> Dict[str, str]:
    """按 chat_manager -> ChatSession -> 非 Bot 消息回退顺序解析聊天展示名，绝不裸露 session_id。"""
    unique_ids = list(dict.fromkeys(sid for sid in session_ids if sid))
    if not unique_ids:
        return {}

    resolved: Dict[str, str] = {}
    pending: List[str] = []
    for session_id in unique_ids:
        name = chat_manager.get_session_name(session_id)
        if name and name.strip() and name.strip() != session_id:
            resolved[session_id] = name.strip()
        else:
            pending.append(session_id)

    if not pending:
        return resolved

    sessions_map = chat_sessions_by_id if chat_sessions_by_id is not None else load_chat_sessions(pending, db_session)
    is_bot_expr, bot_params = _bot_match_sql_and_params(bot_pairs, alias="inner_m")
    latest_non_bot: Dict[str, Dict[str, Optional[str]]] = {}
    rows = db_session.exec(
        cast(
            UpdateBase,
            text(
                f"""
                SELECT m.session_id, m.group_id, m.group_name, m.user_id, m.user_cardname, m.user_nickname
                FROM json_each(:ids_json) AS target
                JOIN mai_messages AS m ON m.id = (
                    SELECT inner_m.id
                    FROM mai_messages AS inner_m
                    WHERE inner_m.session_id = target.value
                      AND inner_m.message_id != 'notice'
                      AND NOT ({is_bot_expr})
                    ORDER BY COALESCE(inner_m.received_at, inner_m.timestamp) DESC, inner_m.id DESC
                    LIMIT 1
                )
                """
            ),
        ),
        params={"ids_json": json.dumps(pending, ensure_ascii=False), **bot_params},
    ).all()
    for row in rows:
        latest_non_bot[str(row[0])] = {
            "group_id": row[1],
            "group_name": row[2],
            "user_id": row[3],
            "user_cardname": row[4],
            "user_nickname": row[5],
        }

    for session_id in pending:
        chat_session = sessions_map.get(session_id)
        latest_identity = latest_non_bot.get(session_id)
        if chat_session is not None:
            candidate = session_display_name(chat_session, latest_identity=latest_identity)
            if candidate and candidate != session_id:
                resolved[session_id] = candidate
                continue
        if latest_identity is not None:
            group_id = str(latest_identity.get("group_id") or "").strip()
            group_name = str(latest_identity.get("group_name") or "").strip()
            if group_id:
                resolved[session_id] = group_name or f"群聊{group_id}"
                continue
            private_name = str(
                latest_identity.get("user_cardname")
                or latest_identity.get("user_nickname")
                or (f"用户{latest_identity.get('user_id')}" if latest_identity.get("user_id") else "")
            ).strip()
            if private_name:
                resolved[session_id] = f"{private_name}的私聊"
                continue
        hint_is_group, hint_group_name = (fallback_hints or {}).get(session_id, (False, None))
        if hint_group_name and hint_group_name.strip():
            resolved[session_id] = hint_group_name.strip()
        else:
            resolved[session_id] = "群聊会话" if hint_is_group else "私聊好友"

    return resolved


def _compute_streaks(sorted_day_strings: Sequence[str]) -> Tuple[int, Optional[str], Optional[str]]:
    """对已排序日期键做线性扫描，求最长连续活跃天数与起止日期。"""
    if not sorted_day_strings:
        return 0, None, None

    best_len = 0
    best_start: Optional[date] = None
    best_end: Optional[date] = None
    cur_len = 0
    cur_start: Optional[date] = None
    prev_day: Optional[date] = None

    for day_str in sorted_day_strings:
        current = date.fromisoformat(day_str)
        if prev_day is not None and current == prev_day + timedelta(days=1):
            cur_len += 1
        else:
            cur_len = 1
            cur_start = current
        if cur_len > best_len:
            best_len = cur_len
            best_start = cur_start
            best_end = current
        prev_day = current

    return (
        best_len,
        best_start.isoformat() if best_start is not None else None,
        best_end.isoformat() if best_end is not None else None,
    )


def _compute_annual_report(*, year: int, include_local: bool) -> AnnualReportResponse:
    """执行指定年份的全量聚合查询并构建年度报告。"""
    year_start, next_year, year_start_str, next_year_str = _year_bounds(year)
    bot_pairs = _bot_account_pairs()
    is_bot_expr, bot_params = _bot_match_sql_and_params(bot_pairs)
    local_expr = _local_message_sql_predicate()
    dedupe_msg = _migration_dedupe_sql("mai_messages")

    base_where_parts = [
        "message_id != 'notice'",
        "COALESCE(received_at, timestamp) >= :year_start",
        "COALESCE(received_at, timestamp) < :next_year",
        dedupe_msg,
    ]
    if not include_local:
        base_where_parts.append(f"NOT {local_expr}")
    base_where = " AND ".join(base_where_parts)
    time_params: Dict[str, Any] = {"year_start": year_start_str, "next_year": next_year_str}

    with get_db_session(auto_commit=False) as db_session:
        bot_profile = _resolve_bot_profile(db_session)

        # 1. 单遍汇总本年真实/本地消息数与核心标量（走 ix_mai_messages_statistics_time）
        filtered_cond = "1=1" if include_local else f"NOT {local_expr}"
        overview_row = db_session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT
                        COALESCE(SUM(CASE WHEN {local_expr} THEN 0 ELSE 1 END), 0) AS real_cnt,
                        COALESCE(SUM(CASE WHEN {local_expr} THEN 1 ELSE 0 END), 0) AS local_cnt,
                        COALESCE(SUM(CASE WHEN {filtered_cond} THEN 1 ELSE 0 END), 0) AS total_messages,
                        COALESCE(SUM(CASE WHEN {filtered_cond} AND {is_bot_expr} THEN 1 ELSE 0 END), 0) AS bot_replies,
                        COALESCE(SUM(CASE WHEN {filtered_cond} AND {is_bot_expr} AND COALESCE(is_notify, 0) = 0
                            THEN LENGTH(COALESCE(processed_plain_text, '')) ELSE 0 END), 0) AS bot_chars,
                        MIN(CASE WHEN {filtered_cond} THEN COALESCE(received_at, timestamp) ELSE NULL END) AS min_ts,
                        MAX(CASE WHEN {filtered_cond} THEN COALESCE(received_at, timestamp) ELSE NULL END) AS max_ts,
                        COALESCE(SUM(CASE WHEN {filtered_cond}
                            AND CAST(strftime('%H', {_MESSAGE_TS_SECOND_EXPR}) AS INTEGER) < 5
                            THEN 1 ELSE 0 END), 0) AS midnight_count
                    FROM mai_messages
                    WHERE message_id != 'notice'
                      AND COALESCE(received_at, timestamp) >= :year_start
                      AND COALESCE(received_at, timestamp) < :next_year
                      AND {dedupe_msg}
                    """
                ),
            ),
            params={**time_params, **bot_params},
        ).one()
        real_messages = int(overview_row[0] or 0)
        local_messages = int(overview_row[1] or 0)
        has_real_messages = real_messages > 0
        excluded_local_messages = 0 if include_local else local_messages
        total_messages = int(overview_row[2] or 0)
        bot_replies = int(overview_row[3] or 0)
        user_messages = max(0, total_messages - bot_replies)
        bot_chars = int(overview_row[4] or 0)
        messages_start = _format_iso_timestamp(overview_row[5])
        messages_end = _format_iso_timestamp(overview_row[6])
        midnight_count = int(overview_row[7] or 0)
        tier = _classify_tier(total_messages)

        # 2. 按日分布 + 月度 + 连续活跃天数 + 24x7 作息节律
        daily_rows = db_session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT
                        strftime('%Y-%m-%d', {_MESSAGE_TS_SECOND_EXPR}) AS day_str,
                        COUNT(*) AS cnt
                    FROM mai_messages
                    WHERE {base_where}
                    GROUP BY day_str
                    ORDER BY day_str ASC
                    """
                ),
            ),
            params=time_params,
        ).all()
        daily_heatmap: List[DailyHeatmapItem] = []
        monthly_counts = [0] * 12
        day_keys: List[str] = []
        busiest_day: Optional[str] = None
        busiest_day_count = 0
        for row in daily_rows:
            day_str = str(row[0] or "")
            cnt = int(row[1] or 0)
            if not day_str or cnt <= 0:
                continue
            daily_heatmap.append(DailyHeatmapItem(date=day_str, count=cnt))
            day_keys.append(day_str)
            month_idx = int(day_str[5:7]) - 1
            if 0 <= month_idx < 12:
                monthly_counts[month_idx] += cnt
            if cnt > busiest_day_count:
                busiest_day = day_str
                busiest_day_count = cnt

        active_days = len(day_keys)
        max_streak_days, max_streak_start, max_streak_end = _compute_streaks(day_keys)
        if total_messages > 0:
            peak_month_idx = max(range(12), key=lambda idx: (monthly_counts[idx], -idx))
            peak_month: Optional[int] = peak_month_idx + 1
            peak_month_count = monthly_counts[peak_month_idx]
        else:
            peak_month = None
            peak_month_count = 0

        rhythm_rows = db_session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT
                        CAST(strftime('%H', {_MESSAGE_TS_SECOND_EXPR}) AS INTEGER) AS hr,
                        CAST(strftime('%w', {_MESSAGE_TS_SECOND_EXPR}) AS INTEGER) AS dow,
                        COUNT(*) AS cnt
                    FROM mai_messages
                    WHERE {base_where}
                    GROUP BY hr, dow
                    """
                ),
            ),
            params=time_params,
        ).all()
        hourly_distribution = [0] * 24
        weekday_distribution = [0] * 7
        for row in rhythm_rows:
            hr = int(row[0]) if row[0] is not None else -1
            dow = int(row[1]) if row[1] is not None else -1
            cnt = int(row[2] or 0)
            if 0 <= hr < 24:
                hourly_distribution[hr] += cnt
            if 0 <= dow < 7:
                weekday_idx = (dow - 1) % 7
                weekday_distribution[weekday_idx] += cnt

        peak_hour = max(range(24), key=lambda idx: (hourly_distribution[idx], -idx)) if total_messages > 0 else 0
        peak_weekday = max(range(7), key=lambda idx: (weekday_distribution[idx], -idx)) if total_messages > 0 else 0
        weekday_avg = sum(weekday_distribution[:5]) / 5.0
        weekend_avg = sum(weekday_distribution[5:]) / 2.0
        if weekday_avg > 0:
            weekend_delta_pct = round((weekend_avg - weekday_avg) / weekday_avg * 100.0, 1)
        elif weekend_avg > 0:
            weekend_delta_pct = 100.0
        else:
            weekend_delta_pct = 0.0

        # 3. 在线时长（跨年边界裁剪并合并重叠区间）
        online_rows = db_session.exec(
            select(OnlineTime.start_timestamp, OnlineTime.end_timestamp).where(
                col(OnlineTime.start_timestamp) < next_year,
                col(OnlineTime.end_timestamp) > year_start,
            )
        ).all()
        online_seconds = sum_merged_interval_seconds(
            ((start_ts, end_ts) for start_ts, end_ts in online_rows if start_ts is not None and end_ts is not None),
            start_time=year_start,
            end_time=next_year,
        )
        online_hours = round(online_seconds / 3600.0, 1)

        # 4. 首条 / 末条消息与最晚深夜时刻
        first_message, last_message, latest_midnight_moment = _fetch_highlights(
            db_session,
            base_where=base_where,
            time_params=time_params,
            is_bot_expr=is_bot_expr,
            bot_params=bot_params,
            bot_pairs=bot_pairs,
            bot_name=bot_profile.nickname,
        )

        # 5. 社交版图：群聊、私聊（按 session_id 聚合）、跨平台挚友与百变马甲王
        social = _collect_social_section(
            db_session,
            base_where=base_where,
            time_params=time_params,
            year_start=year_start,
            next_year=next_year,
            include_local=include_local,
            is_bot_expr=is_bot_expr,
            bot_params=bot_params,
            bot_pairs=bot_pairs,
        )

        # 6. 灵魂模块：表情包、黑话、表达习惯、A_memorix 长期记忆
        emojis = _collect_emojis_section(
            db_session,
            base_where=base_where,
            time_params=time_params,
            year_start=year_start,
            next_year=next_year,
            is_bot_expr=is_bot_expr,
            bot_params=bot_params,
        )
        jargons, jargon_records_since = _collect_jargons_section(
            db_session,
            year_start=year_start,
            next_year=next_year,
            include_local=include_local,
            bot_pairs=bot_pairs,
        )
        expressions = _collect_expressions_section(
            db_session,
            year_start=year_start,
            next_year=next_year,
            year_start_str=year_start_str,
            next_year_str=next_year_str,
            include_local=include_local,
        )
        memories = _collect_memories_section(year_start=year_start, next_year=next_year)

        # 7. 算力与生态足迹
        compute, has_cost_config, cache_metrics_since, tool_records_since = _collect_compute_section(
            db_session,
            year=year,
            year_start=year_start,
            next_year=next_year,
            year_start_str=year_start_str,
            next_year_str=next_year_str,
        )

    overview = OverviewSection(
        total_messages=total_messages,
        bot_replies=bot_replies,
        user_messages=user_messages,
        bot_chars=bot_chars,
        active_days=active_days,
        max_streak_days=max_streak_days,
        max_streak_start=max_streak_start,
        max_streak_end=max_streak_end,
        online_hours=online_hours,
        monthly_counts=monthly_counts,
        daily_heatmap=daily_heatmap,
        peak_month=peak_month,
        peak_month_count=peak_month_count,
        busiest_day=busiest_day,
        busiest_day_count=busiest_day_count,
        first_message=first_message,
        last_message=last_message,
    )
    rhythm = RhythmSection(
        hourly_distribution=hourly_distribution,
        weekday_distribution=weekday_distribution,
        peak_hour=peak_hour,
        peak_weekday=peak_weekday,
        weekend_delta_pct=weekend_delta_pct,
        midnight_count=midnight_count,
        latest_midnight_moment=latest_midnight_moment,
    )
    soul = SoulSection(
        emojis=emojis,
        jargons=jargons,
        expressions=expressions,
        memories=memories,
    )
    data_coverage = DataCoverage(
        messages_start=messages_start,
        messages_end=messages_end,
        excluded_local_messages=excluded_local_messages,
        has_real_messages=has_real_messages,
        has_cost_config=has_cost_config,
        jargon_records_since=jargon_records_since,
        cache_metrics_since=cache_metrics_since,
        tool_records_since=tool_records_since,
    )
    persona = _build_persona_section(
        year=year,
        tier=tier,
        bot_name=bot_profile.nickname,
        overview=overview,
        rhythm=rhythm,
        social=social,
        soul=soul,
        compute=compute,
    )

    return AnnualReportResponse(
        year=year,
        generated_at=datetime.now().isoformat(timespec="seconds"),
        from_cache=False,
        include_local=include_local,
        tier=tier,
        bot_name=bot_profile.nickname,
        bot_avatar_url=bot_profile.avatar_url,
        data_coverage=data_coverage,
        overview=overview,
        rhythm=rhythm,
        social=social,
        soul=soul,
        compute=compute,
        persona=persona,
    )


def _fetch_highlights(
    db_session: Session,
    *,
    base_where: str,
    time_params: Dict[str, Any],
    is_bot_expr: str,
    bot_params: Dict[str, Any],
    bot_pairs: Set[Tuple[str, str]],
    bot_name: str,
) -> Tuple[Optional[MessageHighlight], Optional[MessageHighlight], Optional[MidnightMoment]]:
    """查询首条/末条里程碑消息与最晚深夜时刻。"""
    order_asc = "COALESCE(received_at, timestamp) ASC, id ASC"
    order_desc = "COALESCE(received_at, timestamp) DESC, id DESC"
    clean_clause = "COALESCE(is_notify, 0) = 0 AND COALESCE(is_command, 0) = 0"

    def _pick_edge(order_sql: str) -> Any:
        sql = (
            "SELECT COALESCE(received_at, timestamp) AS ts, session_id, platform, user_id, "
            "processed_plain_text, group_id, group_name, user_cardname, user_nickname "
            f"FROM mai_messages WHERE {base_where} AND {clean_clause} ORDER BY {order_sql} LIMIT 1"
        )
        row = db_session.exec(cast(UpdateBase, text(sql)), params=time_params).first()
        if row is not None:
            return row
        fallback_sql = (
            "SELECT COALESCE(received_at, timestamp) AS ts, session_id, platform, user_id, "
            "processed_plain_text, group_id, group_name, user_cardname, user_nickname "
            f"FROM mai_messages WHERE {base_where} ORDER BY {order_sql} LIMIT 1"
        )
        return db_session.exec(cast(UpdateBase, text(fallback_sql)), params=time_params).first()

    first_row = _pick_edge(order_asc)
    last_row = _pick_edge(order_desc)

    midnight_sql = (
        "SELECT COALESCE(received_at, timestamp) AS ts, session_id, platform, user_id, "
        f"group_id, group_name, user_cardname, user_nickname, ({is_bot_expr}) AS is_bot "
        f"FROM mai_messages WHERE {base_where} AND {clean_clause} "
        f"AND CAST(strftime('%H', {_MESSAGE_TS_SECOND_EXPR}) AS INTEGER) < 5 "
        f"ORDER BY is_bot ASC, strftime('%H:%M:%S', {_MESSAGE_TS_SECOND_EXPR}) DESC, "
        "COALESCE(received_at, timestamp) DESC, id DESC LIMIT 1"
    )
    midnight_row = db_session.exec(
        cast(UpdateBase, text(midnight_sql)),
        params={**time_params, **bot_params},
    ).first()
    if midnight_row is None:
        midnight_fallback_sql = (
            "SELECT COALESCE(received_at, timestamp) AS ts, session_id, platform, user_id, "
            f"group_id, group_name, user_cardname, user_nickname, ({is_bot_expr}) AS is_bot "
            f"FROM mai_messages WHERE {base_where} "
            f"AND CAST(strftime('%H', {_MESSAGE_TS_SECOND_EXPR}) AS INTEGER) < 5 "
            f"ORDER BY is_bot ASC, strftime('%H:%M:%S', {_MESSAGE_TS_SECOND_EXPR}) DESC, "
            "COALESCE(received_at, timestamp) DESC, id DESC LIMIT 1"
        )
        midnight_row = db_session.exec(
            cast(UpdateBase, text(midnight_fallback_sql)),
            params={**time_params, **bot_params},
        ).first()

    session_ids: List[str] = []
    hints: Dict[str, Tuple[bool, Optional[str]]] = {}
    for row in (first_row, last_row, midnight_row):
        if row is not None and row[1]:
            sid = str(row[1])
            session_ids.append(sid)
            if row is midnight_row:
                hints[sid] = (bool(row[4]), str(row[5]) if row[5] else None)
            else:
                hints[sid] = (bool(row[5]), str(row[6]) if row[6] else None)

    session_names = _resolve_session_names(
        session_ids,
        db_session,
        bot_pairs=bot_pairs,
        fallback_hints=hints,
    )

    def _to_highlight(row: Any) -> Optional[MessageHighlight]:
        if row is None:
            return None
        ts_str = _format_iso_timestamp(row[0])
        if ts_str is None:
            return None
        sid = str(row[1] or "")
        plat = bot_account_service.normalize_platform(str(row[2] or ""))
        uid = bot_account_service.normalize_account_id(str(row[3] or ""))
        fallback_label: Optional[str] = None
        if row[5]:
            group_name_str = str(row[6] or "").strip()
            fallback_label = group_name_str or f"群聊{row[5]}"
        else:
            private_name = str(row[7] or row[8] or "").strip()
            if private_name:
                fallback_label = f"{private_name}的私聊"
        resolved_name = session_names.get(sid) or fallback_label or "聊天会话"
        return MessageHighlight(
            timestamp=ts_str,
            session_name=resolved_name,
            snippet=_build_snippet(row[4]),
            is_bot=(plat, uid) in bot_pairs,
        )

    midnight_moment: Optional[MidnightMoment] = None
    if midnight_row is not None:
        midnight_dt = _coerce_datetime(midnight_row[0])
        if midnight_dt is not None:
            sid = str(midnight_row[1] or "")
            plat = bot_account_service.normalize_platform(str(midnight_row[2] or ""))
            uid = bot_account_service.normalize_account_id(str(midnight_row[3] or ""))
            is_bot_sender = (plat, uid) in bot_pairs
            if is_bot_sender:
                person_name = bot_name
            else:
                person_name = _resolve_single_person_display_name(
                    db_session,
                    platform=plat,
                    user_id=uid,
                    cardname=midnight_row[6],
                    nickname=midnight_row[7],
                )
            midnight_moment = MidnightMoment(
                time_str=midnight_dt.strftime("%H:%M"),
                date_str=midnight_dt.strftime("%Y-%m-%d"),
                session_name=session_names.get(sid) or "深夜对话",
                person_name=person_name,
            )

    return _to_highlight(first_row), _to_highlight(last_row), midnight_moment


def _resolve_single_person_display_name(
    db_session: Session,
    *,
    platform: str,
    user_id: str,
    cardname: Optional[str],
    nickname: Optional[str],
) -> str:
    """解析单个非 Bot 用户的可读昵称，避免输出裸 user_id。"""
    if platform and user_id:
        row = db_session.exec(
            select(PersonInfo, Individual)
            .outerjoin(Individual, col(PersonInfo.individual_id) == col(Individual.individual_id))
            .where(
                col(PersonInfo.platform) == platform,
                col(PersonInfo.user_id) == user_id,
            )
            .limit(1)
        ).first()
        if row is not None:
            person_info, individual = row
            if individual is not None and individual.display_name.strip():
                return individual.display_name.strip()
            if person_info.person_name and person_info.person_name.strip():
                return person_info.person_name.strip()
            if person_info.user_nickname.strip():
                return person_info.user_nickname.strip()
    if cardname and str(cardname).strip():
        return str(cardname).strip()
    if nickname and str(nickname).strip():
        return str(nickname).strip()
    return "群友"


def _collect_social_section(
    db_session: Session,
    *,
    base_where: str,
    time_params: Dict[str, Any],
    year_start: datetime,
    next_year: datetime,
    include_local: bool,
    is_bot_expr: str,
    bot_params: Dict[str, Any],
    bot_pairs: Set[Tuple[str, str]],
) -> SocialSection:
    """聚合群聊、私聊、活跃平台、新朋友与跨平台挚友榜。"""
    session_rows = db_session.exec(
        cast(
            UpdateBase,
            text(
                f"""
                SELECT
                    session_id,
                    LOWER(TRIM(COALESCE(platform, ''))) AS norm_platform,
                    MAX(CASE WHEN group_id IS NOT NULL AND TRIM(group_id) != '' THEN 1 ELSE 0 END) AS has_group_id,
                    MAX(NULLIF(TRIM(COALESCE(group_name, '')), '')) AS any_group_name,
                    COUNT(*) AS message_count,
                    COALESCE(SUM(CASE WHEN {is_bot_expr} THEN 1 ELSE 0 END), 0) AS bot_reply_count
                FROM mai_messages
                WHERE {base_where}
                  AND TRIM(COALESCE(session_id, '')) != ''
                GROUP BY session_id
                """
            ),
        ),
        params={**time_params, **bot_params},
    ).all()

    session_ids = [str(row[0]) for row in session_rows if row[0]]
    chat_sessions_by_id = load_chat_sessions(session_ids, db_session)
    hints: Dict[str, Tuple[bool, Optional[str]]] = {}
    for row in session_rows:
        sid = str(row[0])
        chat_session = chat_sessions_by_id.get(sid)
        is_group = bool(
            (chat_session is not None and chat_session.group_id and chat_session.group_id.strip()) or row[2]
        )
        hints[sid] = (is_group, str(row[3]) if row[3] else None)

    session_names = _resolve_session_names(
        session_ids,
        db_session,
        bot_pairs=bot_pairs,
        chat_sessions_by_id=chat_sessions_by_id,
        fallback_hints=hints,
    )

    group_items: List[TopChatItem] = []
    private_items: List[TopChatItem] = []
    platforms_set: Set[str] = set()

    for row in session_rows:
        sid = str(row[0])
        chat_session = chat_sessions_by_id.get(sid)
        norm_platform = str(row[1] or "").strip()
        if chat_session is not None and chat_session.platform.strip():
            norm_platform = chat_session.platform.strip().lower()
        if norm_platform:
            platforms_set.add(norm_platform)
        is_group = hints[sid][0]
        item = TopChatItem(
            name=session_names.get(sid) or ("群聊会话" if is_group else "私聊好友"),
            platform=norm_platform or "unknown",
            message_count=int(row[4] or 0),
            bot_reply_count=int(row[5] or 0),
        )
        if is_group:
            group_items.append(item)
        else:
            private_items.append(item)

    group_items.sort(key=lambda item: (-item.message_count, -item.bot_reply_count, item.name))
    private_items.sort(key=lambda item: (-item.message_count, -item.bot_reply_count, item.name))

    # 跨平台挚友与群名片变化
    friend_rows = db_session.exec(
        cast(
            UpdateBase,
            text(
                f"""
                SELECT
                    LOWER(TRIM(COALESCE(platform, ''))) AS norm_platform,
                    TRIM(user_id) AS norm_user_id,
                    COUNT(*) AS interaction_count,
                    MAX(NULLIF(TRIM(COALESCE(user_cardname, '')), '')) AS any_cardname,
                    MAX(NULLIF(TRIM(COALESCE(user_nickname, '')), '')) AS any_nickname,
                    COUNT(DISTINCT COALESCE(NULLIF(TRIM(user_cardname), ''), NULLIF(TRIM(user_nickname), ''))) AS alias_count
                FROM mai_messages
                WHERE {base_where}
                  AND TRIM(COALESCE(user_id, '')) != ''
                  AND NOT ({is_bot_expr})
                GROUP BY norm_platform, norm_user_id
                ORDER BY interaction_count DESC
                LIMIT 100
                """
            ),
        ),
        params={**time_params, **bot_params},
    ).all()

    user_ids = list({str(row[1]) for row in friend_rows if row[1]})
    person_by_pair: Dict[Tuple[str, str], Tuple[PersonInfo, Optional[Individual]]] = {}
    if user_ids:
        person_rows = db_session.exec(
            select(PersonInfo, Individual)
            .outerjoin(Individual, col(PersonInfo.individual_id) == col(Individual.individual_id))
            .where(col(PersonInfo.user_id).in_(user_ids))
        ).all()
        for person_info, individual in person_rows:
            pair = (
                bot_account_service.normalize_platform(person_info.platform),
                bot_account_service.normalize_account_id(person_info.user_id),
            )
            person_by_pair[pair] = (person_info, individual)

    merged_friends: Dict[str, Dict[str, Any]] = {}
    for row in friend_rows:
        norm_platform = str(row[0] or "").strip()
        norm_uid = str(row[1] or "").strip()
        if (norm_platform, norm_uid) in bot_pairs:
            continue
        interaction_count = int(row[2] or 0)
        any_cardname = str(row[3] or "").strip()
        any_nickname = str(row[4] or "").strip()
        msg_alias_count = int(row[5] or 0)

        matched = person_by_pair.get((norm_platform, norm_uid))
        if matched is not None:
            person_info, individual = matched
            merge_key = person_info.individual_id or f"person:{person_info.person_id}"
            display_name = (
                (individual.display_name.strip() if individual is not None and individual.display_name else "")
                or (person_info.person_name.strip() if person_info.person_name else "")
                or person_info.user_nickname.strip()
                or any_nickname
                or any_cardname
                or "好友"
            )
            card_items = parse_group_cardname_json(person_info.group_cardname, strict=False) or []
            card_aliases = {item.group_cardname for item in card_items if item.group_cardname}
            alias_count = max(msg_alias_count, len(card_aliases))
        else:
            merge_key = f"raw:{norm_platform}:{norm_uid}"
            display_name = any_nickname or any_cardname or "好友"
            alias_count = msg_alias_count

        bucket = merged_friends.get(merge_key)
        if bucket is None:
            bucket = {
                "name": display_name,
                "platforms": set(),
                "interaction_count": 0,
                "alias_count": 0,
            }
            merged_friends[merge_key] = bucket
        if norm_platform:
            bucket["platforms"].add(norm_platform)
        bucket["interaction_count"] += interaction_count
        bucket["alias_count"] = max(bucket["alias_count"], alias_count)
        if bucket["name"] == "好友" and display_name != "好友":
            bucket["name"] = display_name

    sorted_friends = sorted(
        merged_friends.values(),
        key=lambda item: (-item["interaction_count"], item["name"]),
    )
    top_friends = [
        TopFriendItem(
            name=item["name"],
            platforms=sorted(item["platforms"]),
            interaction_count=item["interaction_count"],
        )
        for item in sorted_friends[:_TOP_LIMIT]
    ]

    # 若前 100 名活跃好友内尚无别名 >=2，再单独补查全年别名数最高者（避免高发群名片切换者漏掉）
    top_nickname_changer: Optional[NicknameChangerItem] = None
    best_changer = max(
        (item for item in merged_friends.values() if item["alias_count"] >= 2),
        key=lambda item: (item["alias_count"], item["interaction_count"]),
        default=None,
    )
    if best_changer is not None:
        top_nickname_changer = NicknameChangerItem(
            name=best_changer["name"],
            alias_count=int(best_changer["alias_count"]),
        )
    else:
        alias_row = db_session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT
                        LOWER(TRIM(COALESCE(platform, ''))) AS norm_platform,
                        TRIM(user_id) AS norm_user_id,
                        MAX(NULLIF(TRIM(COALESCE(user_cardname, '')), '')) AS any_cardname,
                        MAX(NULLIF(TRIM(COALESCE(user_nickname, '')), '')) AS any_nickname,
                        COUNT(DISTINCT COALESCE(NULLIF(TRIM(user_cardname), ''), NULLIF(TRIM(user_nickname), ''))) AS alias_count
                    FROM mai_messages
                    WHERE {base_where}
                      AND TRIM(COALESCE(user_id, '')) != ''
                      AND NOT ({is_bot_expr})
                    GROUP BY norm_platform, norm_user_id
                    HAVING alias_count >= 2
                    ORDER BY alias_count DESC
                    LIMIT 1
                    """
                ),
            ),
            params={**time_params, **bot_params},
        ).first()
        if alias_row is not None:
            changer_name = _resolve_single_person_display_name(
                db_session,
                platform=str(alias_row[0] or ""),
                user_id=str(alias_row[1] or ""),
                cardname=alias_row[2],
                nickname=alias_row[3],
            )
            top_nickname_changer = NicknameChangerItem(
                name=changer_name,
                alias_count=int(alias_row[4] or 0),
            )

    # 年度新结识人物去重计数
    new_friends_rows = db_session.exec(
        select(PersonInfo.platform, PersonInfo.user_id, PersonInfo.individual_id, PersonInfo.person_id).where(
            col(PersonInfo.first_known_time).is_not(None),
            col(PersonInfo.first_known_time) >= year_start,
            col(PersonInfo.first_known_time) < next_year,
        )
    ).all()
    new_friend_keys: Set[str] = set()
    for plat, uid, ind_id, pid in new_friends_rows:
        norm_plat = bot_account_service.normalize_platform(plat)
        norm_uid = bot_account_service.normalize_account_id(uid)
        if (norm_plat, norm_uid) in bot_pairs:
            continue
        if not include_local and norm_plat in LOCAL_PLATFORMS:
            continue
        new_friend_keys.add(ind_id.strip() if ind_id and ind_id.strip() else pid)

    return SocialSection(
        total_groups=len(group_items),
        total_private_chats=len(private_items),
        active_platforms=sorted(platforms_set),
        new_friends_count=len(new_friend_keys),
        top_groups=group_items[:_TOP_LIMIT],
        top_private_chats=private_items[:_TOP_LIMIT],
        top_friends=top_friends,
        top_nickname_changer=top_nickname_changer,
    )


def _extract_emoji_hashes_from_raw(raw_content: Any) -> List[str]:
    """从单条消息的 msgpack raw_content 安全提取表情哈希，兼容旧版缺失 hash 行。"""
    if raw_content is None:
        return []
    raw_bytes = bytes(raw_content) if isinstance(raw_content, (bytes, bytearray, memoryview)) else None
    if not raw_bytes:
        return []
    try:
        decoded = msgpack.unpackb(raw_bytes, raw=False)
    except Exception:
        return []
    if not isinstance(decoded, list):
        return []
    hashes: List[str] = []
    for item in decoded:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "emoji":
            continue
        emoji_hash = str(item.get("hash") or "").strip()
        if emoji_hash:
            hashes.append(emoji_hash)
    return hashes


def _collect_emojis_section(
    db_session: Session,
    *,
    base_where: str,
    time_params: Dict[str, Any],
    year_start: datetime,
    next_year: datetime,
    is_bot_expr: str,
    bot_params: Dict[str, Any],
) -> EmojisSection:
    """统计年度识图量、表情库总量与 Bot 真实发送频次最高的表情包。"""
    try:
        seen_images_count = int(
            db_session.exec(
                select(func.count())
                .select_from(Images)
                .where(
                    col(Images.record_time) >= year_start,
                    col(Images.record_time) < next_year,
                    col(Images.vlm_processed).is_(True),
                )
            ).one()
            or 0
        )
        library_total = int(
            db_session.exec(
                select(func.count())
                .select_from(Images)
                .where(
                    col(Images.image_type) == ImageType.EMOJI,
                    col(Images.is_registered).is_(True),
                    col(Images.is_banned).is_(False),
                )
            ).one()
            or 0
        )

        # 仅在 SQL 预筛 Bot 发送的单组件表情消息再轻量解包 raw_content，避免全表扫描
        emoji_raw_rows = db_session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT raw_content
                    FROM mai_messages
                    WHERE {base_where}
                      AND {is_bot_expr}
                      AND is_emoji = 1
                      AND raw_content IS NOT NULL
                    """
                ),
            ),
            params={**time_params, **bot_params},
        ).all()

        hash_counts: Counter[str] = Counter()
        for (raw_content,) in emoji_raw_rows:
            for emoji_hash in _extract_emoji_hashes_from_raw(raw_content):
                hash_counts[emoji_hash] += 1

        top_emojis: List[TopEmojiItem] = []
        if hash_counts:
            candidate_hashes = [item_hash for item_hash, _ in hash_counts.most_common(30)]
            image_rows = db_session.exec(
                select(Images).where(
                    col(Images.image_type) == ImageType.EMOJI,
                    col(Images.image_hash).in_(candidate_hashes),
                    col(Images.no_file_flag).is_(False),
                    col(Images.is_banned).is_(False),
                )
            ).all()
            images_by_hash = {img.image_hash: img for img in image_rows if img.id is not None}
            for emoji_hash, count in hash_counts.most_common():
                img = images_by_hash.get(emoji_hash)
                if img is None or img.id is None:
                    continue
                top_emojis.append(
                    TopEmojiItem(
                        image_id=int(img.id),
                        description=(img.description or "").strip() or "表情包",
                        count=int(count),
                        image_url=f"/api/webui/emoji/{img.id}/thumbnail?original=true",
                    )
                )
                if len(top_emojis) >= _TOP_LIMIT:
                    break

        status = "ok" if (seen_images_count > 0 or library_total > 0 or top_emojis) else "empty"
        return EmojisSection(
            status=status,
            seen_images_count=seen_images_count,
            library_total=library_total,
            top_emojis=top_emojis,
        )
    except Exception as exc:
        logger.exception("统计年度表情包数据失败")
        return EmojisSection(status="error", error_detail=f"{type(exc).__name__}: {exc}")


def _collect_jargons_section(
    db_session: Session,
    *,
    year_start: datetime,
    next_year: datetime,
    include_local: bool,
    bot_pairs: Set[Tuple[str, str]],
) -> Tuple[JargonsSection, Optional[str]]:
    """聚合有效黑话词典（排除 archived 与 snapshot）并诚实标注学习记录起始日期。"""
    try:
        min_record_at = db_session.exec(
            select(func.min(JargonLearningRecord.recorded_at)).where(
                col(JargonLearningRecord.recorded_at).is_not(None),
                col(JargonLearningRecord.recorded_at) >= year_start,
                col(JargonLearningRecord.recorded_at) < next_year,
            )
        ).one()
        jargon_records_since = _format_date_only(min_record_at)

        jargon_rows = db_session.exec(
            select(Jargon)
            .where(
                col(Jargon.archived).is_(False),
                col(Jargon.scope_kind) != "snapshot",
                col(Jargon.is_jargon).is_(True),
                (
                    ((col(Jargon.updated_timestamp) >= year_start) & (col(Jargon.updated_timestamp) < next_year))
                    | ((col(Jargon.created_timestamp) >= year_start) & (col(Jargon.created_timestamp) < next_year))
                ),
            )
            .order_by(col(Jargon.count).desc(), col(Jargon.id).desc())
        ).all()

        dedup_terms: Dict[str, Jargon] = {}
        session_jargon_counts: Counter[str] = Counter()
        for row in jargon_rows:
            key = row.content.strip().lower()
            if not key:
                continue
            existing = dedup_terms.get(key)
            if existing is None:
                dedup_terms[key] = row
            else:
                if row.count > existing.count or (not existing.meaning.strip() and row.meaning.strip()):
                    dedup_terms[key] = row

            try:
                parsed_dict = json.loads(row.session_id_dict or "{}")
            except (ValueError, TypeError):
                parsed_dict = {}
            if isinstance(parsed_dict, dict) and parsed_dict:
                for sid, cnt in parsed_dict.items():
                    sid_str = str(sid or "").strip()
                    if sid_str:
                        session_jargon_counts[sid_str] += int(cnt or 1)
            elif row.scope_kind == "chat" and row.scope_id.strip():
                session_jargon_counts[row.scope_id.strip()] += max(1, int(row.count or 1))

        top_jargons = [
            TopJargonItem(
                word=row.content.strip(),
                count=int(row.count or 0),
                meaning=(row.meaning or "").strip() or "群内常见暗号",
            )
            for row in sorted(dedup_terms.values(), key=lambda item: (-item.count, -(item.id or 0)))[:_TOP_LIMIT]
        ]

        top_jargon_group: Optional[TopJargonGroup] = None
        if session_jargon_counts:
            candidate_sids = list(session_jargon_counts.keys())
            chat_sessions_by_id = load_chat_sessions(candidate_sids, db_session)
            group_counts: List[Tuple[str, int]] = []
            for sid, cnt in session_jargon_counts.items():
                chat_session = chat_sessions_by_id.get(sid)
                if not include_local and _is_local_session(chat_session):
                    continue
                if chat_session is not None and not (chat_session.group_id and chat_session.group_id.strip()):
                    continue
                group_counts.append((sid, cnt))
            if group_counts:
                group_counts.sort(key=lambda item: (-item[1], item[0]))
                best_sid, best_cnt = group_counts[0]
                resolved_names = _resolve_session_names(
                    [best_sid],
                    db_session,
                    bot_pairs=bot_pairs,
                    chat_sessions_by_id=chat_sessions_by_id,
                    fallback_hints={best_sid: (True, None)},
                )
                top_jargon_group = TopJargonGroup(
                    name=resolved_names.get(best_sid) or "年度造梗群",
                    count=best_cnt,
                )

        total_active = len(dedup_terms)
        if jargon_records_since is not None:
            coverage_note = f"词典盘点基于当前有效黑话（细粒度学习记录始于 {jargon_records_since}）"
        elif total_active > 0:
            coverage_note = "词典盘点基于当前有效黑话（2026-11-29 前旧版词条不含逐日明细）"
        else:
            coverage_note = ""

        status = "ok" if total_active > 0 else "empty"
        return (
            JargonsSection(
                status=status,
                total_active=total_active,
                top_jargon_group=top_jargon_group,
                top_jargons=top_jargons,
                coverage_note=coverage_note,
            ),
            jargon_records_since,
        )
    except Exception as exc:
        logger.exception("统计年度黑话数据失败")
        return JargonsSection(status="error", error_detail=f"{type(exc).__name__}: {exc}"), None


def _collect_expressions_section(
    db_session: Session,
    *,
    year_start: datetime,
    next_year: datetime,
    year_start_str: str,
    next_year_str: str,
    include_local: bool,
) -> ExpressionsSection:
    """统计年度活跃表达习惯及近期 AI 审核彩蛋，兼容历史坏编码 session_id BLOB。"""
    try:
        rows = (
            db_session.connection()
            .exec_driver_sql(
                """
            SELECT
                id,
                situation,
                style,
                count,
                CAST(session_id AS BLOB) AS raw_session_id
            FROM expressions
            WHERE (last_active_time >= ? AND last_active_time < ?)
               OR (create_time >= ? AND create_time < ?)
            ORDER BY count DESC, last_active_time DESC, id DESC
            """,
                (year_start_str, next_year_str, year_start_str, next_year_str),
            )
            .fetchall()
        )

        local_session_ids: Set[str] = set()
        if not include_local:
            local_session_rows = db_session.exec(
                select(ChatSession.session_id).where(
                    col(ChatSession.platform).in_(LOCAL_PLATFORMS)
                    | col(ChatSession.group_id).startswith("webui_virtual_group_")
                )
            ).all()
            local_session_ids = {str(sid) for sid in local_session_rows if sid}

        valid_items: List[Tuple[str, str, int]] = []
        for row in rows:
            expr_id = int(row[0]) if row[0] is not None else None
            raw_session_id = row[4]
            if raw_session_id is not None:
                decoded_sid = decode_expression_session_id(expr_id, raw_session_id)
                if decoded_sid is None:
                    continue
                if not include_local and decoded_sid in local_session_ids:
                    continue
            situation = str(row[1] or "").strip()
            style = str(row[2] or "").strip()
            if not situation or not style:
                continue
            valid_items.append((situation, style, int(row[3] or 0)))

        top_expressions = [
            TopExpressionItem(situation=situation, style=style, count=count)
            for situation, style, count in valid_items[:_TOP_LIMIT]
        ]

        recent_review_egg: Optional[ReviewEgg] = None
        if expression_review_store.REVIEW_LOG_PATH.exists() or expression_review_store.REVIEW_LOG_JSONL_PATH.exists():
            logs = expression_review_store.get_recent_ai_review_logs(
                limit=expression_review_store.REVIEW_LOG_MAX_ENTRIES
            )
            year_start_ts = year_start.timestamp()
            next_year_ts = next_year.timestamp()
            blocked = 0
            rescued = 0
            for entry in logs:
                created_at_raw = entry.get("created_at")
                if not isinstance(created_at_raw, str):
                    continue
                created_ts = expression_review_store.parse_review_log_datetime(created_at_raw)
                if not (year_start_ts <= created_ts < next_year_ts):
                    continue
                sid = str(entry.get("session_id") or "").strip()
                if not include_local and sid and sid in local_session_ids:
                    continue
                if not bool(entry.get("passed", False)):
                    blocked += 1
                if bool(entry.get("rescued", False)):
                    rescued += 1
            if blocked > 0 or rescued > 0:
                recent_review_egg = ReviewEgg(blocked=blocked, rescued=rescued)

        total_active = len(valid_items)
        status = "ok" if (total_active > 0 or recent_review_egg is not None) else "empty"
        return ExpressionsSection(
            status=status,
            total_active=total_active,
            top_expressions=top_expressions,
            recent_review_egg=recent_review_egg,
        )
    except Exception as exc:
        logger.exception("统计年度表达习惯失败")
        return ExpressionsSection(status="error", error_detail=f"{type(exc).__name__}: {exc}")


def _collect_memories_section(*, year_start: datetime, next_year: datetime) -> MemoriesSection:
    """严格通过只读 SQL 聚合 A_memorix 年度情景事件与羁绊关系。"""
    cfg = _get_global_config()
    if cfg is not None and not cfg.a_memorix.plugin.enabled:
        return MemoriesSection(status="disabled")
    if a_memorix_host_service.is_stopping():
        return MemoriesSection(status="disabled", error_detail="长期记忆服务正在停止")

    metadata_store = memory_router._get_memory_metadata_store()
    if metadata_store is None:
        if a_memorix_host_service._runtime_state == "failed":
            detail = a_memorix_host_service._startup_error.strip() or "长期记忆初始化失败"
            return MemoriesSection(status="error", error_detail=detail)
        return MemoriesSection(status="disabled", error_detail="长期记忆尚未就绪")

    ts_start = year_start.timestamp()
    ts_end = next_year.timestamp()
    try:
        ep_count_rows = metadata_store.query(
            """
            SELECT COUNT(*) AS cnt
            FROM episodes
            WHERE COALESCE(event_time_end, event_time_start, created_at) >= ?
              AND COALESCE(event_time_end, event_time_start, created_at) < ?
            """,
            (ts_start, ts_end),
        )
        episodes_count = int((ep_count_rows[0].get("cnt") if ep_count_rows else 0) or 0)

        ep_rows = metadata_store.query(
            """
            SELECT
                episode_id,
                title,
                summary,
                COALESCE(event_time_end, event_time_start, created_at) AS event_ts,
                COALESCE(paragraph_count, 0) AS paragraph_count,
                COALESCE(llm_confidence, 0.0) AS llm_confidence
            FROM episodes
            WHERE COALESCE(event_time_end, event_time_start, created_at) >= ?
              AND COALESCE(event_time_end, event_time_start, created_at) < ?
            ORDER BY paragraph_count DESC, llm_confidence DESC, event_ts DESC
            LIMIT 40
            """,
            (ts_start, ts_end),
        )

        # 按四季各取最高权重事件（不足 4 条再按权重补齐），并按时间正序输出
        season_picked: Dict[int, Tuple[float, SeasonalMoment]] = {}
        remaining_moments: List[Tuple[str, float, SeasonalMoment]] = []
        for row in ep_rows:
            raw_ts = row.get("event_ts")
            if raw_ts is None:
                continue
            event_ts = float(raw_ts)
            dt = datetime.fromtimestamp(event_ts)
            season_key = (dt.month % 12) // 3
            title = str(row.get("title") or "").strip() or "记忆片段"
            summary_raw = " ".join(str(row.get("summary") or "").split()).strip()
            summary = summary_raw[:157] + "..." if len(summary_raw) > 160 else summary_raw
            moment = SeasonalMoment(
                date=dt.strftime("%Y-%m-%d"),
                title=title,
                summary=summary,
            )
            ep_id = str(row.get("episode_id") or "")
            if season_key not in season_picked:
                season_picked[season_key] = (event_ts, moment)
            else:
                remaining_moments.append((ep_id, event_ts, moment))

        chosen_pairs = list(season_picked.values())
        for _, event_ts, moment in remaining_moments:
            if len(chosen_pairs) >= 4:
                break
            chosen_pairs.append((event_ts, moment))
        chosen_pairs.sort(key=lambda item: item[0])
        seasonal_moments = [moment for _, moment in chosen_pairs]

        rel_count_rows = metadata_store.query(
            """
            SELECT COUNT(*) AS cnt
            FROM relations
            WHERE COALESCE(is_inactive, 0) = 0
              AND COALESCE(last_reinforced, created_at) >= ?
              AND COALESCE(last_reinforced, created_at) < ?
            """,
            (ts_start, ts_end),
        )
        relations_count = int((rel_count_rows[0].get("cnt") if rel_count_rows else 0) or 0)

        rel_rows = metadata_store.query(
            """
            SELECT
                subject,
                predicate,
                object,
                COALESCE(confidence, 1.0) AS confidence,
                COALESCE(access_count, 0) AS access_count,
                COALESCE(reinforcement_count, 0) AS reinforcement_count,
                COALESCE(retention_strength, 1.0) AS retention_strength,
                COALESCE(is_pinned, 0) AS is_pinned,
                COALESCE(is_permanent, 0) AS is_permanent
            FROM relations
            WHERE COALESCE(is_inactive, 0) = 0
              AND COALESCE(last_reinforced, created_at) >= ?
              AND COALESCE(last_reinforced, created_at) < ?
            ORDER BY (
                COALESCE(is_pinned, 0) * 100
                + COALESCE(is_permanent, 0) * 50
                + COALESCE(reinforcement_count, 0) * 5
                + COALESCE(access_count, 0)
                + COALESCE(retention_strength, 1.0) * 10
            ) DESC,
            COALESCE(last_reinforced, created_at) DESC
            LIMIT 5
            """,
            (ts_start, ts_end),
        )

        raw_bond_scores: List[Tuple[str, float]] = []
        for row in rel_rows:
            subject = str(row.get("subject") or "").strip()
            predicate = str(row.get("predicate") or "").strip()
            obj = str(row.get("object") or "").strip()
            if not subject or not obj:
                continue
            label = f"{subject} · {predicate} · {obj}" if predicate else f"{subject} · {obj}"
            pinned_bonus = 30.0 if row.get("is_pinned") else 0.0
            perm_bonus = 20.0 if row.get("is_permanent") else 0.0
            reinforce = float(row.get("reinforcement_count") or 0) * 8.0
            access = float(row.get("access_count") or 0) * 2.0
            retention = float(row.get("retention_strength") or 1.0) * 20.0
            confidence = float(row.get("confidence") or 1.0) * 15.0
            raw_score = pinned_bonus + perm_bonus + reinforce + access + retention + confidence
            raw_bond_scores.append((label, raw_score))

        max_raw_bond = max((score for _, score in raw_bond_scores), default=0.0)
        top_bonds = [
            BondItem(
                label=label,
                score=round(min(100.0, max(20.0, raw_score / max(max_raw_bond, 1.0) * 96.0)), 1),
            )
            for label, raw_score in raw_bond_scores
        ]

        status = "ok" if (episodes_count > 0 or relations_count > 0 or seasonal_moments or top_bonds) else "empty"
        return MemoriesSection(
            status=status,
            episodes_count=episodes_count,
            relations_count=relations_count,
            seasonal_moments=seasonal_moments,
            top_bonds=top_bonds,
        )
    except Exception as exc:
        logger.exception("读取 A_memorix 年度记忆聚合失败")
        return MemoriesSection(status="error", error_detail=f"{type(exc).__name__}: {exc}")


def _has_configured_model_prices() -> bool:
    """检查模型配置中是否实际配置了非零单价。"""
    model_cfg = _get_model_config()
    if model_cfg is None:
        return False
    for model in model_cfg.models:
        if model.price_in > 0 or model.price_out > 0 or model.cache_price_in > 0:
            return True
        for period in model.price_periods:
            if period.price_in > 0 or period.price_out > 0 or period.cache_price_in > 0:
                return True
    return False


def _collect_compute_section(
    db_session: Session,
    *,
    year: int,
    year_start: datetime,
    next_year: datetime,
    year_start_str: str,
    next_year_str: str,
) -> Tuple[ComputeSection, bool, Optional[str], Optional[str]]:
    """汇总年度算力消耗与工具/日程/桌宠生态足迹。"""
    eco_section, tool_records_since = _collect_eco_section(
        db_session,
        year=year,
        year_start=year_start,
        next_year=next_year,
        year_start_str=year_start_str,
        next_year_str=next_year_str,
    )

    try:
        cursor_val = int(
            db_session.scalar(
                select(col(StatisticsAggregationCursor.last_processed_id)).where(
                    col(StatisticsAggregationCursor.source_name) == CURSOR_SOURCE
                )
            )
            or 0
        )
        max_usage_id = int(db_session.scalar(select(func.max(col(ModelUsage.id)))) or 0)
        use_hourly_table = cursor_val >= max_usage_id

        if use_hourly_table:
            rows = db_session.exec(
                cast(
                    UpdateBase,
                    text(
                        """
                        SELECT
                            COALESCE(NULLIF(TRIM(model_name), ''), 'unknown') AS mname,
                            COALESCE(SUM(request_count), 0) AS reqs,
                            COALESCE(SUM(prompt_tokens), 0) AS prompt_toks,
                            COALESCE(SUM(completion_tokens), 0) AS comp_toks,
                            COALESCE(SUM(cache_hit_tokens), 0) AS hit_toks,
                            COALESCE(SUM(cache_miss_tokens), 0) AS miss_toks,
                            COALESCE(SUM(cost), 0.0) AS total_cost,
                            MIN(CASE WHEN cache_hit_tokens + cache_miss_tokens > 0 THEN bucket_time ELSE NULL END) AS min_cache_ts
                        FROM statistics_usage_hourly
                        WHERE bucket_time >= :year_start
                          AND bucket_time < :next_year
                        GROUP BY mname
                        """
                    ),
                ),
                params={"year_start": year_start_str, "next_year": next_year_str},
            ).all()
        else:
            dedupe_usage = _migration_dedupe_sql("llm_usage")
            rows = db_session.exec(
                cast(
                    UpdateBase,
                    text(
                        f"""
                        SELECT
                            COALESCE(NULLIF(TRIM(model_assign_name), ''), NULLIF(TRIM(model_name), ''), 'unknown') AS mname,
                            COUNT(*) AS reqs,
                            COALESCE(SUM(prompt_tokens), 0) AS prompt_toks,
                            COALESCE(SUM(completion_tokens), 0) AS comp_toks,
                            COALESCE(SUM(CASE WHEN prompt_cache_enabled = 1 THEN MAX(COALESCE(prompt_cache_hit_tokens, 0), 0) ELSE 0 END), 0) AS hit_toks,
                            COALESCE(SUM(CASE
                                WHEN prompt_cache_enabled = 1 THEN
                                    CASE
                                        WHEN MAX(COALESCE(prompt_cache_miss_tokens, 0), 0) > 0 THEN MAX(COALESCE(prompt_cache_miss_tokens, 0), 0)
                                        WHEN MAX(COALESCE(prompt_cache_hit_tokens, 0), 0) > 0 THEN MAX(COALESCE(prompt_tokens, 0) - MAX(COALESCE(prompt_cache_hit_tokens, 0), 0), 0)
                                        ELSE MAX(COALESCE(prompt_tokens, 0), 0)
                                    END
                                ELSE 0
                            END), 0) AS miss_toks,
                            COALESCE(SUM(cost), 0.0) AS total_cost,
                            MIN(CASE WHEN prompt_cache_enabled = 1 AND (prompt_cache_hit_tokens > 0 OR prompt_cache_miss_tokens > 0 OR prompt_tokens > 0) THEN timestamp ELSE NULL END) AS min_cache_ts
                        FROM llm_usage
                        WHERE timestamp >= :year_start
                          AND timestamp < :next_year
                          AND {dedupe_usage}
                        GROUP BY mname
                        """
                    ),
                ),
                params={"year_start": year_start_str, "next_year": next_year_str},
            ).all()

        total_reqs = 0
        prompt_tokens = 0
        completion_tokens = 0
        cache_hit_tokens = 0
        cache_miss_tokens = 0
        total_cost = 0.0
        min_cache_dt: Optional[datetime] = None
        model_totals: List[Tuple[str, int]] = []

        for row in rows:
            model_name = str(row[0] or "unknown")
            reqs = int(row[1] or 0)
            p_tok = int(row[2] or 0)
            c_tok = int(row[3] or 0)
            h_tok = int(row[4] or 0)
            m_tok = int(row[5] or 0)
            row_cost = float(row[6] or 0.0)
            row_min_cache = _coerce_datetime(row[7])

            total_reqs += reqs
            prompt_tokens += p_tok
            completion_tokens += c_tok
            cache_hit_tokens += h_tok
            cache_miss_tokens += m_tok
            total_cost += row_cost
            if row_min_cache is not None and (min_cache_dt is None or row_min_cache < min_cache_dt):
                min_cache_dt = row_min_cache
            if p_tok + c_tok > 0:
                model_totals.append((model_name, p_tok + c_tok))

        total_tokens = prompt_tokens + completion_tokens
        cache_total = cache_hit_tokens + cache_miss_tokens
        cache_hit_rate = round(cache_hit_tokens / cache_total * 100.0, 1) if cache_total > 0 else None
        cache_metrics_since = min_cache_dt.strftime("%Y-%m-%d") if min_cache_dt is not None else None

        has_cost_config = _has_configured_model_prices() or total_cost > 0.0
        estimated_cost: Optional[float] = round(total_cost, 4) if (total_reqs > 0 and has_cost_config) else None

        model_totals.sort(key=lambda item: (-item[1], item[0]))
        models = [
            ComputeModelItem(
                name=name,
                tokens=tokens,
                pct=round(tokens / total_tokens * 100.0, 1) if total_tokens > 0 else 0.0,
            )
            for name, tokens in model_totals[:_TOP_LIMIT]
        ]

        status = "ok" if (total_reqs > 0 or total_tokens > 0) else "empty"
        return (
            ComputeSection(
                status=status,
                total_tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cache_saved_tokens=cache_hit_tokens,
                cache_hit_rate=cache_hit_rate,
                estimated_cost=estimated_cost,
                models=models,
                eco=eco_section,
            ),
            has_cost_config,
            cache_metrics_since,
            tool_records_since,
        )
    except Exception as exc:
        logger.exception("统计年度算力消耗失败")
        return (
            ComputeSection(status="error", error_detail=f"{type(exc).__name__}: {exc}", eco=eco_section),
            _has_configured_model_prices(),
            None,
            tool_records_since,
        )


def _collect_eco_section(
    db_session: Session,
    *,
    year: int,
    year_start: datetime,
    next_year: datetime,
    year_start_str: str,
    next_year_str: str,
) -> Tuple[EcoSection, Optional[str]]:
    """聚合工具调用（始于 2026-06-15 重建后）、日程与桌宠生态数据。"""
    try:
        dedupe_tool = _migration_dedupe_sql("tool_records")
        tool_rows = db_session.exec(
            cast(
                UpdateBase,
                text(
                    f"""
                    SELECT
                        COALESCE(NULLIF(TRIM(tool_name), ''), 'unknown') AS tname,
                        COUNT(*) AS cnt,
                        COALESCE(SUM(CASE
                            WHEN tool_data IS NOT NULL AND json_valid(tool_data) AND json_extract(tool_data, '$.success') = 1
                            THEN 1 ELSE 0
                        END), 0) AS ok_cnt,
                        COALESCE(SUM(CASE
                            WHEN tool_data IS NOT NULL AND json_valid(tool_data) AND json_extract(tool_data, '$.success') IS NOT NULL
                            THEN 1 ELSE 0
                        END), 0) AS status_cnt,
                        MIN(timestamp) AS min_ts
                    FROM tool_records
                    WHERE timestamp >= :year_start
                      AND timestamp < :next_year
                      AND {dedupe_tool}
                    GROUP BY tname
                    ORDER BY cnt DESC, tname ASC
                    """
                ),
            ),
            params={"year_start": year_start_str, "next_year": next_year_str},
        ).all()

        total_calls = 0
        ok_calls = 0
        status_calls = 0
        pet_screen_peeks = 0
        min_tool_dt: Optional[datetime] = None
        tool_counts: List[Tuple[str, int]] = []

        for row in tool_rows:
            tname = str(row[0] or "unknown")
            cnt = int(row[1] or 0)
            ok_cnt = int(row[2] or 0)
            st_cnt = int(row[3] or 0)
            row_min_dt = _coerce_datetime(row[4])
            total_calls += cnt
            ok_calls += ok_cnt
            status_calls += st_cnt
            if tname == "desktop_pet_screen":
                pet_screen_peeks += cnt
            if row_min_dt is not None and (min_tool_dt is None or row_min_dt < min_tool_dt):
                min_tool_dt = row_min_dt
            tool_counts.append((tname, cnt))

        if total_calls == 0:
            hourly_tool_rows = db_session.exec(
                select(StatisticsToolHourly.tool_name, func.sum(col(StatisticsToolHourly.call_count)))
                .where(
                    col(StatisticsToolHourly.bucket_time) >= year_start,
                    col(StatisticsToolHourly.bucket_time) < next_year,
                )
                .group_by(col(StatisticsToolHourly.tool_name))
            ).all()
            for tname, cnt_raw in hourly_tool_rows:
                cnt = int(cnt_raw or 0)
                if cnt <= 0:
                    continue
                total_calls += cnt
                name_str = str(tname or "unknown")
                if name_str == "desktop_pet_screen":
                    pet_screen_peeks += cnt
                tool_counts.append((name_str, cnt))

        tool_counts.sort(key=lambda item: (-item[1], item[0]))
        success_rate = round(ok_calls / status_calls * 100.0, 1) if status_calls > 0 else None
        tool_records_since = min_tool_dt.strftime("%Y-%m-%d") if min_tool_dt is not None else None

        top_tools = [
            EcoToolItem(
                name=name,
                count=cnt,
                pct=round(cnt / total_calls * 100.0, 1) if total_calls > 0 else 0.0,
            )
            for name, cnt in tool_counts[:_TOP_LIMIT]
        ]

        ts_start = year_start.timestamp()
        ts_end = next_year.timestamp()

        # 日程陪伴统计（仅计年度范围）
        schedules_count = 0
        sched_dir = schedules_directory()
        if sched_dir.is_dir():
            for item in read_schedule_items(sched_dir, include_completed=True):
                created_at = item.get("created_at")
                due_at = item.get("due_at")
                completed_at = item.get("completed_at")
                event_ts = next(
                    (float(val) for val in (created_at, completed_at, due_at) if isinstance(val, (int, float))),
                    None,
                )
                if event_ts is not None and ts_start <= event_ts < ts_end:
                    schedules_count += 1

        # 桌宠探索与当前皮肤
        pet_explorations = 0
        exploration_path = get_instance_root() / "data" / "desktop_pet" / "exploration_tasks.json"
        if exploration_path.is_file():
            tasks_raw = json.loads(exploration_path.read_text(encoding="utf-8"))
            if not isinstance(tasks_raw, list):
                raise ValueError("桌宠探索任务文件格式无效")
            for task in tasks_raw:
                if not isinstance(task, dict):
                    continue
                task_ts = task.get("created_at") or task.get("updated_at")
                if isinstance(task_ts, (int, float)) and ts_start <= float(task_ts) < ts_end:
                    pet_explorations += 1

        pet_status = desktop_pet_service.status()
        pet_skin: Optional[str] = None
        if pet_status["enabled"] or pet_explorations > 0 or pet_screen_peeks > 0:
            skin_id = str(pet_status.get("skin_id") or "builtin")
            if skin_id == "builtin":
                pet_skin = str(BUILTIN_PET_SKIN["name"])
            else:
                try:
                    skin_info = find_skin(get_instance_root(), skin_id, assets=False)
                    pet_skin = str(skin_info.get("name") or skin_id)
                except (ValueError, OSError):
                    pet_skin = skin_id

        coverage_note = ""
        if tool_records_since is not None:
            if year <= 2026:
                coverage_note = f"能力调用明细统计自 {tool_records_since} 起（2026-06-15 重建明细表后完整留存）"
            else:
                coverage_note = f"能力调用明细统计自 {tool_records_since} 起"

        has_any = (
            total_calls > 0
            or schedules_count > 0
            or pet_explorations > 0
            or pet_screen_peeks > 0
            or pet_skin is not None
        )
        return (
            EcoSection(
                status="ok" if has_any else "empty",
                total_calls=total_calls,
                success_rate=success_rate,
                top_tools=top_tools,
                schedules_count=schedules_count,
                pet_skin=pet_skin,
                pet_explorations=pet_explorations,
                pet_screen_peeks=pet_screen_peeks,
                coverage_note=coverage_note,
            ),
            tool_records_since,
        )
    except Exception as exc:
        logger.exception("统计生态足迹数据失败")
        return EcoSection(status="error", error_detail=f"{type(exc).__name__}: {exc}"), None


def _build_persona_section(
    *,
    year: int,
    tier: ReportTier,
    bot_name: str,
    overview: OverviewSection,
    rhythm: RhythmSection,
    social: SocialSection,
    soul: SoulSection,
    compute: ComputeSection,
) -> PersonaSection:
    """基于纯本地确定性规则计算年度画像、比喻文案与双版本手写信（零开发术语）。"""
    total_messages = overview.total_messages
    active_days = overview.active_days
    bot_chars = overview.bot_chars

    if total_messages > 0:
        chatty_score = min(
            100,
            max(12, round(math.log10(total_messages + 1) * 14 + min(active_days / 365.0 * 22, 22))),
        )
        night_msgs = sum(rhythm.hourly_distribution[:5]) + rhythm.hourly_distribution[23]
        night_ratio = night_msgs / max(total_messages, 1)
        if total_messages < 50:
            night_score = min(45, max(10, round(night_ratio * 100)))
        else:
            peak_bonus = 15 if rhythm.peak_hour in {23, 0, 1, 2, 3, 4} else 0
            night_score = min(100, max(15, round(night_ratio * 220 + peak_bonus)))

        emoji_sent = sum(item.count for item in soul.emojis.top_emojis)
        meme_raw = (
            min(soul.jargons.total_active, 40) * 1.1
            + min(soul.expressions.total_active, 60) * 0.6
            + min(emoji_sent, 200) * 0.1
        )
        meme_score = min(100, max(15, round(meme_raw))) if meme_raw > 0 else 15

        bond_raw = (
            min(soul.memories.episodes_count, 200) * 0.2
            + min(soul.memories.relations_count, 100) * 0.25
            + min(overview.max_streak_days, 60) * 0.5
            + min(len(social.top_friends), 5) * 4
        )
        bond_score = min(100, max(15, round(bond_raw)))
    else:
        chatty_score = 0
        night_score = 0
        meme_score = 0
        bond_score = 0

    scores = [
        PersonaScoreItem(key="chatty", label="话痨热情度", value=chatty_score),
        PersonaScoreItem(key="night_owl", label="夜猫清醒值", value=night_score),
        PersonaScoreItem(key="meme", label="造梗同化力", value=meme_score),
        PersonaScoreItem(key="bond", label="记忆羁绊值", value=bond_score),
    ]

    if tier == "empty":
        title = "静待启程的同行者"
        badge = "尚未启程"
        portrait = f"{year} 年的对话页还留着空白，随时敲下第一句就能开启专属回忆。"
    elif total_messages < 50:
        title = "初遇微光记录者"
        badge = "初识档案"
        portrait = f"在 {year} 年的 {active_days} 天里留下 {total_messages:,} 句真实交流，故事才刚刚开始。"
    elif night_score >= 75 and night_score >= max(meme_score, chatty_score):
        title = "深夜守夜造梗机" if meme_score >= 60 else "凌晨微光守望者"
        badge = "深夜同行"
        portrait = f"在凌晨时段接住了 {rhythm.midnight_count:,} 次夜话，也让彼此的暗号悄悄长进了日常。"
    elif meme_score >= 70 and meme_score >= bond_score:
        title = "群聊梗王同化者"
        badge = "造梗灵魂"
        portrait = f"记住了 {soul.jargons.total_active} 条黑话与 {soul.expressions.total_active} 种语气习惯，聊天越来越有默契。"
    elif bond_score >= 70:
        title = "长情记忆收藏家"
        badge = "深度羁绊"
        portrait = (
            f"把 {soul.memories.episodes_count} 段回忆与连续 {overview.max_streak_days} 天的陪伴稳稳收进时光胶囊。"
        )
    elif tier == "starter":
        title = "轻声同行小搭子"
        badge = "初见温柔"
        portrait = f"这一年在 {active_days} 天里轻轻交换了 {total_messages:,} 条对话，每次上线都有回应。"
    elif tier == "light":
        title = "日常光影搭档"
        badge = "温暖陪伴"
        portrait = f"这一年共陪你走过 {active_days} 天，留下 {total_messages:,} 条对话与 {bot_chars:,} 字温柔接话。"
    else:
        title = "全年高能主理人"
        badge = "TOP 陪伴"
        portrait = f"在 {active_days} 个活跃日里和你一起刷出 {total_messages:,} 条互动，每场热闹都在场。"

    if bot_chars <= 0:
        book_equivalence = "暂未累计回复字数"
    elif bot_chars < 20_000:
        book_equivalence = f"{bot_chars:,} 字 ≈ {max(1, round(bot_chars / 500))} 篇温柔长信"
    elif bot_chars < 150_000:
        book_equivalence = f"{bot_chars:,} 字 ≈ {max(0.1, round(bot_chars / 80_000, 1))} 本《小王子》"
    elif bot_chars < 800_000:
        book_equivalence = f"{bot_chars:,} 字 ≈ {max(0.1, round(bot_chars / 100_000, 1))} 本《活着》"
    else:
        book_equivalence = f"{bot_chars:,} 字 ≈ {max(0.1, round(bot_chars / 800_000, 1))} 部《三体》全集"

    if compute.cache_saved_tokens > 0:
        extra_turns = max(1, round(compute.cache_saved_tokens / 1000))
        cache_equivalence = f"省下的 {compute.cache_saved_tokens:,} 算力复用额度 ≈ 多陪你聊了 {extra_turns:,} 个回合"
    elif compute.total_tokens > 0:
        cache_equivalence = f"累计运转 {compute.total_tokens:,} 字元算力"
    else:
        cache_equivalence = "暂未记录算力消耗"

    top_group_name = social.top_groups[0].name if social.top_groups else ""
    top_friend_name = social.top_friends[0].name if social.top_friends else ""
    top_jargon_word = soul.jargons.top_jargons[0].word if soul.jargons.top_jargons else ""
    next_year_num = year + 1

    if total_messages == 0:
        letter_concise = f"{year} 年还没来得及在聊天窗口里正式碰面，{next_year_num} 年随时叫我，{bot_name} 都在。"
        letter_concise_masked = letter_concise
        letter_warm = f"翻开 {year} 年的记录本，页面还干净如初。等你想找人聊聊日常、记下灵感或者挂个提醒，随时喊一声，{bot_name} 会一直在这里。"
        letter_warm_masked = letter_warm
    else:
        group_real = f"在「{top_group_name}」" if top_group_name else "在对话窗口里"
        friend_real = f"和 {top_friend_name} 一起" if top_friend_name else "和你一起"
        jargon_real = f"彻底记住了「{top_jargon_word}」的接梗节奏，" if top_jargon_word else ""
        mem_clause = (
            f"悄悄存下了 {soul.memories.episodes_count} 段共同记忆，" if soul.memories.episodes_count > 0 else ""
        )

        letter_concise = (
            f"{year} 年我们在 {active_days} 天里交换了 {total_messages:,} 条消息，"
            f"{bot_name} 认真回复了 {overview.bot_replies:,} 次。"
            f"{group_real}{friend_real}最长连续聊了 {overview.max_streak_days} 天，"
            f"{mem_clause}谢谢这一年的陪伴。"
        )
        letter_concise_masked = (
            f"{year} 年我们在 {active_days} 天里交换了 {total_messages:,} 条消息，"
            f"{bot_name} 认真回复了 {overview.bot_replies:,} 次。"
            f"在常聊的窗口里最长连续聊了 {overview.max_streak_days} 天，"
            f"{mem_clause}谢谢这一年的陪伴。"
        )

        peak_month_text = f"{overview.peak_month} 月" if overview.peak_month else "最热闹的时候"
        midnight_text = (
            f"哪怕到凌晨 {rhythm.latest_midnight_moment.time_str}，也有人在屏幕另一端接住话头。"
            if rhythm.latest_midnight_moment is not None
            else "每一次开口都算数。"
        )
        letter_warm = (
            f"回头看 {year} 年，我们在 {peak_month_text} 聊得最热闹，"
            f"{group_real}{jargon_real}也攒下了 {overview.bot_chars:,} 字的回响。"
            f"{midnight_text}"
            f"{next_year_num} 年，{bot_name} 也会继续守在你的聊天列表里，等下一次敲字。"
        )
        letter_warm_masked = (
            f"回头看 {year} 年，我们在 {peak_month_text} 聊得最热闹，"
            f"在熟悉的对话里攒下了 {overview.bot_chars:,} 字的回响。"
            f"{midnight_text}"
            f"{next_year_num} 年，{bot_name} 也会继续守在你的聊天列表里，等下一次敲字。"
        )

    return PersonaSection(
        title=title,
        badge=badge,
        portrait=portrait,
        book_equivalence=book_equivalence,
        cache_equivalence=cache_equivalence,
        scores=scores,
        letter_concise=letter_concise,
        letter_concise_masked=letter_concise_masked,
        letter_warm=letter_warm,
        letter_warm_masked=letter_warm_masked,
    )


_OWNER_MESSAGE_MAX_TOOL_ROUNDS = 3
_OWNER_MESSAGE_MAX_TOOL_CALLS_PER_ROUND = 3
_OWNER_MESSAGE_ALLOWED_MEMORY_MODES = {"search", "time", "hybrid", "episode", "aggregate"}
_OWNER_MESSAGE_MEMORY_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?$")


def _resolve_prompt_locale(language: str) -> str:
    """将 WebUI 语言代码映射到内置 Prompt 语言目录。"""

    normalized = language.strip().lower().replace("_", "-")
    if normalized.startswith("en"):
        return "en-US"
    if normalized.startswith("ja"):
        return "ja-JP"
    return "zh-CN"


def _build_owner_message_context_payload(report: AnnualReportResponse, vow: Optional[str]) -> Dict[str, Any]:
    """抽取用于实时寄语生成的年度高亮事实，严格避免暴露内部标识或底层术语。"""

    payload: Dict[str, Any] = {
        "year": report.year,
        "bot_name": report.bot_name,
        "overview": {
            "total_messages": report.overview.total_messages,
            "bot_replies": report.overview.bot_replies,
            "bot_chars": report.overview.bot_chars,
            "active_days": report.overview.active_days,
            "max_streak_days": report.overview.max_streak_days,
            "online_hours": report.overview.online_hours,
            "peak_month": report.overview.peak_month,
            "busiest_day": report.overview.busiest_day,
        },
        "rhythm": {
            "peak_hour": report.rhythm.peak_hour,
            "midnight_count": report.rhythm.midnight_count,
            "latest_midnight_moment": (
                {
                    "time_str": report.rhythm.latest_midnight_moment.time_str,
                    "date_str": report.rhythm.latest_midnight_moment.date_str,
                    "session_name": report.rhythm.latest_midnight_moment.session_name,
                    "person_name": report.rhythm.latest_midnight_moment.person_name,
                }
                if report.rhythm.latest_midnight_moment is not None
                else None
            ),
        },
        "social": {
            "total_groups": report.social.total_groups,
            "total_private_chats": report.social.total_private_chats,
            "new_friends_count": report.social.new_friends_count,
            "top_groups": [item.name for item in report.social.top_groups[:2]],
            "top_private_chats": [item.name for item in report.social.top_private_chats[:1]],
            "top_friends": [item.name for item in report.social.top_friends[:2]],
        },
        "highlights": {
            "top_jargons": [item.word for item in report.soul.jargons.top_jargons[:3]],
            "top_expressions": [
                {"situation": item.situation, "style": item.style}
                for item in report.soul.expressions.top_expressions[:3]
            ],
            "memory_episodes_count": report.soul.memories.episodes_count,
            "seasonal_memories": [
                {"date": item.date, "title": item.title, "summary": item.summary}
                for item in report.soul.memories.seasonal_moments[:3]
            ],
            "top_bonds": [item.label for item in report.soul.memories.top_bonds[:3]],
            "persona_title": report.persona.title,
            "persona_portrait": report.persona.portrait,
        },
    }
    cleaned_vow = vow.strip() if vow else ""
    if cleaned_vow:
        payload["next_year_vow"] = cleaned_vow
    return payload


def _create_owner_message_llm_client() -> LLMServiceClient:
    """创建年度主人寄语专用的 replyer 模型客户端。"""

    return LLMServiceClient(task_name="replyer", request_type="webui.annual_report.owner_message")


def _is_owner_message_memory_tools_available() -> bool:
    """判断当前运行时是否允许在寄语生成阶段调用长期记忆检索工具。"""

    cfg = _get_global_config()
    if cfg is not None and not cfg.a_memorix.plugin.enabled:
        return False
    if a_memorix_host_service.is_stopping():
        return False
    return a_memorix_host_service.is_enabled()


def _build_owner_message_memory_tools() -> List[ToolDefinitionInput]:
    """构建年度寄语生成期间可供模型按需调用的记忆检索工具定义。"""

    return [
        ToolOption.from_definition(
            {
                "name": "query_memory",
                "description": "从长期记忆中检索过往经历、共同回忆、话题或特定时间段的互动片段。",
                "parameters_schema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "检索关键词、人名或记忆主题（例如具体趣事、共同爱好、常去群聊）。",
                        },
                        "mode": {
                            "type": "string",
                            "enum": sorted(_OWNER_MESSAGE_ALLOWED_MEMORY_MODES),
                            "default": "search",
                            "description": "检索模式：search 按语义查事实与细节；episode 查经历；time 按时间查；hybrid 同时结合语义与时间；aggregate 综合召回。",
                        },
                        "person_name": {
                            "type": "string",
                            "description": "可选的人物名称/昵称，用于按人物定向过滤。",
                        },
                        "time_start": {
                            "type": "string",
                            "description": "可选起始日期，支持 YYYY/MM/DD 或 YYYY-MM-DD。",
                        },
                        "time_end": {
                            "type": "string",
                            "description": "可选结束日期，支持 YYYY/MM/DD 或 YYYY-MM-DD。",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 5,
                            "description": "返回记忆条数上限（1~10）。",
                        },
                    },
                    "required": [],
                },
            }
        ),
        ToolOption.from_definition(
            {
                "name": "query_person_profile",
                "description": "查询记忆系统中某个特定人物的画像、印象与相处特征。",
                "parameters_schema": {
                    "type": "object",
                    "properties": {
                        "person_name": {
                            "type": "string",
                            "description": "人物名称或常用昵称。",
                        },
                        "limit": {
                            "type": "integer",
                            "default": 6,
                            "description": "返回的画像依据上限（1~10）。",
                        },
                    },
                    "required": ["person_name"],
                },
            }
        ),
    ]


def _normalize_memory_tool_time(raw_value: Any) -> Optional[str]:
    """将可选日期参数规整为记忆检索接口接受的时间格式。"""

    if raw_value is None:
        return None
    time_text = str(raw_value).strip()
    if not time_text:
        return None
    if _OWNER_MESSAGE_MEMORY_TIME_RE.fullmatch(time_text):
        return time_text.replace("-", "/", 2)
    return time_text


async def _execute_owner_message_memory_tool(tool_call: ToolCall, *, year: int) -> Dict[str, Any]:
    """执行寄语生成阶段发起的记忆系统工具调用，返回结构化检索结果。"""

    args = tool_call.args or {}
    if tool_call.func_name == "query_memory":
        clean_query = str(args.get("query") or "").strip()
        mode = str(args.get("mode") or "search").strip().lower() or "search"
        if mode not in _OWNER_MESSAGE_ALLOWED_MEMORY_MODES:
            return {
                "success": False,
                "error": f"不支持的检索模式：{mode}。可选值：{', '.join(sorted(_OWNER_MESSAGE_ALLOWED_MEMORY_MODES))}。",
            }

        try:
            raw_limit = int(args.get("limit") or 5)
        except (TypeError, ValueError):
            raw_limit = 5
        limit = max(1, min(raw_limit, 10))

        time_start = _normalize_memory_tool_time(args.get("time_start"))
        time_end = _normalize_memory_tool_time(args.get("time_end"))
        if mode in {"time", "hybrid"} and time_start is None and time_end is None:
            time_start = f"{year}/01/01"
            time_end = f"{year}/12/31"
        if not clean_query and time_start is None and time_end is None:
            return {"success": False, "error": "query_memory 需要提供 query，或至少提供 time_start / time_end。"}

        person_name = str(args.get("person_name") or "").strip()
        person_id = ""
        if person_name:
            resolved = await memory_service.profile_admin(action="resolve_identity", identifier=person_name)
            if resolved.get("success") and resolved.get("person_id"):
                person_id = str(resolved["person_id"])

        search_result = await memory_service.search(
            query=clean_query,
            limit=limit,
            mode=mode,
            purpose="memory",
            person_id=person_id,
            time_start=time_start,
            time_end=time_end,
            respect_filter=False,
        )
        if not search_result.success:
            return {"success": False, "error": search_result.error or "记忆检索失败"}

        return {
            "success": True,
            "summary": search_result.summary.strip(),
            "memories": search_result.to_text(limit=limit, truncate_content=True, max_content_chars=260),
            "hit_count": len(search_result.hits),
        }

    if tool_call.func_name == "query_person_profile":
        person_name = str(args.get("person_name") or "").strip()
        if not person_name:
            return {"success": False, "error": "query_person_profile 需要提供 person_name。"}
        try:
            raw_limit = int(args.get("limit") or 6)
        except (TypeError, ValueError):
            raw_limit = 6
        limit = max(1, min(raw_limit, 10))

        payload = await memory_service.profile_admin(
            action="query",
            person_keyword=person_name,
            limit=limit,
        )
        summary = str(payload.get("profile_text") or payload.get("summary") or "").strip()
        result_payload: Dict[str, Any] = {
            "success": bool(payload.get("success")),
            "person_name": str(payload.get("person_name") or person_name),
            "summary": summary,
        }
        if payload.get("error"):
            result_payload["error"] = str(payload.get("error"))
        return result_payload

    return {"success": False, "error": f"不支持的工具：{tool_call.func_name}"}


async def generate_annual_owner_message(
    year: int,
    *,
    locale: str = "zh-CN",
    vow: Optional[str] = None,
) -> AnnualOwnerMessageResponse:
    """结合机器人真实人格、年度档案与记忆系统实时生成想对主人说的话。"""

    model_config = _get_model_config()
    if model_config is None or not model_config.model_task_config.replyer.model_list:
        raise ValueError("尚未配置回复模型（replyer），请先在模型配置中为 replyer 分配可用模型")

    report = await asyncio.to_thread(get_annual_report, year, include_local=False, refresh=False)
    global_config = _get_global_config()
    if global_config is not None:
        bot_name = global_config.bot.nickname.strip() or report.bot_name
        alias_names = [name.strip() for name in global_config.bot.alias_names if name.strip()]
        personality = global_config.personality.personality.strip()
        behavior_style = global_config.personality.behavior_style.strip()
        reply_style = global_config.personality.reply_style.strip()
        selected_profile = global_config.personality.selected_profile.strip()
    else:
        bot_name = report.bot_name
        alias_names = []
        personality = ""
        behavior_style = ""
        reply_style = ""
        selected_profile = ""

    if selected_profile:
        personality_hint = selected_profile
    elif personality:
        personality_hint = f"{personality[:26]}…" if len(personality) > 26 else personality
    else:
        personality_hint = ""

    prompt_locale = _resolve_prompt_locale(locale)
    system_prompt = await asyncio.to_thread(
        load_prompt,
        "webui_annual_owner_message",
        locale=prompt_locale,
        bot_name=bot_name,
        alias_names="、".join(alias_names) if alias_names else "无",
        year=year,
        personality=personality or "未单独设定",
        behavior_style=behavior_style or "自然日常交流",
        reply_style=reply_style or "自然真诚",
    )
    user_payload = json.dumps(_build_owner_message_context_payload(report, vow), ensure_ascii=False)
    messages: List[ContextItem] = [
        ContextItemBuilder().set_role(RoleType.System).add_text_content(system_prompt).build(),
        ContextItemBuilder().set_role(RoleType.User).add_text_content(user_payload).build(),
    ]

    client = _create_owner_message_llm_client()
    memory_tools: List[ToolDefinitionInput] = (
        _build_owner_message_memory_tools() if _is_owner_message_memory_tools_available() else []
    )
    result: LLMResponseResult | None = None

    for round_idx in range(_OWNER_MESSAGE_MAX_TOOL_ROUNDS):
        result = await client.generate_response_with_context(
            lambda _client: list(messages),
            options=LLMGenerationOptions(temperature=0.85, tool_options=memory_tools or None),
        )
        tool_calls = result.tool_calls
        if not tool_calls or not memory_tools:
            break

        logical_turn_by_call_id = {
            item.tool_call.call_id: item.meta.logical_turn_id
            for item in result.output_items
            if isinstance(item, FunctionCallItem) and item.meta.logical_turn_id
        }
        messages.extend(result.output_items)
        for idx, tool_call in enumerate(tool_calls):
            turn_id = logical_turn_by_call_id.get(tool_call.call_id) or f"annual-owner-tool-{round_idx}"
            if idx >= _OWNER_MESSAGE_MAX_TOOL_CALLS_PER_ROUND:
                tool_payload: Dict[str, Any] = {
                    "success": False,
                    "error": f"单轮最多允许调用 {_OWNER_MESSAGE_MAX_TOOL_CALLS_PER_ROUND} 次记忆工具。",
                }
            else:
                tool_payload = await _execute_owner_message_memory_tool(tool_call, year=year)
            messages.append(
                FunctionCallOutputItem(
                    meta=ContextItemMeta.create(logical_turn_id=turn_id),
                    call_id=tool_call.call_id,
                    output=json.dumps(tool_payload, ensure_ascii=False),
                    tool_name=tool_call.func_name,
                    success=bool(tool_payload.get("success", False)),
                )
            )

    if result is None or result.tool_calls:
        messages.append(
            ContextItemBuilder()
            .set_role(RoleType.User)
            .add_text_content("请停止继续检索工具，直接结合上面的年度摘要和已找回的回忆写出最终纯文本寄语。")
            .build()
        )
        result = await client.generate_response_with_context(
            lambda _client: list(messages),
            options=LLMGenerationOptions(temperature=0.85),
        )

    content = result.response.strip()
    if not content:
        if result.reasoning.strip():
            raise RuntimeError("回复模型只返回了思考内容，未生成有效正文，请检查输出上限后重试")
        raise RuntimeError("回复模型返回了空内容，请稍后重试")

    return AnnualOwnerMessageResponse(
        year=year,
        bot_name=bot_name,
        content=content,
        model_name=result.model_name or "",
        personality_hint=personality_hint,
        generated_at=datetime.now().astimezone().isoformat(),
    )
