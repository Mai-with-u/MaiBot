from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Literal, Optional, Protocol, Tuple
from weakref import WeakKeyDictionary
from fastapi import APIRouter, Body, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlmodel import col, select

import anyio
import asyncio
import json
import re
import shutil
import sqlite3
import threading
import tomlkit
import uuid

from src.A_memorix.core.image.component_paths import iter_message_image_components
from src.A_memorix.core.storage.metadata_store import MetadataStore
from src.A_memorix.host_service import a_memorix_host_service
from src.A_memorix.runtime_registry import get_runtime_kernel
from src.chat.message_receive.chat_manager import chat_manager as _chat_manager
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.person_info_data_model import parse_group_cardname_json
from src.common.database.database import get_db_session
from src.common.database.database_model import ChatSession, Messages, PersonInfo
from src.common.logger import get_logger
from src.config.config import config_manager
from src.person_info.person_info import resolve_person_id_for_memory
from src.services.memory_flow_service import memory_automation_service
from src.services.memory_service import MemorySearchResult, memory_service
from src.webui.services.chat_display_resolver import (
    batch_latest_message_identities,
    load_chat_sessions,
    session_display_name,
)


router = APIRouter(prefix="/memory", tags=["memory"])

logger = get_logger("webui.memory")


class _ChatNameSource(Protocol):
    session_id: str
    platform: str
    group_id: Optional[str]
    group_name: Optional[str]
    user_id: Optional[str]
    user_nickname: Optional[str]
    user_cardname: Optional[str]
    account_id: Optional[str]
compat_router = APIRouter(prefix="/api", tags=["memory-compat"])
STAGING_ROOT: Optional[Path] = None


def _upload_staging_root() -> Path:
    if STAGING_ROOT is not None:
        return STAGING_ROOT
    return a_memorix_host_service.get_runtime_data_dir() / "imports" / "staging"


class NodeRequest(BaseModel):
    name: str = Field(..., min_length=1)
    reason: str = ""
    updated_by: str = "webui"


class NodeRenameRequest(BaseModel):
    old_name: str = Field(..., min_length=1)
    new_name: str = Field(..., min_length=1)
    reason: str = ""
    updated_by: str = "webui"


class EdgeCreateRequest(BaseModel):
    subject: str = Field(..., min_length=1)
    predicate: str = Field(..., min_length=1)
    object: str = Field(..., min_length=1)
    confidence: float = Field(1.0, ge=0.0, le=1.0)
    reason: str = ""
    updated_by: str = "webui"


class EdgeDeleteRequest(BaseModel):
    hash: str = ""
    subject: str = ""
    object: str = ""
    reason: str = ""
    updated_by: str = "webui"


class EdgeWeightRequest(BaseModel):
    hash: str = ""
    subject: str = ""
    object: str = ""
    weight: float = Field(..., ge=0.0, le=1.0)
    reason: str = ""
    updated_by: str = "webui"


class SourceDeleteRequest(BaseModel):
    source: str = Field(..., min_length=1)


class SourceBatchDeleteRequest(BaseModel):
    sources: list[str] = Field(default_factory=list)


class EpisodeRebuildRequest(BaseModel):
    source: str = ""
    sources: list[str] = Field(default_factory=list)
    all: bool = False


class EpisodeProcessPendingRequest(BaseModel):
    limit: int = Field(20, ge=1, le=200)
    max_retry: int = Field(3, ge=1, le=20)


class ImageObservationRequest(BaseModel):
    occurrence_id: str = Field(..., min_length=1)
    text: str = Field(..., min_length=1)
    confirm_status: str = "confirmed"
    supersedes_id: str = ""


class ProfileOverrideRequest(BaseModel):
    person_id: str = Field(..., min_length=1)
    override_text: str = ""
    updated_by: str = ""
    source: str = "webui"


class ProfileAliasesRequest(BaseModel):
    aliases: list[str] = Field(..., min_length=1, max_length=100)
    updated_by: str = ""
    source: str = "webui"


class ProfileEvidenceCorrectRequest(BaseModel):
    evidence_type: str = Field(..., min_length=1)
    hash: str = Field(..., min_length=1)
    requested_by: str = "webui"
    reason: str = "profile_evidence_correction"
    refresh: bool = True
    limit: int = Field(12, ge=1, le=100)


class FactCreateRequest(BaseModel):
    scope_type: str = "person"
    scope_id: str = Field(..., min_length=1)
    fact_key: str = Field(..., min_length=1)
    value_text: str = Field(..., min_length=1)
    polarity: str = "positive"
    cardinality: str = "set"
    stability: str = "stable"
    profile_section: str = "stable_facts"
    authority: str = "manual"
    confidence: float = Field(1.0, ge=0.0, le=1.0)
    valid_from: Optional[float] = None
    valid_to: Optional[float] = None
    reason: str = "webui_fact_create"
    updated_by: str = "webui"


class FactUpdateRequest(BaseModel):
    fact_key: Optional[str] = None
    value_text: Optional[str] = None
    polarity: Optional[str] = None
    cardinality: Optional[str] = None
    stability: Optional[str] = None
    profile_section: Optional[str] = None
    authority: Optional[str] = None
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0)
    valid_from: Optional[float] = None
    valid_to: Optional[float] = None
    reason: str = "webui_fact_update"
    updated_by: str = "webui"


class FactStatusRequest(BaseModel):
    reason: str = ""
    requested_by: str = "webui"


class ImportChatTarget(BaseModel):
    """记忆导入可选择的聊天流。"""

    chat_id: str
    chat_name: str
    platform: Optional[str] = None
    group_id: Optional[str] = None
    user_id: Optional[str] = None
    account_id: Optional[str] = None
    scope: Optional[str] = None
    is_group: bool = False
    last_active_at: Optional[float] = None


class ImportChatTargetsResponse(BaseModel):
    success: bool
    data: list[ImportChatTarget]


class MemoryTimelineChat(BaseModel):
    chat_id: str
    chat_name: str
    platform: Optional[str] = None
    group_id: Optional[str] = None
    user_id: Optional[str] = None
    account_id: Optional[str] = None
    is_group: bool = False


class MemoryTimelineRange(BaseModel):
    time_start: Optional[float] = None
    time_end: Optional[float] = None
    min_time: Optional[float] = None
    max_time: Optional[float] = None


class MemoryTimelineJumpTarget(BaseModel):
    tab: str
    params: dict[str, Any] = Field(default_factory=dict)


class MemoryTimelineEvent(BaseModel):
    event_id: str
    event_type: str
    category: str
    occurred_at: float
    chat_id: str
    chat_name: str
    title: str
    summary: str
    object_count: int = 1
    key_id: str = ""
    source: str = ""
    attribution: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    jump_target: MemoryTimelineJumpTarget


class MemoryTimelineResponse(BaseModel):
    success: bool
    chat: MemoryTimelineChat
    range: MemoryTimelineRange
    items: list[MemoryTimelineEvent]
    summary: dict[str, Any]


class MaintainRequest(BaseModel):
    target: str = Field(..., min_length=1)
    hours: Optional[float] = None


class AutoSaveRequest(BaseModel):
    enabled: bool


class VectorRebuildRequest(BaseModel):
    dry_run: bool = False
    batch_size: int = Field(32, ge=1, le=512)
    include_relations: Optional[bool] = None


class MemoryConfigUpdateRequest(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)


class MemoryRawConfigUpdateRequest(BaseModel):
    config: str = ""


class TuningApplyProfileRequest(BaseModel):
    profile: dict[str, Any] = Field(default_factory=dict)
    reason: str = "manual"
    validate_result: bool = Field(default=True, alias="validate")


class TuningApplyBestRequest(BaseModel):
    persist: bool = False
    validate_result: bool = Field(default=True, alias="validate")


class V5ActionRequest(BaseModel):
    target: str = Field(..., min_length=1)
    strength: Optional[float] = Field(default=None, ge=0.0)
    reason: str = ""
    updated_by: str = "webui"


class DeleteActionRequest(BaseModel):
    mode: str = Field(..., min_length=1)
    selector: dict[str, Any] | str = Field(default_factory=dict)
    reason: str = ""
    requested_by: str = "webui"


class DeleteRestoreRequest(BaseModel):
    operation_id: str = ""
    mode: str = ""
    selector: dict[str, Any] | str = Field(default_factory=dict)
    reason: str = ""
    requested_by: str = "webui"


class DeletePurgeRequest(BaseModel):
    grace_hours: Optional[float] = Field(default=None, ge=0.0)
    limit: int = Field(1000, ge=1, le=5000)


class MemoryCorrectionTarget(BaseModel):
    type: Literal["paragraph", "relation"]
    id: str = Field(..., min_length=1)


class MemoryCorrectionPreviewRequest(BaseModel):
    request_text: str = Field(..., min_length=1)
    targets: Optional[List[MemoryCorrectionTarget]] = Field(default=None, min_length=1)
    scope: str = "person_profile"
    person_id: str = ""
    person_keyword: str = ""
    chat_id: str = ""
    limit: Optional[int] = Field(default=None, ge=1)
    requested_by: str = "webui"
    reason: str = ""


class MemoryCorrectionExecuteRequest(BaseModel):
    plan_id: str = Field(..., min_length=1)
    confirmed: bool = True
    requested_by: str = "webui"
    reason: str = ""


class MemoryCorrectionRollbackRequest(BaseModel):
    requested_by: str = "webui"
    reason: str = ""


class FeedbackRollbackRequest(BaseModel):
    requested_by: str = "webui"
    reason: str = ""


def _build_import_guide_markdown(settings: dict[str, Any]) -> str:
    path_aliases_raw = settings.get("path_aliases")
    path_aliases = path_aliases_raw if isinstance(path_aliases_raw, dict) else {}
    alias_lines = [
        f"- `{name}` -> `{path}`"
        for name, path in sorted(path_aliases.items())
        if str(name).strip() and str(path).strip()
    ]
    if not alias_lines:
        alias_lines = ["- 当前未配置路径别名"]
    return "\n".join(
        [
            "# 长期记忆导入说明",
            "",
            "支持的导入方式：",
            "- 上传文件：适合零散文档、日志、聊天导出文本。",
            "- 粘贴文本：适合一次性导入少量整理好的内容。",
            "- Raw Scan：扫描白名单目录内的原始文本文件。",
            "- LPMM OpenIE / Convert：处理既有 LPMM 数据。",
            "- Temporal Backfill：补回已有数据中的时间信息。",
            "- MaiBot Migration：从宿主数据库迁移历史聊天记忆。",
            "",
            "当前路径别名：",
            *alias_lines,
            "",
            "执行建议：",
            "- 首次导入先小批量试跑，确认切分和抽取结果正常。",
            "- 大批量导入时优先关注任务状态、失败块与重试结果。",
            "- 若路径解析失败，请先检查路径别名与相对路径是否仍然有效。",
        ]
    )


def _unwrap_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    raw = payload if isinstance(payload, dict) else {}
    nested = raw.get("payload")
    if isinstance(nested, dict):
        return dict(nested)
    return dict(raw)


def _get_chat_name(chat_session: _ChatNameSource, latest_messages: dict[str, dict[str, Any]]) -> str:
    chat_id = str(chat_session.session_id or "").strip()
    if name := _chat_manager.get_session_name(chat_id):
        return name
    return session_display_name(chat_session, latest_identity=latest_messages.get(chat_id))


async def _validate_import_chat_id(payload: Dict[str, Any]) -> Dict[str, Any]:
    if "payload" in payload and not isinstance(payload["payload"], dict):
        raise HTTPException(status_code=400, detail="payload 必须为对象")
    normalized = _unwrap_payload(payload)
    raw_chat_id = normalized.get("chat_id")
    if raw_chat_id is not None and not isinstance(raw_chat_id, str):
        raise HTTPException(status_code=400, detail="chat_id 必须为字符串")
    chat_id = raw_chat_id.strip() if raw_chat_id is not None else ""
    if not chat_id:
        normalized.pop("chat_id", None)
        return normalized
    chat_session = await asyncio.to_thread(_chat_manager.get_existing_session_by_session_id, chat_id)
    if chat_session is None:
        raise HTTPException(status_code=400, detail=f"聊天流不存在: {chat_id}")
    normalized["chat_id"] = chat_session.session_id
    return normalized


def _normalize_chat_lookup_token(value: Any) -> str:
    return "".join(str(value or "").strip().lower().split())


def _compact_chat_lookup_tokens(parts: list[Any]) -> list[str]:
    seen: set[str] = set()
    tokens: list[str] = []
    for part in parts:
        token = str(part or "").strip()
        if not token or token in seen:
            continue
        seen.add(token)
        tokens.append(token)
    return tokens


def _get_chat_session_lookup_tokens(
    chat_session: ChatSession,
    latest_messages: dict[str, dict[str, Any]],
) -> list[str]:
    chat_id = str(chat_session.session_id or "").strip()
    latest_message = latest_messages.get(chat_id) or {}
    group_id = str(chat_session.group_id or latest_message.get("group_id") or "").strip()
    user_id = str(chat_session.user_id or latest_message.get("user_id") or "").strip()
    group_name = str(chat_session.group_name or latest_message.get("group_name") or "").strip()
    private_name = str(
        chat_session.user_cardname
        or chat_session.user_nickname
        or latest_message.get("user_cardname")
        or latest_message.get("user_nickname")
        or ""
    ).strip()
    chat_name = _get_chat_name(chat_session, latest_messages)

    return _compact_chat_lookup_tokens(
        [
            chat_id,
            chat_name,
            chat_session.platform,
            chat_session.account_id,
            chat_session.scope,
            group_id,
            group_name,
            f"群聊{group_id}" if group_id else "",
            user_id,
            private_name,
            f"用户{user_id}" if user_id else "",
            f"{private_name}的私聊" if private_name else "",
        ]
    )


def _score_chat_session_lookup(query_token: str, tokens: list[str]) -> int:
    normalized_tokens = [_normalize_chat_lookup_token(token) for token in tokens]
    normalized_tokens = [token for token in normalized_tokens if token]
    if not query_token or not normalized_tokens:
        return 0
    if query_token in normalized_tokens:
        return 100
    if any(token.startswith(query_token) for token in normalized_tokens):
        return 85
    if any(len(token) >= 4 and query_token.startswith(token) for token in normalized_tokens):
        return 75
    if any(query_token in token for token in normalized_tokens):
        return 65
    if any(len(token) >= 4 and token in query_token for token in normalized_tokens):
        return 55
    return 0


def _format_chat_session_lookup_label(chat_session: ChatSession, latest_messages: dict[str, dict[str, Any]]) -> str:
    chat_id = str(chat_session.session_id or "").strip()
    chat_name = _get_chat_name(chat_session, latest_messages)
    group_id = str(chat_session.group_id or "").strip()
    user_id = str(chat_session.user_id or "").strip()
    identifier = group_id or user_id or chat_id
    return f"{chat_name}({identifier})" if identifier and identifier != chat_name else chat_name


def _resolve_memory_correction_chat_id(chat_id: str) -> str:
    raw_chat_id = str(chat_id or "").strip()
    if not raw_chat_id:
        return ""
    real_chat_session = _chat_manager.get_existing_session_by_session_id(raw_chat_id)
    if real_chat_session is not None:
        return str(real_chat_session.session_id or raw_chat_id).strip()

    query_token = _normalize_chat_lookup_token(raw_chat_id)
    if not query_token:
        return raw_chat_id

    with get_db_session() as session:
        rows = list(
            session.exec(
                select(ChatSession).order_by(
                    col(ChatSession.last_active_timestamp).desc(),
                    col(ChatSession.created_timestamp).desc(),
                )
            ).all()
        )
        session_ids = [str(chat_session.session_id or "").strip() for chat_session in rows]
        latest_messages = batch_latest_message_identities([item for item in session_ids if item], session)

    scored_rows: list[tuple[int, ChatSession]] = []
    for chat_session in rows:
        session_id = str(chat_session.session_id or "").strip()
        if not session_id:
            continue
        tokens = _get_chat_session_lookup_tokens(chat_session, latest_messages)
        score = _score_chat_session_lookup(query_token, tokens)
        if score > 0:
            scored_rows.append((score, chat_session))

    if not scored_rows:
        return raw_chat_id

    scored_rows.sort(key=lambda item: item[0], reverse=True)
    best_score = scored_rows[0][0]
    best_rows = [chat_session for score, chat_session in scored_rows if score == best_score]
    if len(best_rows) > 1:
        candidates = "、".join(_format_chat_session_lookup_label(item, latest_messages) for item in best_rows[:5])
        raise HTTPException(
            status_code=400,
            detail=f"聊天流匹配不唯一: {raw_chat_id}，请填写更完整的名称、群号、用户 ID 或 session_id。候选：{candidates}",
        )

    return str(best_rows[0].session_id or raw_chat_id).strip()


def _timeline_chat_from_session(chat_session: _ChatNameSource) -> MemoryTimelineChat:
    chat_id = str(chat_session.session_id or "").strip()
    with get_db_session(auto_commit=False) as session:
        latest_messages = batch_latest_message_identities([chat_id], session)
    return MemoryTimelineChat(
        chat_id=chat_id,
        chat_name=_get_chat_name(chat_session, latest_messages),
        platform=chat_session.platform,
        group_id=chat_session.group_id,
        user_id=chat_session.user_id,
        account_id=chat_session.account_id,
        is_group=bool(chat_session.group_id),
    )


def _timeline_sources_for_chat(chat_id: str) -> set[str]:
    token = str(chat_id or "").strip()
    if not token:
        return set()
    return {
        f"chat_summary:{token}",
        f"memory:{token}",
        f"chat_stream:{token}",
        f"chat_history:{token}",
        f"maibot.chat_history:{token}",
    }


def _safe_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in {float("inf"), float("-inf")}:
        return None
    return parsed


def _first_float(*values: Any) -> Optional[float]:
    for value in values:
        parsed = _safe_float(value)
        if parsed is not None:
            return parsed
    return None


def _decode_metadata_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, bytes):
        try:
            decoded = json.loads(raw.decode("utf-8"))
            return dict(decoded) if isinstance(decoded, dict) else {}
        except Exception:
            return {}
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
            return dict(decoded) if isinstance(decoded, dict) else {}
        except Exception:
            return {}
    return {}


def _decode_json_payload(raw: Any, fallback: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except Exception:
            return fallback
    return fallback


def _extend_metadata_chat_tokens(tokens: set[str], value: Any) -> None:
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _extend_metadata_chat_tokens(tokens, item)
        return

    token = str(value or "").strip()
    if token:
        tokens.add(token)


def _metadata_chat_tokens(metadata: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("chat_id", "session_id", "stream_id", "chat_ids", "session_ids", "stream_ids"):
        _extend_metadata_chat_tokens(tokens, metadata.get(key))
    return tokens


def _metadata_matches_chat(metadata: dict[str, Any], chat_id: str) -> bool:
    token = str(chat_id or "").strip()
    if not token:
        return False
    if token in _metadata_chat_tokens(metadata):
        return True
    nested_candidates = [
        metadata.get("chat"),
        metadata.get("chat_target"),
        metadata.get("source_context"),
        metadata.get("import_context"),
    ]
    for candidate in nested_candidates:
        if isinstance(candidate, dict) and token in _metadata_chat_tokens(candidate):
            return True
    return False


def _source_matches_chat(source: Any, chat_id: str) -> bool:
    token = str(source or "").strip()
    return bool(token and token in _timeline_sources_for_chat(chat_id))


# 记忆来源的已知前缀 → 来源类型；顺序即匹配优先级
_SOURCE_KIND_PREFIXES: tuple[tuple[str, str], ...] = (
    ("chat_summary:", "chat_summary"),
    ("chat_stream:", "chat_stream"),
    ("maibot.chat_history:", "chat_history"),
    ("chat_history:", "chat_history"),
    ("person_fact:", "person_fact"),
)


# 事实摄入未指定键时自动生成的前缀，展示时不作为事实键
_INTERNAL_FACT_KEY_PREFIXES: tuple[str, ...] = ("statement:",)


def _parse_memory_source(source: Any) -> tuple[str, str]:
    """把「前缀:聊天流ID」形式的记忆来源拆成 (来源类型, 聊天流 ID)。

    识别不出前缀的来源返回 ("", "")，调用方应按原始 source 展示。
    """
    token = str(source or "").strip()
    if not token:
        return "", ""
    for prefix, source_kind in _SOURCE_KIND_PREFIXES:
        if token.startswith(prefix):
            return source_kind, token[len(prefix) :].strip()
    return "", ""


def _resolve_source_chat_names(chat_ids: list[str]) -> dict[str, str]:
    """按 session_id 批量解析聊天流展示名，供删除页把来源显示成真实聊天流名称。"""
    tokens = sorted({str(item or "").strip() for item in chat_ids if str(item or "").strip()})
    if not tokens:
        return {}
    names: dict[str, str] = {}
    with get_db_session() as session:
        rows = session.exec(select(ChatSession).where(col(ChatSession.session_id).in_(tokens))).all()
        for chat_session in rows:
            session_id = str(chat_session.session_id or "").strip()
            if session_id:
                names[session_id] = _get_chat_name(chat_session, {})
    return names


def _resolve_source_person_names(person_ids: list[str]) -> dict[str, str]:
    """按 person_id 批量解析人物姓名，供删除页把 person_fact 来源显示成可读名字。"""
    tokens = sorted({str(item or "").strip() for item in person_ids if str(item or "").strip()})
    if not tokens:
        return {}
    try:
        with get_db_session(auto_commit=False) as session:
            statement = select(PersonInfo.person_id, PersonInfo.person_name).where(col(PersonInfo.person_id).in_(tokens))
            return {pid.strip(): name.strip() for pid, name in session.exec(statement) if name and name.strip()}
    except Exception as exc:
        logger.exception("查询记忆来源人物姓名失败")
        raise HTTPException(status_code=500, detail="查询记忆来源人物姓名失败") from exc


def _decorate_memory_sources(payload: dict[str, Any]) -> dict[str, Any]:
    """给来源列表补上段落数、聊天流展示名与人物姓名。

    来源列表原始行只有 source/count/last_updated，前端删除页需要段落数与可读名称才能判断影响面。
    """
    items = payload.get("items")
    if not isinstance(items, list):
        return payload

    parsed: dict[int, tuple[str, str]] = {}
    for index, item in enumerate(items):
        if isinstance(item, dict):
            parsed[index] = _parse_memory_source(item.get("source"))
    # person_fact 前缀后是 person_id，其余前缀后是聊天流 session_id，两类分别解析展示名
    chat_names = _resolve_source_chat_names(
        [token for source_kind, token in parsed.values() if source_kind != "person_fact" and token]
    )
    person_names = _resolve_source_person_names(
        [token for source_kind, token in parsed.values() if source_kind == "person_fact"]
    )

    for index, (source_kind, token) in parsed.items():
        item = items[index]
        # 来源列表的 count 就是该来源下的段落数，统一成前端已有的 paragraph_count 字段
        item["paragraph_count"] = int(item.get("count") or 0)
        item["source_kind"] = source_kind
        is_person_source = source_kind == "person_fact"
        item["chat_id"] = "" if is_person_source else token
        item["chat_name"] = "" if is_person_source else chat_names.get(token, "")
        item["person_id"] = token if is_person_source else ""
        item["person_name"] = person_names.get(token, "") if is_person_source else ""
    return payload


def _record_origin_token(row: dict[str, Any]) -> str:
    """记录用于解析来源展示名的标记。

    关系记录的 source 是证据段落哈希，改取其证据段落的来源（origin_source）才有可读性。
    """
    return str(row.get("origin_source") or row.get("source") or "").strip()


def _decorate_record_origins(rows: list[dict[str, Any]]) -> None:
    """给记录行补上来源展示信息（source_kind / chat_name / person_name / scope_label）。

    搜索结果与详情直接展示这些行，需要先把 chat_summary:<session_id>、person_fact:<person_id>
    这类内部标记解析成真实聊天流名称或人物姓名；事实还要额外解析其归属对象。
    """
    if not rows:
        return

    parsed = {index: _parse_memory_source(_record_origin_token(row)) for index, row in enumerate(rows)}
    chat_names = _resolve_source_chat_names(
        [token for source_kind, token in parsed.values() if source_kind != "person_fact" and token]
    )
    person_names = _resolve_source_person_names(
        [token for source_kind, token in parsed.values() if source_kind == "person_fact"]
    )

    # 事实的归属是 scope_id（person_id / 聊天流 session_id），单独解析成可读名称
    scope_tokens: dict[str, list[str]] = {"person": [], "chat": []}
    for row in rows:
        scope_type = str(row.get("scope_type") or "").strip()
        scope_token = str(row.get("scope_id") or "").strip()
        if scope_type in scope_tokens and scope_token:
            scope_tokens[scope_type].append(scope_token)
    person_scope_names = _resolve_source_person_names(scope_tokens["person"])
    chat_scope_names = _resolve_source_chat_names(scope_tokens["chat"])

    for index, (source_kind, token) in enumerate(parsed.values()):
        row = rows[index]
        row["source_kind"] = source_kind
        is_person_source = source_kind == "person_fact"
        row["chat_name"] = "" if is_person_source else chat_names.get(token, "")
        row["person_name"] = person_names.get(token, "") if is_person_source else ""

        scope_type = str(row.get("scope_type") or "").strip()
        scope_token = str(row.get("scope_id") or "").strip()
        if scope_type == "person":
            row["scope_label"] = person_scope_names.get(scope_token, "")
        elif scope_type == "chat":
            row["scope_label"] = chat_scope_names.get(scope_token, "")
        else:
            row["scope_label"] = ""


def _record_origin_label(row: dict[str, Any], *, allow_raw_source: bool = False) -> str:
    """记录的来源可读标签。

    聊天流与人物来源只在解析出展示名时返回；解析不出时不回退原始内部标记，避免把 id 当来源展示。
    allow_raw_source 用于段落这类来源本身可读（如导入批次）的记录。
    """
    chat_name = str(row.get("chat_name") or "").strip()
    if chat_name:
        return chat_name
    person_name = str(row.get("person_name") or "").strip()
    if person_name:
        return person_name
    if not allow_raw_source or str(row.get("source_kind") or "").strip():
        return ""
    return str(row.get("source") or "").strip()


def _readable_fact_key(fact_key: str) -> str:
    """事实键是否可读。

    摄入未指定键时会自动生成 statement:<paragraph_hash>，这类内部键对用户没有意义。
    """
    token = str(fact_key or "").strip()
    if not token or token.startswith(_INTERNAL_FACT_KEY_PREFIXES):
        return ""
    return token


def _split_record_title_origin(raw_title: str, source: Any, chat_name: str) -> tuple[str, bool]:
    """把标题前缀里的内部来源标记换成聊天流名称，返回 (标题, 标题是否已带上来源)。

    Episode 的回退标题形如「chat_summary:<session_id> 2026-04-24 情景片段」，前缀对用户没有意义。
    """
    title = str(raw_title or "").strip()
    raw_source = str(source or "").strip()
    clean_name = str(chat_name or "").strip()
    if not title or not raw_source or not clean_name or not title.startswith(raw_source):
        return title, False
    return f"{clean_name}{title[len(raw_source):]}", True


def _record_payloads(record_type: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量组装记录：先按来源解析展示名，再生成记录载荷。"""
    _decorate_record_origins(rows)
    return [_memory_record_payload(record_type, row) for row in rows]


def _paragraph_matches_chat(row: dict[str, Any], chat_id: str) -> tuple[bool, str]:
    metadata = _decode_metadata_payload(row.get("metadata"))
    if _metadata_matches_chat(metadata, chat_id):
        return True, "metadata.chat_id"
    if _source_matches_chat(row.get("source"), chat_id):
        return True, "source"
    return False, ""


def _event_in_range(occurred_at: float, time_start: Optional[float], time_end: Optional[float]) -> bool:
    if time_start is not None and occurred_at < time_start:
        return False
    if time_end is not None and occurred_at > time_end:
        return False
    return True


def _types_match(event: MemoryTimelineEvent, accepted_types: set[str]) -> bool:
    if not accepted_types:
        return True
    return event.event_type in accepted_types or event.category in accepted_types


def _timeline_event(
    *,
    event_type: str,
    category: str,
    occurred_at: float,
    chat: MemoryTimelineChat,
    title: str,
    summary: str,
    jump_target: dict[str, Any],
    object_count: int = 1,
    key_id: str = "",
    source: str = "",
    attribution: str = "",
    metadata: Optional[dict[str, Any]] = None,
) -> MemoryTimelineEvent:
    safe_key = key_id or source or title
    event_id = f"{event_type}:{safe_key}:{occurred_at:.3f}"
    return MemoryTimelineEvent(
        event_id=event_id,
        event_type=event_type,
        category=category,
        occurred_at=occurred_at,
        chat_id=chat.chat_id,
        chat_name=chat.chat_name,
        title=title,
        summary=summary,
        object_count=max(1, int(object_count or 1)),
        key_id=str(key_id or ""),
        source=str(source or ""),
        attribution=str(attribution or ""),
        metadata=metadata or {},
        jump_target=MemoryTimelineJumpTarget(
            tab=str(jump_target.get("tab") or "timeline"),
            params=dict(jump_target.get("params") or {}),
        ),
    )


def _paragraph_jump_target(paragraph_hash: str) -> dict[str, Any]:
    token = str(paragraph_hash or "").strip()
    return {"tab": "graph", "params": {"paragraph_hash": token}}


def _delete_jump_targets_for_paragraphs(paragraph_hashes: set[str]) -> dict[str, dict[str, Any]]:
    """批量解析段落哈希对应的删除跳转目标，替代逐哈希查询的 N+1。

    item_hash 有索引，先批量精确命中；item_key 无索引、payload_json 模糊匹配代价高，
    只对仍未命中的哈希兜底。同一段落命中多条明细时取最新一条（created_at/id 最大）。
    """

    tokens = sorted(
        token for token in (str(item or "").strip().lower() for item in paragraph_hashes) if token
    )
    resolved: dict[str, tuple[tuple[float, int], dict[str, Any]]] = {}
    unresolved = set(tokens)

    def _record_match(token: str, operation_id: str, created_at: Any, row_id: Any) -> None:
        if not operation_id:
            return
        rank = (float(created_at or 0), int(row_id or 0))
        current = resolved.get(token)
        if current is None or rank > current[0]:
            resolved[token] = (rank, {"tab": "delete", "params": {"operation_id": operation_id}})

    # 第一轮：item_hash 批量精确命中（走 idx_delete_operation_items_hash）
    for chunk in _iter_token_chunks(tokens):
        placeholders = ",".join("?" for _ in chunk)
        rows = _query_memory_records(
            f"""
            SELECT item_hash, item_key, operation_id, created_at, id
            FROM delete_operation_items
            WHERE item_hash IN ({placeholders})
            """,
            tuple(chunk),
        )
        for row in rows:
            token = str(row.get("item_hash") or "").strip().lower()
            if token in chunk:
                unresolved.discard(token)
                _record_match(
                    token,
                    str(row.get("operation_id") or "").strip(),
                    row.get("created_at"),
                    row.get("id"),
                )

    # 第二轮：未命中的哈希用 item_key 反查（无索引，按块全扫描，块数通常为 1）
    if unresolved:
        for chunk in _iter_token_chunks(sorted(unresolved)):
            placeholders = ",".join("?" for _ in chunk)
            rows = _query_memory_records(
                f"""
                SELECT item_key, operation_id, created_at, id
                FROM delete_operation_items
                WHERE item_key IN ({placeholders})
                """,
                tuple(chunk),
            )
            for row in rows:
                token = str(row.get("item_key") or "").strip().lower()
                if token in chunk:
                    unresolved.discard(token)
                    _record_match(
                        token,
                        str(row.get("operation_id") or "").strip(),
                        row.get("created_at"),
                        row.get("id"),
                    )

    # 第三轮：仍未命中的哈希按 payload_json 包含关系兜底；OR-LIKE 一条语句扫完整块
    if unresolved:
        for chunk in _iter_token_chunks(sorted(unresolved)):
            like_clauses = " OR ".join("payload_json LIKE ? ESCAPE '\\'" for _ in chunk)
            rows = _query_memory_records(
                f"""
                SELECT payload_json, operation_id, created_at, id
                FROM delete_operation_items
                WHERE {like_clauses}
                """,
                tuple(_memory_like_pattern(token) for token in chunk),
            )
            for row in rows:
                payload = row.get("payload_json")
                payload_text = payload if isinstance(payload, str) else str(payload or "")
                for token in chunk:
                    if token in payload_text:
                        unresolved.discard(token)
                        _record_match(
                            token,
                            str(row.get("operation_id") or "").strip(),
                            row.get("created_at"),
                            row.get("id"),
                        )

    return {token: target for token, (_, target) in resolved.items()}


class _MetadataStoreReadLease:
    """协调 WebUI 只读线程对同一 MetadataStore 连接池的租借与关库检查。"""

    def __init__(self, connection_manager: Any = None) -> None:
        self.connection_manager = connection_manager
        self.condition = threading.Condition()
        self.active_readers = 0
        self.closed = False
        self._thread_depths: dict[int, int] = {}


_METADATA_READ_LEASES_LOCK = threading.Lock()
_METADATA_READ_LEASES: WeakKeyDictionary[Any, _MetadataStoreReadLease] = WeakKeyDictionary()


def _is_metadata_store_closed(metadata_store: Any) -> bool:
    if isinstance(metadata_store, MetadataStore):
        if metadata_store._connection_override is not None:
            return False
        manager = metadata_store._connection_manager
        return manager is None or manager.closed
    return False


def _is_store_closed_error(exc: Exception) -> bool:
    if isinstance(exc, sqlite3.ProgrammingError):
        return "closed database" in str(exc).lower()
    if isinstance(exc, RuntimeError):
        message = str(exc)
        return "SQLite 连接管理器已关闭" in message or "MetadataStore 未连接数据库" in message
    return False


def _get_metadata_store_lease(metadata_store: Any) -> Optional[_MetadataStoreReadLease]:
    connection_manager = (
        metadata_store._connection_manager if isinstance(metadata_store, MetadataStore) else None
    )
    with _METADATA_READ_LEASES_LOCK:
        try:
            lease = _METADATA_READ_LEASES.get(metadata_store)
        except TypeError:
            return None
        if lease is None or lease.connection_manager is not connection_manager:
            lease = _MetadataStoreReadLease(connection_manager)
            _METADATA_READ_LEASES[metadata_store] = lease
        return lease


def _mark_metadata_store_lease_closed(metadata_store: Any) -> None:
    lease = _get_metadata_store_lease(metadata_store)
    if lease is None:
        return
    with lease.condition:
        lease.closed = True
        lease.condition.notify_all()


@contextmanager
def _metadata_read_lease(metadata_store: Any) -> Iterator[None]:
    if _is_metadata_store_closed(metadata_store):
        raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库尚未就绪")
    lease = _get_metadata_store_lease(metadata_store)
    if lease is None:
        yield
        return
    tid = threading.get_ident()
    with lease.condition:
        depth = lease._thread_depths.get(tid, 0)
        if depth == 0 and (lease.closed or _is_metadata_store_closed(metadata_store)):
            raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库正在关闭或尚未就绪")
        if depth == 0:
            lease.active_readers += 1
        lease._thread_depths[tid] = depth + 1
    try:
        yield
    finally:
        with lease.condition:
            remaining = lease._thread_depths.get(tid, 1) - 1
            if remaining <= 0:
                lease._thread_depths.pop(tid, None)
                lease.active_readers = max(0, lease.active_readers - 1)
                if lease.active_readers == 0:
                    lease.condition.notify_all()
            else:
                lease._thread_depths[tid] = remaining


def _get_memory_metadata_store() -> Any:
    if a_memorix_host_service._shutting_down:
        return None
    kernel = get_runtime_kernel()
    if kernel is None:
        return None
    metadata_store = kernel.metadata_store
    if metadata_store is None or _is_metadata_store_closed(metadata_store):
        return None
    return metadata_store


_MEMORY_RECORD_TYPES = {"paragraph", "entity", "relation", "fact", "episode"}


def _require_memory_metadata_store() -> Any:
    metadata_store = _get_memory_metadata_store()
    if metadata_store is None or _is_metadata_store_closed(metadata_store):
        raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库尚未就绪")
    lease = _get_metadata_store_lease(metadata_store)
    if lease is not None:
        with lease.condition:
            if lease.closed:
                raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库正在关闭或尚未就绪")
    return metadata_store


def _query_memory_records(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """执行 WebUI 权威记忆查询；查询错误需要完整暴露，不能伪装成空结果。"""

    metadata_store = _require_memory_metadata_store()
    with _metadata_read_lease(metadata_store):
        try:
            return [dict(row) for row in metadata_store.query(sql, params)]
        except HTTPException:
            raise
        except Exception as exc:
            if _is_store_closed_error(exc):
                _mark_metadata_store_lease_closed(metadata_store)
                raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库正在关闭或尚未就绪") from exc
            logger.exception("查询长期记忆 metadata 失败")
            raise HTTPException(status_code=500, detail=f"查询长期记忆 metadata 失败: {exc}") from exc


def _memory_record_types(raw_types: str) -> list[str]:
    requested = [item.strip().lower() for item in str(raw_types or "").split(",") if item.strip()]
    if not requested:
        return ["paragraph", "entity", "relation", "fact", "episode"]
    unknown = sorted(set(requested) - _MEMORY_RECORD_TYPES)
    if unknown:
        raise HTTPException(status_code=400, detail=f"不支持的记忆类型: {', '.join(unknown)}")
    return list(dict.fromkeys(requested))


def _memory_like_pattern(query: str) -> str:
    escaped = str(query or "").strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _raw_record_sort_timestamp(record_type: str, row: dict[str, Any]) -> float:
    if record_type == "relation":
        keys: tuple[str, ...] = ("last_reinforced", "created_at")
    elif record_type == "entity":
        keys = ("created_at",)
    else:
        keys = ("updated_at", "created_at")
    for key in keys:
        value = _safe_float(row.get(key))
        if value is not None:
            return value
    return 0.0


def _memory_record_payload(record_type: str, row: dict[str, Any]) -> dict[str, Any]:
    if record_type == "paragraph":
        content = str(row.get("content") or "").strip()
        source = str(row.get("source") or "").strip()
        is_deleted = bool(int(row.get("is_deleted") or 0))
        return {
            "type": record_type,
            "id": str(row.get("hash") or "").strip(),
            "title": _trim_memory_text(content, 88) or source or "未命名段落",
            "summary": _trim_memory_text(content, 240),
            "source": source,
            # 段落来源可能是导入批次等本身可读的标记，允许直接展示
            "source_label": _record_origin_label(row, allow_raw_source=True),
            "status": "deleted" if is_deleted else "active",
            "created_at": _safe_float(row.get("created_at")),
            "updated_at": _safe_float(row.get("updated_at")),
            "metadata": {
                "knowledge_type": str(row.get("knowledge_type") or "mixed"),
                "word_count": int(row.get("word_count") or 0),
                "vector_indexed": row.get("vector_index") is not None,
                "raw": _decode_metadata_payload(row.get("metadata")),
            },
        }
    if record_type == "entity":
        name = str(row.get("name") or row.get("hash") or "").strip()
        is_deleted = bool(int(row.get("is_deleted") or 0))
        appearance_count = int(row.get("appearance_count") or 0)
        active_evidence_count = int(row.get("active_evidence_count") or 0)
        return {
            "type": record_type,
            "id": str(row.get("hash") or "").strip(),
            "title": name,
            "summary": f"由 {active_evidence_count} 条有效段落支撑",
            "source": "",
            "source_label": "",
            "status": "deleted" if is_deleted else "active",
            "created_at": _safe_float(row.get("created_at")),
            "updated_at": None,
            "metadata": {
                "name": name,
                "appearance_count": appearance_count,
                "active_evidence_count": active_evidence_count,
                "vector_indexed": row.get("vector_index") is not None,
                "raw": _decode_metadata_payload(row.get("metadata")),
            },
        }
    if record_type == "relation":
        subject = str(row.get("subject") or "").strip()
        predicate = str(row.get("predicate") or "").strip()
        obj = str(row.get("object") or "").strip()
        is_inactive = bool(int(row.get("is_inactive") or 0))
        return {
            "type": record_type,
            "id": str(row.get("hash") or "").strip(),
            "title": _format_memory_relation(subject, predicate, obj),
            "summary": f"置信度 {float(row.get('confidence') or 0.0):.2f}",
            "source": str(row.get("source_paragraph") or "").strip(),
            # 关系来源是证据段落哈希，只在解析出聊天流/人物名称时展示
            "source_label": _record_origin_label(row),
            "status": "inactive" if is_inactive else "active",
            "created_at": _safe_float(row.get("created_at")),
            "updated_at": _safe_float(row.get("last_reinforced")),
            "metadata": {
                "subject": subject,
                "predicate": predicate,
                "object": obj,
                "confidence": float(row.get("confidence") or 0.0),
                "vector_state": str(row.get("vector_state") or "none"),
                "is_pinned": bool(int(row.get("is_pinned") or 0)),
                "protected_until": _safe_float(row.get("protected_until")),
                "raw": _decode_metadata_payload(row.get("metadata")),
            },
        }

    if record_type == "episode":
        event_time_start = _safe_float(row.get("event_time_start"))
        event_time_end = _safe_float(row.get("event_time_end"))
        summary = str(row.get("summary") or "").strip()
        # 回退标题把内部来源标记写进了标题前缀，换成聊天流名称；已换过就不在副信息里重复
        title, origin_in_title = _split_record_title_origin(
            str(row.get("title") or "").strip() or "未命名 Episode",
            row.get("source"),
            str(row.get("chat_name") or ""),
        )
        return {
            "type": record_type,
            "id": str(row.get("episode_id") or "").strip(),
            "title": title,
            "summary": _trim_memory_text(summary, 240),
            "source": str(row.get("source") or "").strip(),
            "source_label": "" if origin_in_title else _record_origin_label(row),
            "status": "active",
            "created_at": _safe_float(row.get("created_at")),
            "updated_at": _safe_float(row.get("updated_at")),
            "metadata": {
                "event_time_start": event_time_start,
                "event_time_end": event_time_end,
                "paragraph_count": int(row.get("paragraph_count") or 0),
                "keywords": _decode_json_payload(row.get("keywords_json"), []),
                "participants": _decode_json_payload(row.get("participants_json"), []),
                "raw": {},
            },
        }

    fact_key = str(row.get("fact_key") or "").strip()
    value_text = str(row.get("value_text") or "").strip()
    scope_type = str(row.get("scope_type") or "").strip()
    scope_id = str(row.get("scope_id") or "").strip()
    # 事实的核心信息是内容与归属：自动生成键（statement:<paragraph_hash>）不参与展示
    readable_key = _readable_fact_key(fact_key)
    if readable_key and value_text:
        title = f"{readable_key}: {value_text}"
    else:
        title = value_text or readable_key or "未命名事实"
    scope_label = str(row.get("scope_label") or "").strip()
    scope_type_label = {"person": "人物", "chat": "聊天流"}.get(scope_type, scope_type)
    return {
        "type": "fact",
        "id": str(row.get("claim_id") or "").strip(),
        "title": title,
        # 归属对象解析成姓名；解析不出时只留类型，不裸露 scope_id
        "summary": f"{scope_type_label} · {scope_label}" if scope_label else scope_type_label,
        # scope_id 仍保留在 metadata 里供事实编辑器使用，不再作为来源展示
        "source": "",
        "source_label": "",
        "status": str(row.get("status") or "active"),
        "created_at": _safe_float(row.get("created_at")),
        "updated_at": _safe_float(row.get("updated_at")),
        "metadata": {
            "scope_type": scope_type,
            "scope_id": scope_id,
            "fact_key": fact_key,
            "value_text": value_text,
            "polarity": str(row.get("polarity") or ""),
            "cardinality": str(row.get("cardinality") or ""),
            "stability": str(row.get("stability") or ""),
            "profile_section": str(row.get("profile_section") or ""),
            "authority": str(row.get("authority") or ""),
            "confidence": float(row.get("confidence") or 0.0),
            "conflict_group": str(row.get("conflict_group") or ""),
            "valid_from": _safe_float(row.get("valid_from")),
            "valid_to": _safe_float(row.get("valid_to")),
        },
    }


def _memory_records_search(
    query: str,
    *,
    record_types: str,
    limit: int,
    include_inactive: bool,
) -> dict[str, Any]:
    selected_types = _memory_record_types(record_types)
    keyword = str(query or "").strip()
    pattern = _memory_like_pattern(keyword)
    rows_by_type: dict[str, list[dict[str, Any]]] = {}

    if "paragraph" in selected_types:
        rows_by_type["paragraph"] = _query_memory_records(
            """
            SELECT hash, content, source, knowledge_type, word_count, vector_index,
                   created_at, updated_at, metadata, is_deleted
            FROM paragraphs
            WHERE (? = 1 OR COALESCE(is_deleted, 0) = 0)
              AND (? = '' OR LOWER(COALESCE(content, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(hash, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(source, '')) LIKE ? ESCAPE '\\')
            ORDER BY COALESCE(updated_at, created_at, 0) DESC
            LIMIT ?
            """,
            (int(include_inactive), keyword, pattern, pattern, pattern, limit),
        )
    if "entity" in selected_types:
        rows_by_type["entity"] = _query_memory_records(
            """
            WITH top_entities AS (
                SELECT e.hash, e.name, e.appearance_count, e.vector_index, e.created_at, e.metadata, e.is_deleted
                FROM entities e
                WHERE (? = 1 OR COALESCE(e.is_deleted, 0) = 0)
                  AND (? = '' OR LOWER(COALESCE(e.name, '')) LIKE ? ESCAPE '\\'
                       OR LOWER(COALESCE(e.hash, '')) LIKE ? ESCAPE '\\')
                ORDER BY e.appearance_count DESC, e.created_at DESC
                LIMIT ?
            )
            SELECT e.hash, e.name, e.appearance_count, e.vector_index, e.created_at, e.metadata, e.is_deleted,
                   COALESCE(agg.active_evidence_count, 0) AS active_evidence_count
            FROM top_entities e
            LEFT JOIN (
                SELECT pe.entity_hash, COUNT(DISTINCT pe.paragraph_hash) AS active_evidence_count
                FROM paragraph_entities pe
                JOIN paragraphs p ON p.hash = pe.paragraph_hash
                WHERE COALESCE(p.is_deleted, 0) = 0
                  AND pe.entity_hash IN (SELECT hash FROM top_entities)
                GROUP BY pe.entity_hash
            ) agg ON agg.entity_hash = e.hash
            ORDER BY e.appearance_count DESC, e.created_at DESC
            """,
            (int(include_inactive), keyword, pattern, pattern, limit),
        )
    if "relation" in selected_types:
        rows_by_type["relation"] = _query_memory_records(
            """
            SELECT r.hash, r.subject, r.predicate, r.object, r.confidence, r.source_paragraph,
                   r.vector_state, r.created_at, r.last_reinforced, r.is_inactive,
                   r.is_pinned, r.protected_until, r.metadata,
                   p.source AS origin_source
            FROM relations r
            LEFT JOIN paragraphs p ON p.hash = r.source_paragraph
            WHERE (? = 1 OR COALESCE(r.is_inactive, 0) = 0)
              AND (? = '' OR LOWER(COALESCE(r.subject, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(r.predicate, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(r.object, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(r.hash, '')) LIKE ? ESCAPE '\\')
            ORDER BY COALESCE(r.last_reinforced, r.created_at, 0) DESC
            LIMIT ?
            """,
            (int(include_inactive), keyword, pattern, pattern, pattern, pattern, limit),
        )
    if "fact" in selected_types:
        rows_by_type["fact"] = _query_memory_records(
            """
            SELECT *
            FROM fact_claims
            WHERE (? = 1 OR LOWER(COALESCE(status, 'active')) = 'active')
              AND (? = '' OR LOWER(COALESCE(fact_key, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(value_text, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(scope_id, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(claim_id, '')) LIKE ? ESCAPE '\\')
            ORDER BY COALESCE(updated_at, last_confirmed_at, created_at, 0) DESC
            LIMIT ?
            """,
            (int(include_inactive), keyword, pattern, pattern, pattern, pattern, limit),
        )
    if "episode" in selected_types:
        rows_by_type["episode"] = _query_memory_records(
            """
            SELECT episode_id, source, title, summary, paragraph_count,
                   event_time_start, event_time_end, participants_json, keywords_json,
                   created_at, updated_at
            FROM episodes
            WHERE (? = '' OR LOWER(COALESCE(title, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(summary, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(keywords_json, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(participants_json, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(episode_id, '')) LIKE ? ESCAPE '\\'
                   OR LOWER(COALESCE(source, '')) LIKE ? ESCAPE '\\')
            ORDER BY COALESCE(updated_at, event_time_end, created_at, 0) DESC
            LIMIT ?
            """,
            (keyword, pattern, pattern, pattern, pattern, pattern, pattern, limit),
        )

    # 先跨类型排序并截取前 limit 条，再一次性批量解析来源并组装载荷
    raw_items = [
        (record_type, row)
        for record_type, rows in rows_by_type.items()
        for row in rows
    ]
    raw_items.sort(key=lambda item: _raw_record_sort_timestamp(item[0], item[1]), reverse=True)
    raw_items = raw_items[:limit]
    _decorate_record_origins([row for _, row in raw_items])
    items = [_memory_record_payload(record_type, row) for record_type, row in raw_items]
    result_counts = {
        record_type: sum(1 for item in items if item["type"] == record_type)
        for record_type in selected_types
    }
    return {
        "success": True,
        "query": keyword,
        "types": selected_types,
        "include_inactive": include_inactive,
        "limit": limit,
        "count": len(items),
        "counts": result_counts,
        "items": items,
    }


def _memory_record_detail_row(record_type: str, record_id: str) -> dict[str, Any]:
    token = str(record_id or "").strip()
    if record_type == "paragraph":
        rows = _query_memory_records("SELECT * FROM paragraphs WHERE hash = ? LIMIT 1", (token,))
    elif record_type == "entity":
        rows = _query_memory_records(
            """
            WITH target_entity AS (
                SELECT *
                FROM entities e
                WHERE e.hash = ? OR LOWER(TRIM(e.name)) = LOWER(TRIM(?))
                LIMIT 1
            )
            SELECT e.*,
                   COALESCE(agg.active_evidence_count, 0) AS active_evidence_count
            FROM target_entity e
            LEFT JOIN (
                SELECT pe.entity_hash, COUNT(DISTINCT pe.paragraph_hash) AS active_evidence_count
                FROM paragraph_entities pe
                JOIN paragraphs p ON p.hash = pe.paragraph_hash
                WHERE COALESCE(p.is_deleted, 0) = 0
                  AND pe.entity_hash IN (SELECT hash FROM target_entity)
                GROUP BY pe.entity_hash
            ) agg ON agg.entity_hash = e.hash
            """,
            (token, token),
        )
    elif record_type == "relation":
        rows = _query_memory_records("SELECT * FROM relations WHERE hash = ? LIMIT 1", (token,))
    elif record_type == "episode":
        rows = _query_memory_records("SELECT * FROM episodes WHERE episode_id = ? LIMIT 1", (token,))
    else:
        rows = _query_memory_records("SELECT * FROM fact_claims WHERE claim_id = ? LIMIT 1", (token,))
    if not rows:
        raise HTTPException(status_code=404, detail=f"未找到 {record_type} 记忆记录: {token}")
    return rows[0]


def _memory_placeholders(values: list[str]) -> str:
    return ",".join("?" for _ in values)


def _memory_related_paragraph_hashes(record_type: str, record: dict[str, Any], limit: int) -> list[str]:
    if record_type == "paragraph":
        return [str(record.get("hash") or "").strip()]
    if record_type == "entity":
        rows = _query_memory_records(
            """
            SELECT DISTINCT p.hash
            FROM paragraph_entities pe
            JOIN paragraphs p ON p.hash = pe.paragraph_hash
            WHERE pe.entity_hash = ? AND COALESCE(p.is_deleted, 0) = 0
            ORDER BY COALESCE(p.updated_at, p.created_at, 0) DESC
            LIMIT ?
            """,
            (str(record.get("hash") or ""), limit),
        )
        return [str(row.get("hash") or "") for row in rows if str(row.get("hash") or "").strip()]
    if record_type == "relation":
        rows = _query_memory_records(
            """
            SELECT DISTINCT p.hash
            FROM paragraph_relations pr
            JOIN paragraphs p ON p.hash = pr.paragraph_hash
            WHERE pr.relation_hash = ? AND COALESCE(p.is_deleted, 0) = 0
            ORDER BY COALESCE(p.updated_at, p.created_at, 0) DESC
            LIMIT ?
            """,
            (str(record.get("hash") or ""), limit),
        )
        return [str(row.get("hash") or "") for row in rows if str(row.get("hash") or "").strip()]
    if record_type == "episode":
        rows = _query_memory_records(
            """
            SELECT DISTINCT p.hash
            FROM episode_paragraphs ep
            JOIN paragraphs p ON p.hash = ep.paragraph_hash
            WHERE ep.episode_id = ? AND COALESCE(p.is_deleted, 0) = 0
            ORDER BY ep.position ASC, COALESCE(p.updated_at, p.created_at, 0) DESC
            LIMIT ?
            """,
            (str(record.get("episode_id") or ""), limit),
        )
        return [str(row.get("hash") or "") for row in rows if str(row.get("hash") or "").strip()]

    evidence_rows = _query_memory_records(
        """
        SELECT evidence_id
        FROM fact_evidence
        WHERE claim_id = ? AND evidence_type = 'paragraph'
        ORDER BY observed_at DESC
        LIMIT ?
        """,
        (str(record.get("claim_id") or ""), limit),
    )
    evidence_ids = [str(row.get("evidence_id") or "").strip() for row in evidence_rows]
    evidence_ids = [item for item in evidence_ids if item]
    if not evidence_ids:
        return []
    placeholders = _memory_placeholders(evidence_ids)
    rows = _query_memory_records(
        f"SELECT hash FROM paragraphs WHERE hash IN ({placeholders}) AND COALESCE(is_deleted, 0) = 0",
        tuple(evidence_ids),
    )
    return [str(row.get("hash") or "") for row in rows if str(row.get("hash") or "").strip()]


def _memory_record_context(record_type: str, record_id: str, limit: int) -> dict[str, Any]:
    normalized_type = str(record_type or "").strip().lower()
    if normalized_type not in _MEMORY_RECORD_TYPES:
        raise HTTPException(status_code=400, detail=f"不支持的记忆类型: {record_type}")
    row = _memory_record_detail_row(normalized_type, record_id)
    _decorate_record_origins([row])
    record = _memory_record_payload(normalized_type, row)
    paragraph_hashes = _memory_related_paragraph_hashes(normalized_type, row, limit)

    paragraphs: list[dict[str, Any]] = []
    entities: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    facts: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []
    if paragraph_hashes:
        placeholders = _memory_placeholders(paragraph_hashes)
        paragraph_rows = _query_memory_records(
            f"SELECT * FROM paragraphs WHERE hash IN ({placeholders}) ORDER BY COALESCE(updated_at, created_at, 0) DESC LIMIT ?",
            (*paragraph_hashes, limit),
        )
        entity_rows = _query_memory_records(
            f"""
            WITH context_entities AS (
                SELECT DISTINCT e.*
                FROM paragraph_entities pe
                JOIN entities e ON e.hash = pe.entity_hash
                WHERE pe.paragraph_hash IN ({placeholders})
                ORDER BY e.appearance_count DESC
                LIMIT ?
            )
            SELECT e.*,
                   COALESCE(agg.active_evidence_count, 0) AS active_evidence_count
            FROM context_entities e
            LEFT JOIN (
                SELECT pe2.entity_hash, COUNT(DISTINCT pe2.paragraph_hash) AS active_evidence_count
                FROM paragraph_entities pe2
                JOIN paragraphs p2 ON p2.hash = pe2.paragraph_hash
                WHERE COALESCE(p2.is_deleted, 0) = 0
                  AND pe2.entity_hash IN (SELECT hash FROM context_entities)
                GROUP BY pe2.entity_hash
            ) agg ON agg.entity_hash = e.hash
            ORDER BY e.appearance_count DESC
            """,
            (*paragraph_hashes, limit),
        )
        relation_rows = _query_memory_records(
            f"""
            SELECT DISTINCT r.*, p.source AS origin_source
            FROM paragraph_relations pr
            JOIN relations r ON r.hash = pr.relation_hash
            LEFT JOIN paragraphs p ON p.hash = r.source_paragraph
            WHERE pr.paragraph_hash IN ({placeholders})
            ORDER BY COALESCE(r.last_reinforced, r.created_at, 0) DESC
            LIMIT ?
            """,
            (*paragraph_hashes, limit),
        )
        fact_rows = _query_memory_records(
            f"""
            SELECT DISTINCT fc.*
            FROM fact_evidence fe
            JOIN fact_claims fc ON fc.claim_id = fe.claim_id
            WHERE fe.evidence_id IN ({placeholders})
            ORDER BY COALESCE(fc.updated_at, fc.last_confirmed_at, fc.created_at, 0) DESC
            LIMIT ?
            """,
            (*paragraph_hashes, limit),
        )
        episode_rows = _query_memory_records(
            f"""
            SELECT DISTINCT e.episode_id, e.title, e.summary, e.source, e.paragraph_count,
                            e.event_time_start, e.event_time_end, e.updated_at
            FROM episode_paragraphs ep
            JOIN episodes e ON e.episode_id = ep.episode_id
            WHERE ep.paragraph_hash IN ({placeholders})
            ORDER BY e.updated_at DESC
            LIMIT ?
            """,
            (*paragraph_hashes, limit),
        )
        _decorate_record_origins([*paragraph_rows, *relation_rows, *fact_rows, *episode_rows])
        paragraphs = [_memory_record_payload("paragraph", item) for item in paragraph_rows]
        entities = [_memory_record_payload("entity", item) for item in entity_rows]
        relations = [_memory_record_payload("relation", item) for item in relation_rows]
        facts = [_memory_record_payload("fact", item) for item in fact_rows]
        episodes = [
            {
                "id": str(item.get("episode_id") or ""),
                # 与搜索结果一致：回退标题里的内部来源标记换成聊天流名称
                "title": _split_record_title_origin(
                    str(item.get("title") or ""), item.get("source"), str(item.get("chat_name") or "")
                )[0],
                "summary": _trim_memory_text(item.get("summary"), 200),
                "source": str(item.get("source") or ""),
                "paragraph_count": int(item.get("paragraph_count") or 0),
                "event_time_start": _safe_float(item.get("event_time_start")),
                "event_time_end": _safe_float(item.get("event_time_end")),
                "updated_at": _safe_float(item.get("updated_at")),
            }
            for item in episode_rows
        ]

    if normalized_type == "entity" and not any(item["id"] == record["id"] for item in entities):
        entities.insert(0, record)
    if normalized_type == "relation" and not any(item["id"] == record["id"] for item in relations):
        relations.insert(0, record)
    if normalized_type == "fact" and not any(item["id"] == record["id"] for item in facts):
        facts.insert(0, record)

    fact_ids = [item["id"] for item in facts]
    fact_evidence: list[dict[str, Any]] = []
    fact_transitions: list[dict[str, Any]] = []
    if normalized_type == "fact":
        fact_evidence = _query_memory_records(
            """
            SELECT evidence_type, evidence_id, stance, weight, observed_at, metadata_json
            FROM fact_evidence WHERE claim_id = ? ORDER BY observed_at DESC LIMIT ?
            """,
            (record["id"], limit),
        )
        for item in fact_evidence:
            item["metadata"] = _decode_json_payload(item.pop("metadata_json", ""), {})
        fact_transitions = _query_memory_records(
            """
            SELECT transition_id, old_claim_id, new_claim_id, transition_type, reason,
                   evidence_type, evidence_id, created_at
            FROM fact_transitions
            WHERE old_claim_id = ? OR new_claim_id = ?
            ORDER BY created_at DESC LIMIT ?
            """,
            (record["id"], record["id"], limit),
        )

    profiles = []
    profile_match_clauses: list[str] = []
    profile_params: list[Any] = []
    if paragraph_hashes:
        placeholders = _memory_placeholders(paragraph_hashes)
        profile_match_clauses.append(
            f"""
            EXISTS (
                SELECT 1 FROM json_each(COALESCE(s.evidence_ids_json, '[]')) evidence
                WHERE CAST(evidence.value AS TEXT) IN ({placeholders})
            )
            """
        )
        profile_params.extend(paragraph_hashes)
    if fact_ids:
        placeholders = _memory_placeholders(fact_ids)
        profile_match_clauses.append(
            f"""
            EXISTS (
                SELECT 1 FROM json_each(COALESCE(s.fact_claim_ids_json, '[]')) claim
                WHERE CAST(claim.value AS TEXT) IN ({placeholders})
            )
            """
        )
        profile_params.extend(fact_ids)
    if profile_match_clauses:
        profile_rows = _query_memory_records(
            f"""
            SELECT s.person_id, s.profile_version, s.profile_text,
                   s.updated_at, s.source_note
            FROM person_profile_snapshots s
            JOIN (
                SELECT person_id, MAX(profile_version) AS max_version
                FROM person_profile_snapshots GROUP BY person_id
            ) latest ON latest.person_id = s.person_id AND latest.max_version = s.profile_version
            WHERE {" OR ".join(profile_match_clauses)}
            ORDER BY s.updated_at DESC
            LIMIT ?
            """,
            (*profile_params, limit),
        )
    else:
        profile_rows = []
    for item in profile_rows:
        profiles.append(
            {
                "person_id": str(item.get("person_id") or ""),
                "profile_version": int(item.get("profile_version") or 0),
                "profile_text": _trim_memory_text(item.get("profile_text"), 200),
                "updated_at": _safe_float(item.get("updated_at")),
                "source_note": str(item.get("source_note") or ""),
            }
        )

    relation_ids = [item["id"] for item in relations if item["id"]]
    graph_jobs: list[dict[str, Any]] = []
    if relation_ids:
        placeholders = _memory_placeholders(relation_ids)
        graph_jobs = _query_memory_records(
            f"""
            SELECT relation_hash, desired_active, status, attempt_count, last_error, updated_at
            FROM relation_graph_projection_jobs
            WHERE relation_hash IN ({placeholders})
            ORDER BY updated_at DESC
            """,
            tuple(relation_ids),
        )

    fact_status = str(record.get("status", "") or "").strip().lower()
    fact_actions = (
        ["restore_fact", "profile"]
        if fact_status in {"retracted", "superseded"}
        else ["edit_fact", "retract_fact", "profile"]
    )
    available_actions = {
        "paragraph": ["graph", "correct", "delete"],
        "entity": ["graph", "delete"],
        "relation": ["graph", "correct", "reinforce", "freeze", "protect", "delete"],
        "fact": fact_actions,
        # episode 是聚合产物，本身不可改删；通过图谱查看其组成段落
        "episode": ["graph"],
    }[normalized_type]
    related = {
        "paragraphs": paragraphs,
        "entities": entities,
        "relations": relations,
        "facts": facts,
        "episodes": episodes,
        "profiles": profiles,
    }
    return {
        "success": True,
        "record": record,
        "related": related,
        "counts": {key: len(value) for key, value in related.items()},
        "fact_evidence": fact_evidence,
        "fact_transitions": fact_transitions,
        "projection": {
            "graph_jobs": graph_jobs,
            "graph_pending_count": len(graph_jobs),
        },
        "available_actions": available_actions,
    }


def _timeline_time_clause(
    time_start: Optional[float],
    time_end: Optional[float],
    columns: tuple[str, ...],
) -> tuple[str, list[Any]]:
    """把请求时间窗口转成 SQL 超集条件（任一列时间戳落在窗口内即保留该行）。

    各收集器在 Python 侧仍用 _event_in_range 做精确过滤，这里只负责把扫描范围收窄，
    NULL 时间戳天然不命中 BETWEEN，语义与 _event_in_range 一致。
    """

    if time_start is None and time_end is None:
        return "", []
    clauses: list[str] = []
    params: list[Any] = []
    for column in columns:
        bounds: list[str] = []
        if time_start is not None:
            bounds.append(f"{column} >= ?")
            params.append(time_start)
        if time_end is not None:
            bounds.append(f"{column} <= ?")
            params.append(time_end)
        if bounds:
            clauses.append(" AND ".join(bounds))
    if not clauses:
        return "", []
    return " AND (" + " OR ".join(clauses) + ")", params


# 审计时间线的运行期索引按 metadata_store 实例、连接管理器与数据库路径跟踪；仅测试显式置 True 时跳过。
_TIMELINE_INDEXES_READY = False
_TIMELINE_INDEXES_LOCK = threading.Lock()
_TIMELINE_INDEXES_READY_STORES: WeakKeyDictionary[Any, tuple[Optional[Path], int]] = WeakKeyDictionary()

# 画像快照覆盖索引：把查询所需列全部纳入索引，避免按行读出 72MB 的 vector_evidence_json
_PERSON_PROFILE_SNAPSHOT_COVERING_INDEX = """
CREATE INDEX IF NOT EXISTS idx_person_profile_snapshots_evidence_covering
ON person_profile_snapshots(updated_at, person_id, profile_version, source_note, evidence_ids_json)
"""


def _metadata_store_index_key(metadata_store: Any) -> tuple[Optional[Path], int]:
    db_path: Optional[Path] = None
    manager_id = 0
    if isinstance(metadata_store, MetadataStore):
        try:
            db_path = metadata_store.get_db_path().resolve()
        except RuntimeError:
            db_path = None
        manager_id = id(metadata_store._connection_manager) if metadata_store._connection_manager is not None else 0
    return db_path, manager_id


def _ensure_timeline_indexes() -> None:
    """按更新时间扫描快照时只读覆盖索引，避免读取大体积的 vector_evidence_json。"""
    if _TIMELINE_INDEXES_READY:
        return
    metadata_store = _require_memory_metadata_store()
    index_key = _metadata_store_index_key(metadata_store)
    with _TIMELINE_INDEXES_LOCK:
        try:
            if _TIMELINE_INDEXES_READY_STORES.get(metadata_store) == index_key:
                return
        except TypeError:
            pass
        with _metadata_read_lease(metadata_store):
            try:
                # query 不负责提交，DDL 必须走显式事务边界。
                with metadata_store.transaction() as connection:
                    connection.execute(_PERSON_PROFILE_SNAPSHOT_COVERING_INDEX)
            except HTTPException:
                raise
            except Exception as exc:
                if _is_store_closed_error(exc):
                    _mark_metadata_store_lease_closed(metadata_store)
                    raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库正在关闭或尚未就绪") from exc
                logger.exception("创建长期记忆时间线索引失败")
                raise HTTPException(status_code=500, detail=f"创建长期记忆时间线索引失败: {exc}") from exc
        try:
            _TIMELINE_INDEXES_READY_STORES[metadata_store] = index_key
        except TypeError:
            pass


def _timeline_paragraph_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
) -> list[MemoryTimelineEvent]:
    # metadata 子串只用于预筛，精确核对聊天归属后再查询跳转目标。
    matched_rows: List[Tuple[Dict[str, Any], str]] = []
    for row in rows:
        matched, attribution = _paragraph_matches_chat(row, chat.chat_id)
        if matched:
            matched_rows.append((row, attribution))
    # 删除段落的跳转目标按批解析，避免逐哈希查询 delete_operation_items 的 N+1
    deleted_jump_targets = _delete_jump_targets_for_paragraphs(
        {
            str(row.get("hash") or "").strip()
            for row, _ in matched_rows
            if bool(int(row.get("is_deleted") or 0))
        }
    )
    events: list[MemoryTimelineEvent] = []
    for row, attribution in matched_rows:
        paragraph_hash = str(row.get("hash") or "").strip()
        source = str(row.get("source") or "").strip()
        content = str(row.get("content") or "").strip()
        preview = content[:80] + ("..." if len(content) > 80 else "")
        created_at = _safe_float(row.get("created_at"))
        updated_at = _safe_float(row.get("updated_at"))
        deleted_at = _safe_float(row.get("deleted_at"))
        is_deleted = bool(int(row.get("is_deleted") or 0))
        if is_deleted:
            paragraph_jump_target = deleted_jump_targets.get(paragraph_hash) or {
                "tab": "delete",
                "params": {
                    "paragraph_hash": paragraph_hash,
                    **({"source": source} if source else {}),
                },
            }
        else:
            paragraph_jump_target = _paragraph_jump_target(paragraph_hash)
        if created_at is not None and _event_in_range(created_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="paragraph_created",
                    category="paragraph",
                    occurred_at=created_at,
                    chat=chat,
                    title="段落新增",
                    summary=preview or "新增长期记忆段落",
                    key_id=paragraph_hash,
                    source=source,
                    attribution=attribution,
                    metadata={"paragraph_hash": paragraph_hash},
                    jump_target=paragraph_jump_target,
                )
            )
        if (
            updated_at is not None
            and created_at is not None
            and abs(updated_at - created_at) > 1.0
            and _event_in_range(updated_at, time_start, time_end)
        ):
            events.append(
                _timeline_event(
                    event_type="paragraph_updated",
                    category="paragraph",
                    occurred_at=updated_at,
                    chat=chat,
                    title="段落更新",
                    summary=preview or "长期记忆段落内容或元数据更新",
                    key_id=paragraph_hash,
                    source=source,
                    attribution=attribution,
                    metadata={"paragraph_hash": paragraph_hash},
                    jump_target=paragraph_jump_target,
                )
            )
        if is_deleted and deleted_at is not None and _event_in_range(deleted_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="paragraph_deleted",
                    category="paragraph",
                    occurred_at=deleted_at,
                    chat=chat,
                    title="段落被标记删除",
                    summary=preview or "长期记忆段落进入删除状态",
                    key_id=paragraph_hash,
                    source=source,
                    attribution=attribution,
                    metadata={"paragraph_hash": paragraph_hash},
                    jump_target=paragraph_jump_target,
                )
            )
    return [event for event in events if _types_match(event, accepted_types)]


def _timeline_episode_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
) -> list[MemoryTimelineEvent]:
    events: list[MemoryTimelineEvent] = []
    for row in rows:
        episode_id = str(row.get("episode_id") or "").strip()
        source = str(row.get("source") or "").strip()
        created_at = _safe_float(row.get("created_at"))
        updated_at = _safe_float(row.get("updated_at"))
        summary = str(row.get("summary") or row.get("title") or "Episode 已生成").strip()
        title = str(row.get("title") or "Episode").strip()
        paragraph_count = int(row.get("paragraph_count") or 1)
        if created_at is not None and _event_in_range(created_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="episode_created",
                    category="episode",
                    occurred_at=created_at,
                    chat=chat,
                    title=f"Episode 新增：{title}",
                    summary=summary,
                    object_count=paragraph_count,
                    key_id=episode_id,
                    source=source,
                    attribution="source",
                    metadata={"episode_id": episode_id},
                    jump_target={"tab": "episodes", "params": {"episode_id": episode_id, "source": source}},
                )
            )
        if (
            updated_at is not None
            and created_at is not None
            and abs(updated_at - created_at) > 1.0
            and _event_in_range(updated_at, time_start, time_end)
        ):
            events.append(
                _timeline_event(
                    event_type="episode_updated",
                    category="episode",
                    occurred_at=updated_at,
                    chat=chat,
                    title=f"Episode 更新：{title}",
                    summary=summary,
                    object_count=paragraph_count,
                    key_id=episode_id,
                    source=source,
                    attribution="source",
                    metadata={"episode_id": episode_id},
                    jump_target={"tab": "episodes", "params": {"episode_id": episode_id, "source": source}},
                )
            )
    return [event for event in events if _types_match(event, accepted_types)]


def _feedback_person_ids(task: dict[str, Any]) -> list[str]:
    candidates: list[Any] = []
    for key in ("decision_payload", "rollback_plan", "rollback_result", "query_snapshot"):
        value = task.get(key)
        if isinstance(value, dict):
            candidates.extend(value.get("person_ids") or [])
            candidates.extend(value.get("profile_person_ids") or [])
            profile_payload = value.get("profile")
            if isinstance(profile_payload, dict):
                candidates.append(profile_payload.get("person_id"))
    normalized: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        token = str(candidate or "").strip()
        if token and token not in seen:
            seen.add(token)
            normalized.append(token)
    return normalized


def _timeline_feedback_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
) -> list[MemoryTimelineEvent]:
    events: list[MemoryTimelineEvent] = []
    include_profiles = not accepted_types or bool(accepted_types.intersection({"profile", "profile_updated"}))
    for task in rows:
        task_id = str(task.get("id") or "").strip()
        query_tool_id = str(task.get("query_tool_id") or "").strip()
        status = str(task.get("status") or "").strip()
        updated_at = _first_float(task.get("updated_at"), task.get("query_timestamp"), task.get("created_at"))
        if updated_at is not None and _event_in_range(updated_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="feedback_correction_applied",
                    category="feedback",
                    occurred_at=updated_at,
                    chat=chat,
                    title="反馈纠错处理",
                    summary=f"纠错任务状态：{status or '未知'}",
                    object_count=1,
                    key_id=task_id,
                    source=query_tool_id,
                    attribution="feedback.session_id",
                    metadata={"task_id": task_id, "query_tool_id": query_tool_id, "status": status},
                    jump_target={"tab": "feedback", "params": {"task_id": task_id}},
                )
            )
        rolled_back_at = _safe_float(task.get("rolled_back_at"))
        if rolled_back_at is not None and _event_in_range(rolled_back_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="feedback_correction_rollback",
                    category="feedback",
                    occurred_at=rolled_back_at,
                    chat=chat,
                    title="反馈纠错回滚",
                    summary=str(task.get("rollback_reason") or "纠错任务已回滚"),
                    object_count=1,
                    key_id=task_id,
                    source=query_tool_id,
                    attribution="feedback.session_id",
                    metadata={"task_id": task_id, "query_tool_id": query_tool_id},
                    jump_target={"tab": "feedback", "params": {"task_id": task_id}},
                )
            )
        if include_profiles and updated_at is not None and _event_in_range(updated_at, time_start, time_end):
            task["query_snapshot"] = _decode_json_payload(task.get("query_snapshot_json"), {})
            task["decision_payload"] = _decode_json_payload(task.get("decision_json"), {})
            task["rollback_plan"] = _decode_json_payload(task.get("rollback_plan_json"), {})
            task["rollback_result"] = _decode_json_payload(task.get("rollback_result_json"), {})
            for person_id in _feedback_person_ids(task):
                events.append(
                    _timeline_event(
                        event_type="profile_updated",
                        category="profile",
                        occurred_at=updated_at,
                        chat=chat,
                        title="相关画像变更",
                        summary="画像操作由该聊天流的反馈纠错记录关联触发",
                        object_count=1,
                        key_id=person_id,
                        source=query_tool_id,
                        attribution="feedback.session_id",
                        metadata={"person_id": person_id, "task_id": task_id},
                        jump_target={"tab": "profiles", "params": {"person_id": person_id}},
                    )
                )
    return [event for event in events if _types_match(event, accepted_types)]


def _looks_like_memory_hash(token: Any) -> bool:
    """判断字符串是否形如记忆对象的哈希（32/64 位十六进制）。"""
    clean = str(token or "").strip().lower()
    # 删除载荷里绝大多数字符串不是哈希，先按长度预筛避免高频正则调用
    if len(clean) not in (32, 64):
        return False
    return bool(_MEMORY_HASH_PATTERN.fullmatch(clean))


def _collect_payload_hashes(value: Any, hashes: set[str]) -> None:
    """收集删除操作载荷里所有形如哈希的字符串（含字典键）供一次性反查归属。

    vector_ids 是向量库标识，体量大且对象哈希在 selector / 明细里已有，跳过不遍历。
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _SKIPPED_HASH_KEYS:
                continue
            if _looks_like_memory_hash(key):
                hashes.add(str(key).strip().lower())
            _collect_payload_hashes(item, hashes)
        return
    if isinstance(value, list):
        for item in value:
            _collect_payload_hashes(item, hashes)
        return
    if isinstance(value, str) and _looks_like_memory_hash(value):
        hashes.add(value.strip().lower())


def _collect_item_hashes(items: list[dict[str, Any]], hashes: set[str]) -> None:
    """删除明细只取对象哈希字段。

    payload 里含完整对象快照，逐层遍历代价很高，而对象哈希已经在 item_hash / item_key 上。
    """
    for item in items:
        for key in ("item_hash", "item_key"):
            token = item.get(key)
            if _looks_like_memory_hash(token):
                hashes.add(str(token).strip().lower())


# 单个 SQL 绑定参数上限（SQLite 默认 999），批量按哈希反查时需要分片
_QUERY_TOKEN_CHUNK_SIZE = 300
# 删除操作无时间边界时，单次时间线请求最多扫描的删除操作行数
_MAX_UNBOUNDED_DELETE_SCAN_ROWS = 3000
# 记忆对象哈希：段落/关系/实体哈希为 sha256（64 位），人物/来源哈希为 md5（32 位）
_MEMORY_HASH_PATTERN = re.compile(r"(?:[0-9a-f]{32}|[0-9a-f]{64})")
# 遍历删除载荷时跳过的键：向量库标识不是归属依据，体量大
_SKIPPED_HASH_KEYS = frozenset({"vector_ids", "deleted_relation_rows"})
_CHAT_SCOPED_SOURCE_PREFIXES: tuple[str, ...] = (
    "chat_summary:",
    "memory:",
    "chat_stream:",
    "chat_history:",
    "maibot.chat_history:",
)
_NON_PARAGRAPH_SELECTOR_KEYS = frozenset({"entity_hashes", "relation_hashes", "reason"})
_MAINTENANCE_TIMELINE_TYPES = frozenset(
    {"maintenance", "relation_reinforced", "relation_frozen", "relation_protected", "relation_accessed"}
)


def _iter_token_chunks(tokens: list[str]) -> Iterator[list[str]]:
    for start in range(0, len(tokens), _QUERY_TOKEN_CHUNK_SIZE):
        yield tokens[start : start + _QUERY_TOKEN_CHUNK_SIZE]


def _matching_paragraph_hashes(
    paragraph_hashes: set[str],
    chat_id: str,
    *,
    ownership_cache: Optional[dict[str, bool]] = None,
) -> set[str]:
    """从给定段落哈希里筛出属于该聊天流的那些。"""
    deduped_by_lower: dict[str, str] = {}
    for item in paragraph_hashes:
        raw = str(item or "").strip()
        if raw:
            deduped_by_lower.setdefault(raw.lower(), raw)
    if not deduped_by_lower:
        return set()
    if ownership_cache is None:
        matched: set[str] = set()
        tokens = [deduped_by_lower[key] for key in sorted(deduped_by_lower)]
    else:
        matched = {key for key in deduped_by_lower if ownership_cache.get(key) is True}
        tokens = [deduped_by_lower[key] for key in sorted(deduped_by_lower) if key not in ownership_cache]
    for chunk in _iter_token_chunks(tokens):
        placeholders = ",".join("?" for _ in chunk)
        rows = _query_memory_records(
            f"SELECT hash, metadata, source FROM paragraphs WHERE hash IN ({placeholders})",
            tuple(chunk),
        )
        for row in rows:
            token = str(row.get("hash") or "").strip().lower()
            if not token:
                continue
            is_match = _paragraph_matches_chat(row, chat_id)[0]
            if is_match:
                matched.add(token)
            if ownership_cache is not None:
                ownership_cache[token] = is_match
        if ownership_cache is not None:
            for raw in chunk:
                ownership_cache.setdefault(raw.lower(), False)
    return matched


def _resolve_chat_hashes(
    candidate_hashes: set[str],
    chat_id: str,
    *,
    resolved_cache: Optional[dict[str, bool]] = None,
    paragraph_cache: Optional[dict[str, bool]] = None,
) -> set[str]:
    """把候选哈希中属于该聊天流的挑出来。

    段落哈希直接校验归属；关系哈希（关系可能已归档删除，来源段落保留在 deleted_relations）
    经证据段落中转；实体哈希经其证据段落中转。整批一次查完，并复用同请求缓存避免重复查询。
    """
    deduped_by_lower: dict[str, str] = {}
    for item in candidate_hashes:
        raw = str(item or "").strip()
        if raw:
            deduped_by_lower.setdefault(raw.lower(), raw)
    if not deduped_by_lower:
        return set()
    if resolved_cache is None:
        matched: set[str] = set()
        tokens = [deduped_by_lower[key] for key in sorted(deduped_by_lower)]
    else:
        matched = {key for key in deduped_by_lower if resolved_cache.get(key) is True}
        tokens = [deduped_by_lower[key] for key in sorted(deduped_by_lower) if key not in resolved_cache]
    if not tokens:
        return matched

    newly_matched = _matching_paragraph_hashes(set(tokens), chat_id, ownership_cache=paragraph_cache)
    unresolved_tokens = [raw for raw in tokens if raw.lower() not in newly_matched]

    relation_rows: list[dict[str, Any]] = []
    entity_rows: list[dict[str, Any]] = []
    for chunk in _iter_token_chunks(unresolved_tokens):
        placeholders = ",".join("?" for _ in chunk)
        relation_rows.extend(
            _query_memory_records(
                f"""
                SELECT hash, source_paragraph FROM relations WHERE hash IN ({placeholders})
                UNION
                SELECT hash, source_paragraph FROM deleted_relations WHERE hash IN ({placeholders})
                """,
                (*chunk, *chunk),
            )
        )
        entity_rows.extend(
            _query_memory_records(
                f"""
                SELECT pe.entity_hash, p.hash, p.metadata, p.source
                FROM paragraph_entities pe
                JOIN paragraphs p ON p.hash = pe.paragraph_hash
                WHERE pe.entity_hash IN ({placeholders})
                """,
                tuple(chunk),
            )
        )

    relation_paragraph_hashes = {
        str(row.get("source_paragraph") or "").strip() for row in relation_rows if str(row.get("source_paragraph") or "").strip()
    }
    owned_paragraph_hashes = _matching_paragraph_hashes(
        relation_paragraph_hashes, chat_id, ownership_cache=paragraph_cache
    )
    for row in relation_rows:
        if str(row.get("source_paragraph") or "").strip().lower() in owned_paragraph_hashes:
            newly_matched.add(str(row.get("hash") or "").strip().lower())

    for row in entity_rows:
        if _paragraph_matches_chat(row, chat_id)[0]:
            newly_matched.add(str(row.get("entity_hash") or "").strip().lower())

    if resolved_cache is not None:
        for raw in tokens:
            resolved_cache[raw.lower()] = raw.lower() in newly_matched

    return matched | newly_matched


def _load_delete_operation_items(
    operation_ids: list[str], item_types: Optional[tuple[str, ...]] = None
) -> dict[str, list[dict[str, Any]]]:
    """按操作批量加载删除明细，附带解码后的 payload（可按 item_type 收窄，明细表体量大）。"""
    items_by_operation: dict[str, list[dict[str, Any]]] = {operation_id: [] for operation_id in operation_ids}
    type_clause = ""
    for chunk in _iter_token_chunks(sorted(operation_ids)):
        placeholders = ",".join("?" for _ in chunk)
        params: list[Any] = list(chunk)
        if item_types:
            type_placeholders = ",".join("?" for _ in item_types)
            type_clause = f" AND item_type IN ({type_placeholders})"
            params.extend(item_types)
        rows = _query_memory_records(
            f"""
            SELECT operation_id, item_type, item_hash, item_key, payload_json, created_at
            FROM delete_operation_items
            WHERE operation_id IN ({placeholders}){type_clause}
            ORDER BY operation_id ASC, id ASC
            """,
            tuple(params),
        )
        for item in rows:
            operation_id = str(item.get("operation_id") or "").strip()
            if operation_id in items_by_operation:
                items_by_operation[operation_id].append(
                    {**dict(item), "payload": _decode_json_payload(item.get("payload_json"), {})}
                )
    return items_by_operation


def _delete_operation_object_count(summary_payload: Any, items: list[dict[str, Any]]) -> int:
    """删除操作影响的对象数：有明细按明细算，否则回退到 summary 的计数。"""
    if items:
        return len(items)
    if isinstance(summary_payload, dict):
        counts = summary_payload.get("counts")
        if isinstance(counts, dict):
            total = sum(
                int(value or 0)
                for key, value in counts.items()
                if key in {"entities", "relations", "paragraphs", "sources"}
                and isinstance(value, (int, float))
            )
            if total > 0:
                return total
    return 1


def _operation_payload_matches_chat(value: Any, chat_id: str, chat_hashes: set[str]) -> bool:
    if isinstance(value, dict):
        if _metadata_matches_chat(value, chat_id):
            return True
        source = value.get("source") or value.get("item_key")
        if _source_matches_chat(source, chat_id):
            return True
        return any(
            _operation_payload_matches_chat(item, chat_id, chat_hashes) for item in value.values()
        )
    if isinstance(value, list):
        return any(_operation_payload_matches_chat(item, chat_id, chat_hashes) for item in value)
    if isinstance(value, str):
        # 字符串既可能是来源标记，也可能是段落/关系/实体哈希（例如 selector 的 hashes）
        if _source_matches_chat(value, chat_id):
            return True
        return str(value).strip().lower() in chat_hashes
    return False


def _is_chat_scoped_source_for_other(token: Any, chat_id: str) -> bool:
    clean = str(token or "").strip()
    if not clean:
        return False
    for prefix in _CHAT_SCOPED_SOURCE_PREFIXES:
        if clean.startswith(prefix):
            return clean[len(prefix) :].strip() != chat_id
    return False


def _extract_source_tokens(payload: dict[str, Any]) -> list[str]:
    tokens: list[str] = []
    for key in ("sources", "matched_sources", "source"):
        raw = payload.get(key)
        if isinstance(raw, (list, tuple, set)):
            tokens.extend(str(item or "").strip() for item in raw if str(item or "").strip())
        elif isinstance(raw, str) and raw.strip():
            tokens.append(raw.strip())
    return tokens


def _summary_belongs_to_other_chats(summary_payload: Any, chat_id: str) -> bool:
    if not isinstance(summary_payload, dict) or not summary_payload:
        return False
    source_tokens = _extract_source_tokens(summary_payload)
    if not source_tokens:
        return False
    return all(_is_chat_scoped_source_for_other(token, chat_id) for token in source_tokens)


def _selector_can_skip_item_lookup(selector_payload: Any, mode: str, chat_id: str) -> bool:
    if isinstance(selector_payload, str):
        return _is_chat_scoped_source_for_other(selector_payload, chat_id)
    if not isinstance(selector_payload, dict) or not selector_payload:
        return False
    ambiguous_keys = ("paragraph_hashes", "hashes", "items", "query")
    if not any(selector_payload.get(key) for key in ambiguous_keys):
        source_tokens = _extract_source_tokens(selector_payload)
        if source_tokens and all(_is_chat_scoped_source_for_other(token, chat_id) for token in source_tokens):
            return True
        chat_tokens = _metadata_chat_tokens(selector_payload)
        if chat_tokens and chat_id not in chat_tokens:
            return True
        if set(selector_payload.keys()) <= _NON_PARAGRAPH_SELECTOR_KEYS and (
            selector_payload.get("entity_hashes") or selector_payload.get("relation_hashes")
        ):
            return True
        if mode in ("entity", "relation") and not source_tokens:
            return True
    return False


def _timeline_delete_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
    resolved_cache: Optional[dict[str, bool]] = None,
    paragraph_cache: Optional[dict[str, bool]] = None,
) -> list[MemoryTimelineEvent]:
    # 第一轮只用 summary 判定归属（大多数操作在这里就能定），避免为全部操作解码 selector；
    # 若 summary 明确声明了其他聊天流的来源前缀，则跳过后续 selector/明细查询。
    summaries_by_operation = {
        row["operation_id"]: _decode_json_payload(row.get("summary_json"), {}) for row in rows
    }
    modes_by_operation = {
        str(row.get("operation_id") or "").strip(): str(row.get("mode") or "").strip().lower() for row in rows
    }
    candidate_hashes: set[str] = set()
    for summary_payload in summaries_by_operation.values():
        _collect_payload_hashes(summary_payload, candidate_hashes)
    chat_hashes = _resolve_chat_hashes(
        candidate_hashes, chat.chat_id, resolved_cache=resolved_cache, paragraph_cache=paragraph_cache
    )
    matched_operations = {
        operation_id
        for operation_id, summary_payload in summaries_by_operation.items()
        if _operation_payload_matches_chat(summary_payload, chat.chat_id, chat_hashes)
    }

    # 第二轮：summary 无法排除且非明确他群来源的操作再解码 selector 判定。
    summary_unmatched_ids = [
        operation_id
        for operation_id, summary_payload in summaries_by_operation.items()
        if operation_id not in matched_operations and not _summary_belongs_to_other_chats(summary_payload, chat.chat_id)
    ]
    selector_hashes: set[str] = set()
    selectors_by_operation: Dict[str, Any] = {}
    for chunk in _iter_token_chunks(summary_unmatched_ids):
        placeholders = ",".join("?" for _ in chunk)
        selector_rows = _query_memory_records(
            f"SELECT operation_id, selector FROM delete_operations WHERE operation_id IN ({placeholders})",
            tuple(chunk),
        )
        for row in selector_rows:
            selector = _decode_json_payload(row["selector"], row["selector"])
            selectors_by_operation[row["operation_id"]] = selector
            _collect_payload_hashes(selector, selector_hashes)
    newly_seen_hashes = selector_hashes - candidate_hashes
    if newly_seen_hashes:
        chat_hashes |= _resolve_chat_hashes(
            newly_seen_hashes, chat.chat_id, resolved_cache=resolved_cache, paragraph_cache=paragraph_cache
        )
    for operation_id, selector_payload in selectors_by_operation.items():
        if _operation_payload_matches_chat(selector_payload, chat.chat_id, chat_hashes):
            matched_operations.add(operation_id)

    # 第三轮：剔除明确指向其他聊天流或仅含实体/关系哈希的 selector 后再查明细；
    # 关系/实体删除已在上一步通过哈希反查归属，段落删除再读取 paragraph 明细。
    unmatched_ids = [
        operation_id
        for operation_id in summary_unmatched_ids
        if operation_id not in matched_operations
        and not _selector_can_skip_item_lookup(
            selectors_by_operation.get(operation_id),
            modes_by_operation.get(operation_id, ""),
            chat.chat_id,
        )
    ]
    scoped_ids = [operation_id for operation_id in unmatched_ids if selectors_by_operation.get(operation_id)]
    unscoped_ids = [operation_id for operation_id in unmatched_ids if not selectors_by_operation.get(operation_id)]
    items_by_operation = _load_delete_operation_items(scoped_ids, item_types=("paragraph",))
    items_by_operation.update(_load_delete_operation_items(unscoped_ids))

    extra_hashes: set[str] = set()
    for items in items_by_operation.values():
        _collect_item_hashes(items, extra_hashes)
    newly_seen = extra_hashes - candidate_hashes - selector_hashes
    if newly_seen:
        chat_hashes |= _resolve_chat_hashes(
            newly_seen, chat.chat_id, resolved_cache=resolved_cache, paragraph_cache=paragraph_cache
        )
    matched_operations.update(
        operation_id
        for operation_id, items in items_by_operation.items()
        if _operation_payload_matches_chat(items, chat.chat_id, chat_hashes)
    )

    events: list[MemoryTimelineEvent] = []
    for row in rows:
        operation_id = str(row.get("operation_id") or "").strip()
        if not operation_id or operation_id not in matched_operations:
            continue
        summary_payload = summaries_by_operation.get(operation_id, {})
        item_count = _delete_operation_object_count(summary_payload, items_by_operation.get(operation_id, []))
        created_at = _safe_float(row.get("created_at"))
        restored_at = _safe_float(row.get("restored_at"))
        mode = str(row.get("mode") or "").strip()
        reason = str(row.get("reason") or "").strip()
        if created_at is not None and _event_in_range(created_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="delete_executed",
                    category="delete",
                    occurred_at=created_at,
                    chat=chat,
                    title="删除操作执行",
                    summary=reason or f"删除模式：{mode or '未知'}",
                    object_count=item_count,
                    key_id=operation_id,
                    source=mode,
                    attribution="delete_operation.items",
                    metadata={"operation_id": operation_id, "mode": mode},
                    jump_target={"tab": "delete", "params": {"operation_id": operation_id}},
                )
            )
        if restored_at is not None and _event_in_range(restored_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="delete_restored",
                    category="delete",
                    occurred_at=restored_at,
                    chat=chat,
                    title="删除操作恢复",
                    summary=f"已恢复删除操作：{operation_id}",
                    object_count=item_count,
                    key_id=operation_id,
                    source=mode,
                    attribution="delete_operation.items",
                    metadata={"operation_id": operation_id, "mode": mode},
                    jump_target={"tab": "delete", "params": {"operation_id": operation_id}},
                )
            )
    return [event for event in events if _types_match(event, accepted_types)]


def _timeline_profile_content_changes(current_text: str, previous_text: str) -> Dict[str, List[str]]:
    """按画像小节比较正文，忽略空白、占位项和固定维护说明。"""
    def content_lines(text: str) -> List[str]:
        section = ""
        lines: List[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if line.startswith("#"):
                section = line.lstrip("#").strip()
                continue
            if not line or line in {"暂无", "- 暂无"} or line.startswith("人物ID:") or section == "维护备注":
                continue
            content = line.removeprefix("- ")
            value = f"{section}：{content}" if section else content
            if value not in lines:
                lines.append(value)
        return lines

    current = content_lines(current_text)
    previous = content_lines(previous_text)
    current_set, previous_set = set(current), set(previous)
    return {
        "added": [line for line in current if line not in previous_set],
        "removed": [line for line in previous if line not in current_set],
    }


def _timeline_profile_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
    owned_paragraph_hashes: Optional[set[str]] = None,
) -> list[MemoryTimelineEvent]:
    # evidence_ids_json 是画像与证据段落的关联。优先复用已核对的目标段落集合，避免重复查段落表。
    evidence_by_version = {
        (row["person_id"], row["profile_version"]): {
            str(item).strip().lower() for item in _decode_json_payload(row["evidence_ids_json"], []) if str(item).strip()
        }
        for row in rows
    }
    if owned_paragraph_hashes is not None:
        owned = {str(item).strip().lower() for item in owned_paragraph_hashes if str(item).strip()}
    else:
        owned = _matching_paragraph_hashes(set().union(*evidence_by_version.values()), chat.chat_id)
    rows = [row for row in rows if owned.intersection(evidence_by_version[(row["person_id"], row["profile_version"])])]
    person_names = _resolve_source_person_names([str(row["person_id"]) for row in rows])
    # 先用覆盖索引筛出有限数量的快照，再读取正文和前一版本，避免扫描全部大行。
    snapshot_details: Dict[Tuple[str, int], Dict[str, Any]] = {}
    if rows:
        wanted_values = ",".join("(?, ?)" for _ in rows)
        detail_rows = _query_memory_records(
            f"""
            WITH wanted(person_id, profile_version) AS (VALUES {wanted_values})
            SELECT current.person_id, current.profile_version, current.profile_text,
                   previous.profile_version AS previous_version,
                   previous.profile_text AS previous_text,
                   previous.evidence_ids_json AS previous_evidence_ids_json
            FROM wanted
            JOIN person_profile_snapshots current
              ON current.person_id = wanted.person_id AND current.profile_version = wanted.profile_version
            LEFT JOIN person_profile_snapshots previous ON previous.snapshot_id = (
                SELECT snapshot_id FROM person_profile_snapshots
                WHERE person_id = current.person_id AND profile_version < current.profile_version
                ORDER BY profile_version DESC LIMIT 1
            )
            """,
            tuple(value for row in rows for value in (row["person_id"], row["profile_version"])),
        )
        snapshot_details = {(row["person_id"], row["profile_version"]): row for row in detail_rows}
    # 按单个快照去重计数，避免累加同一人物所有历史版本的证据。
    events: list[MemoryTimelineEvent] = []
    for row in rows:
        person_id = str(row.get("person_id") or "").strip()
        evidence_ids = evidence_by_version[(row["person_id"], row["profile_version"])]
        updated_at = _safe_float(row.get("updated_at"))
        if updated_at is None or not _event_in_range(updated_at, time_start, time_end):
            continue
        snapshot = snapshot_details[(row["person_id"], row["profile_version"])]
        previous_version = snapshot["previous_version"]
        changes = _timeline_profile_content_changes(snapshot["profile_text"], snapshot["previous_text"] or "")
        previous_evidence_ids = set(_decode_json_payload(snapshot["previous_evidence_ids_json"], []))
        evidence_added = len(evidence_ids - previous_evidence_ids)
        evidence_removed = len(previous_evidence_ids - evidence_ids)
        if previous_version is None and row["profile_version"] != 1:
            title = "画像快照"
            summary = "缺少前一版本，无法还原具体变更；详情可查看该版本正文。"
            changes = {"added": [], "removed": []}
        elif previous_version is None:
            title = "画像生成"
            summary = "；".join(changes["added"][:2]) or "首次生成画像，暂无可展示的正文内容。"
        elif changes["added"] or changes["removed"]:
            title = "画像内容更新"
            summary = "；".join(
                [f"新增：{line}" for line in changes["added"][:2]]
                + [f"移除：{line}" for line in changes["removed"][:2]]
            )
        elif evidence_added or evidence_removed:
            title = "画像证据更新"
            summary = f"正文未变化；证据新增 {evidence_added} 条、移除 {evidence_removed} 条。"
        else:
            title = "画像快照刷新"
            summary = "与前一版本相比，正文和段落证据未变化。"
        person_name = person_names.get(person_id)
        if person_name:
            title = f"{person_name} · {title}"
        events.append(
            _timeline_event(
                event_type="profile_updated",
                category="profile",
                occurred_at=updated_at,
                chat=chat,
                title=title,
                summary=summary,
                object_count=len(owned.intersection(evidence_ids)),
                key_id=person_id,
                source=str(row.get("source_note") or ""),
                attribution="profile.evidence_paragraph",
                metadata={
                    "person_id": person_id,
                    "profile_version": row["profile_version"],
                    "previous_version": previous_version,
                    "profile_changes": changes,
                    "profile_text": snapshot["profile_text"],
                    "evidence_added": evidence_added,
                    "evidence_removed": evidence_removed,
                    "time_note": "记录时间为该版本最后刷新时间，可能包含缓存续期；正文差异按画像版本比较。",
                },
                jump_target={"tab": "profiles", "params": {"person_id": person_id}},
            )
        )
    return [event for event in events if _types_match(event, accepted_types)]


def _timeline_override_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
) -> List[MemoryTimelineEvent]:
    events: List[MemoryTimelineEvent] = []
    for row in rows:
        source = str(row.get("source") or "").strip()
        person_id = str(row.get("person_id") or "").strip()
        updated_at = _safe_float(row.get("updated_at"))
        if updated_at is None or not _event_in_range(updated_at, time_start, time_end):
            continue
        if chat.chat_id not in source.split(":"):
            continue
        events.append(
            _timeline_event(
                event_type="profile_override_set",
                category="profile",
                occurred_at=updated_at,
                chat=chat,
                title="画像覆写设置",
                summary="人物画像手动覆写与该聊天流来源相关",
                key_id=person_id,
                source=source,
                attribution="profile.override.source",
                metadata={"person_id": person_id},
                jump_target={"tab": "profiles", "params": {"person_id": person_id}},
            )
        )
    return [event for event in events if _types_match(event, accepted_types)]


def _timeline_maintenance_events(
    *,
    chat: MemoryTimelineChat,
    time_start: Optional[float],
    time_end: Optional[float],
    accepted_types: set[str],
    rows: List[Dict[str, Any]],
) -> list[MemoryTimelineEvent]:
    # 显式强化使用已有 V5 操作审计；没有审计的旧记录不推断为人工操作。
    manual_reinforcements: Dict[str, Dict[str, Any]] = {}
    if not accepted_types or accepted_types.intersection({"maintenance", "relation_reinforced"}):
        hashes = sorted({str(row.get("hash") or "").strip() for row in rows if row["last_reinforced"] is not None})
        hashes = [item for item in hashes if item]
        operation_rows: list[dict[str, Any]] = []
        for chunk in _iter_token_chunks(hashes):
            placeholders = ",".join("?" for _ in chunk)
            operation_rows.extend(
                _query_memory_records(
                    f"""
                    SELECT operation_id, reason, updated_by, resolved_hashes_json, result_json
                    FROM memory_v5_operations
                    WHERE action IN ('reinforce', 'remember_forever')
                      AND EXISTS (SELECT 1 FROM json_each(resolved_hashes_json) WHERE value IN ({placeholders}))
                    ORDER BY created_at DESC
                    """,
                    tuple(chunk),
                )
            )
        for operation in operation_rows:
            result = _decode_json_payload(operation.get("result_json"), {})
            if not isinstance(result, dict) or not result.get("success"):
                continue
            statuses = result.get("statuses")
            if not isinstance(statuses, dict):
                continue
            for relation_hash in _decode_json_payload(operation.get("resolved_hashes_json"), []):
                status = statuses.get(relation_hash)
                if relation_hash in manual_reinforcements or not isinstance(status, dict):
                    continue
                reinforced_at = _safe_float(status.get("last_reinforced"))
                if reinforced_at is not None:
                    manual_reinforcements[relation_hash] = {
                        "occurred_at": reinforced_at,
                        "operation_id": operation.get("operation_id"),
                        "updated_by": operation.get("updated_by"),
                        "reason": operation.get("reason") or "通过强化接口执行的显式强化",
                    }

    events: list[MemoryTimelineEvent] = []
    for row in rows:
        paragraph_row = {"metadata": row.get("paragraph_metadata"), "source": row.get("source")}
        relation_hash = str(row.get("hash") or "").strip()
        matched, attribution = _paragraph_matches_chat(paragraph_row, chat.chat_id)
        if not matched:
            continue
        relation_text = " ".join(str(row.get(key) or "").strip() for key in ("subject", "predicate", "object")).strip()
        source = str(row.get("source") or "").strip()
        for event_type, timestamp_key, title in (
            ("relation_reinforced", "last_reinforced", "关系强化"),
            ("relation_frozen", "inactive_since", "关系冻结"),
            ("relation_protected", "protected_until", "关系保护"),
        ):
            occurred_at = _safe_float(row.get(timestamp_key))
            if occurred_at is None:
                continue
            event_metadata: Dict[str, Any] = {
                "relation_hash": relation_hash, "source_paragraph": row.get("source_paragraph")
            }
            if event_type == "relation_reinforced":
                manual = manual_reinforcements.get(relation_hash)
                if manual is not None and manual["occurred_at"] == occurred_at:
                    title = "手动强化"
                    event_metadata.update(manual)
                    event_metadata["reinforcement_kind"] = "manual"
                elif int(row.get("reinforcement_count") or 0) == 1:
                    # 新增事件使用真实创建时间；不能把后续的检查时间当成创建时间。
                    created_at = _safe_float(row.get("created_at"))
                    if created_at is None:
                        continue
                    occurred_at = created_at
                    title = "新增关系"
                    paragraph_metadata = _decode_metadata_payload(row.get("paragraph_metadata"))
                    reason = "新证据段落入库，首次建立关系关联"
                    if paragraph_metadata.get("trigger") == "message_threshold":
                        reason = "聊天消息数量达到阈值，自动聊天总结入库并建立关系关联"
                    event_metadata.update({"reinforcement_kind": "added", "reason": reason})
                else:
                    event_metadata.update({
                        "reinforcement_kind": "unknown",
                        "reason": "这条历史记录未保存触发途径，无法区分新增证据与显式强化",
                    })
            if not _event_in_range(occurred_at, time_start, time_end):
                continue
            events.append(
                _timeline_event(
                    event_type=event_type,
                    category="maintenance",
                    occurred_at=occurred_at,
                    chat=chat,
                    title=title,
                    summary=relation_text or "维护操作影响了该聊天流证据关系",
                    key_id=relation_hash,
                    source=source,
                    attribution=attribution,
                    metadata=event_metadata,
                    jump_target={"tab": "maintenance", "params": {"target": relation_hash or relation_text}},
                )
            )
        accessed_at = _safe_float(row.get("last_access_reinforced_at"))
        if accessed_at is not None and _event_in_range(accessed_at, time_start, time_end):
            events.append(
                _timeline_event(
                    event_type="relation_accessed",
                    category="maintenance",
                    occurred_at=accessed_at,
                    chat=chat,
                    title="使用强化",
                    summary=relation_text,
                    key_id=relation_hash,
                    source=source,
                    attribution=attribution,
                    metadata={
                        "relation_hash": relation_hash,
                        "source_paragraph": row.get("source_paragraph"),
                        "reinforcement_kind": "access",
                        "reason": "记忆检索最终采用了这条关系，满足访问加强冷却条件后提升保留强度",
                    },
                    jump_target={"tab": "maintenance", "params": {"target": relation_hash}},
                )
            )
    return [event for event in events if _types_match(event, accepted_types)]


def _dedupe_timeline_events(events: list[MemoryTimelineEvent]) -> list[MemoryTimelineEvent]:
    seen: set[str] = set()
    deduped: list[MemoryTimelineEvent] = []
    for event in events:
        key = event.event_id
        if key in seen:
            continue
        seen.add(key)
        deduped.append(event)
    return deduped


async def _memory_timeline(
    *,
    chat_id: str,
    time_start: Optional[float],
    time_end: Optional[float],
    types: str,
    limit: int,
) -> MemoryTimelineResponse:
    clean_chat_id = str(chat_id or "").strip()
    if not clean_chat_id:
        raise HTTPException(status_code=400, detail="chat_id 不能为空")
    if time_start is not None and time_end is not None and time_start > time_end:
        raise HTTPException(status_code=400, detail="time_start 不能晚于 time_end")
    safe_limit = max(1, min(500, int(limit or 100)))
    accepted_types = {
        token.strip()
        for token in str(types or "").split(",")
        if token.strip() and token.strip() != "all"
    }

    def _resolve_timeline_chat() -> MemoryTimelineChat:
        """定位聊天流并解析展示名；同步查库放在工作线程，避免阻塞 WebUI 事件循环。"""
        chat_session = _chat_manager.get_existing_session_by_session_id(clean_chat_id)
        if chat_session is None:
            raise HTTPException(status_code=400, detail=f"聊天流不存在: {clean_chat_id}")
        return _timeline_chat_from_session(chat_session)

    def _collect_timeline_events(chat: MemoryTimelineChat) -> List[MemoryTimelineEvent]:
        """按请求的事件类型选择来源，在时间窗口内按时间上界和主键分批查询。"""
        collected: List[MemoryTimelineEvent] = []
        paragraph_ownership_cache: dict[str, bool] = {}
        resolved_hash_cache: dict[str, bool] = {}
        target_paragraph_hashes_cache: Optional[set[str]] = None

        sources = tuple(sorted(_timeline_sources_for_chat(chat.chat_id)))
        placeholders = ",".join("?" for _ in sources)
        # 历史 metadata 可能是 UTF-8 字节。SQL 预筛后仍按解码出的真实聊天 ID 精确匹配。
        paragraph_filter = f"source IN ({placeholders}) OR CAST(metadata AS TEXT) LIKE ?"
        chat_params = (*sources, f"%{chat.chat_id}%")

        def _get_target_paragraph_hashes() -> set[str]:
            nonlocal target_paragraph_hashes_cache
            if target_paragraph_hashes_cache is not None:
                return target_paragraph_hashes_cache
            rows = _query_memory_records(
                f"SELECT hash, metadata, source FROM paragraphs WHERE {paragraph_filter}",
                chat_params,
            )
            matched_hashes: set[str] = set()
            for row in rows:
                token = str(row.get("hash") or "").strip()
                if not token:
                    continue
                is_match = _paragraph_matches_chat(row, chat.chat_id)[0]
                paragraph_ownership_cache[token.lower()] = is_match
                if is_match:
                    matched_hashes.add(token)
            target_paragraph_hashes_cache = matched_hashes
            return target_paragraph_hashes_cache

        def collect(
            build_events: Callable[..., List[MemoryTimelineEvent]],
            sql: str,
            params: Tuple[Any, ...],
            key: str,
            event_times: Dict[str, Tuple[str, ...]],
            *,
            max_scan_rows: Optional[int] = None,
            extra_kwargs: Optional[Dict[str, Any]] = None,
        ) -> None:
            columns = tuple(
                column for column, kinds in event_times.items()
                if not accepted_types or not accepted_types.isdisjoint(kinds)
            )
            if not columns:
                return
            # 一行可能同时生成创建、更新、删除等事件。SQL 只按它能产生的最晚时间排序，
            # 精确归属和事件类型在组装时核对，直到下一页不可能有更晚的入选事件。
            time_clause, bounds = _timeline_time_clause(time_start, time_end, columns)
            upper = columns[0] if len(columns) == 1 else (
                "MAX(" + ", ".join(f"COALESCE({column}, 0)" for column in columns) + ")"
            )
            batch_size = min(max(32, safe_limit * 2), _QUERY_TOKEN_CHUNK_SIZE)
            cursor: Tuple[Any, ...] = ()
            selected: List[MemoryTimelineEvent] = []
            scanned_rows = 0
            builder_kwargs = extra_kwargs or {}
            while True:
                page_limit = batch_size if max_scan_rows is None else min(batch_size, max_scan_rows - scanned_rows)
                if page_limit <= 0:
                    break
                seek = f" AND (page_time, {key}) < (?, ?)" if cursor else ""
                rows = _query_memory_records(
                    f"""
                    SELECT *, {upper} AS page_time FROM ({sql})
                    WHERE page_time IS NOT NULL{time_clause}{seek}
                    ORDER BY page_time DESC, {key} DESC LIMIT ?
                    """,
                    (*params, *bounds, *cursor, page_limit),
                )
                if not rows:
                    break
                scanned_rows += len(rows)
                selected.extend(build_events(
                    chat=chat,
                    time_start=time_start,
                    time_end=time_end,
                    accepted_types=accepted_types,
                    rows=rows,
                    **builder_kwargs,
                ))
                selected = sorted(
                    _dedupe_timeline_events(selected), key=lambda event: event.occurred_at, reverse=True
                )[:safe_limit]
                if len(rows) < page_limit:
                    break
                if max_scan_rows is not None and scanned_rows >= max_scan_rows:
                    break
                cursor = (rows[-1]["page_time"], rows[-1][key])
                if len(selected) == safe_limit and selected[-1].occurred_at >= cursor[0]:
                    break
            collected.extend(selected)

        collect(
            _timeline_paragraph_events,
            f"""SELECT hash, content, created_at, updated_at, metadata, source, is_deleted, deleted_at
                FROM paragraphs WHERE {paragraph_filter}""",
            chat_params, "hash",
            {
                "created_at": ("paragraph", "paragraph_created"),
                "updated_at": ("paragraph", "paragraph_updated"),
                "deleted_at": ("paragraph", "paragraph_deleted"),
            },
        )
        collect(
            _timeline_episode_events,
            f"""SELECT episode_id, source, title, summary, paragraph_count, created_at, updated_at
                FROM episodes WHERE source IN ({placeholders})""",
            sources, "episode_id",
            {"created_at": ("episode", "episode_created"), "updated_at": ("episode", "episode_updated")},
        )
        collect(
            _timeline_feedback_events,
            "SELECT * FROM memory_feedback_tasks WHERE session_id = ?",
            (chat.chat_id,), "id",
            {
                "COALESCE(updated_at, query_timestamp, created_at)": (
                    "feedback", "feedback_correction_applied", "profile", "profile_updated",
                ),
                "rolled_back_at": ("feedback", "feedback_correction_rollback"),
            },
        )
        collect(
            _timeline_delete_events,
            """SELECT operation_id, mode, reason, requested_by, status, created_at, restored_at, summary_json
               FROM delete_operations""",
            (), "operation_id",
            {"created_at": ("delete", "delete_executed"), "restored_at": ("delete", "delete_restored")},
            max_scan_rows=_MAX_UNBOUNDED_DELETE_SCAN_ROWS if (time_start is None and time_end is None) else None,
            extra_kwargs={"resolved_cache": resolved_hash_cache, "paragraph_cache": paragraph_ownership_cache},
        )
        if not accepted_types or accepted_types.intersection({"profile", "profile_updated"}):
            _ensure_timeline_indexes()
            target_hashes = _get_target_paragraph_hashes()
            if target_hashes:
                target_hashes_json = json.dumps(sorted(target_hashes))
                # 直接复用当前请求已核对的目标段落哈希集合，避免分页查询反复触发 CAST(metadata AS TEXT) LIKE 扫描。
                collect(
                    _timeline_profile_events,
                    """SELECT DISTINCT pps.snapshot_id, pps.person_id, pps.profile_version, pps.updated_at,
                               pps.source_note, pps.evidence_ids_json
                        FROM person_profile_snapshots pps, json_each(pps.evidence_ids_json) je
                        WHERE je.value IN (SELECT value FROM json_each(?))""",
                    (target_hashes_json,),
                    "snapshot_id",
                    {"updated_at": ("profile", "profile_updated")},
                    extra_kwargs={"owned_paragraph_hashes": target_hashes},
                )
        collect(
            _timeline_override_events,
            "SELECT person_id, updated_at, updated_by, source FROM person_profile_overrides WHERE instr(source, ?) > 0",
            (chat.chat_id,), "person_id",
            {"updated_at": ("profile", "profile_override_set")},
        )
        if not accepted_types or accepted_types.intersection(_MAINTENANCE_TIMELINE_TYPES):
            target_hashes = _get_target_paragraph_hashes()
            if target_hashes:
                target_hashes_json = json.dumps(sorted(target_hashes))
                collect(
                    _timeline_maintenance_events,
                    """SELECT r.hash, r.subject, r.predicate, r.object, r.source_paragraph, r.last_reinforced,
                               r.created_at, r.last_access_reinforced_at, r.reinforcement_count, r.inactive_since,
                               r.protected_until, p.source, p.metadata AS paragraph_metadata
                        FROM relations r JOIN paragraphs p ON p.hash = r.source_paragraph
                        WHERE r.source_paragraph IN (SELECT value FROM json_each(?))""",
                    (target_hashes_json,),
                    "hash",
                    {
                        "last_reinforced": ("maintenance", "relation_reinforced"),
                        "created_at": ("maintenance", "relation_reinforced"),
                        "inactive_since": ("maintenance", "relation_frozen"),
                        "protected_until": ("maintenance", "relation_protected"),
                        "last_access_reinforced_at": ("maintenance", "relation_accessed"),
                    },
                )
        return collected

    # 收集器内部是同步 SQLite 查询，放到工作线程执行，避免阻塞 WebUI 事件循环。
    chat = await asyncio.to_thread(_resolve_timeline_chat)
    try:
        events = await asyncio.to_thread(_collect_timeline_events, chat)
    except Exception:
        logger.exception(f"查询记忆审计时间线失败: chat_id={chat.chat_id}, types={sorted(accepted_types)}")
        raise
    events = _dedupe_timeline_events(events)
    events.sort(key=lambda item: item.occurred_at, reverse=True)
    items = events[:safe_limit]
    by_type: dict[str, int] = {}
    for event in items:
        by_type[event.category] = by_type.get(event.category, 0) + 1
        by_type[event.event_type] = by_type.get(event.event_type, 0) + 1

    # 时间边界直接取自本次返回的事件；没有事件时回退到请求范围或最近 7 天。
    if items:
        min_time: Optional[float] = items[-1].occurred_at
        max_time: Optional[float] = items[0].occurred_at
    else:
        now = datetime.now(tz=timezone.utc)
        fallback_start = (now - timedelta(days=7)).timestamp()
        fallback_end = now.timestamp()
        min_time = time_start if time_start is not None else fallback_start
        max_time = time_end if time_end is not None else fallback_end

    return MemoryTimelineResponse(
        success=True,
        chat=chat,
        range=MemoryTimelineRange(
            time_start=time_start,
            time_end=time_end,
            min_time=min_time,
            max_time=max_time,
        ),
        items=items,
        summary={
            "total": len(items),
            "by_type": by_type,
        },
    )


def _load_import_chat_targets() -> ImportChatTargetsResponse:
    """同步加载导入/时间线面板的聊天流列表。"""
    with get_db_session() as session:
        rows = list(
            session.exec(
                select(ChatSession).order_by(
                    col(ChatSession.last_active_timestamp).desc(),
                    col(ChatSession.created_timestamp).desc(),
                )
            ).all()
        )
        session_ids = [str(chat_session.session_id or "").strip() for chat_session in rows]
        latest_messages = batch_latest_message_identities([item for item in session_ids if item], session)
        targets = [
            ImportChatTarget(
                chat_id=chat_session.session_id,
                chat_name=_get_chat_name(chat_session, latest_messages),
                platform=chat_session.platform,
                group_id=chat_session.group_id,
                user_id=chat_session.user_id,
                account_id=chat_session.account_id,
                scope=chat_session.scope,
                is_group=bool(chat_session.group_id),
                last_active_at=chat_session.last_active_timestamp.timestamp()
                if chat_session.last_active_timestamp
                else None,
            )
            for chat_session in rows
            if str(chat_session.session_id or "").strip()
        ]
    return ImportChatTargetsResponse(success=True, data=targets)

async def _graph_get_node_detail(
    node_id: str,
    *,
    relation_limit: int,
    paragraph_limit: int,
    evidence_node_limit: int,
) -> dict:
    payload = await memory_service.graph_admin(
        action="node_detail",
        node_id=node_id,
        relation_limit=relation_limit,
        paragraph_limit=paragraph_limit,
        evidence_node_limit=evidence_node_limit,
    )
    if not bool(payload.get("success", False)):
        raise HTTPException(status_code=404, detail=str(payload.get("error", "未找到节点详情")))
    return payload


async def _graph_get_edge_detail(
    source: str,
    target: str,
    *,
    paragraph_limit: int,
    evidence_node_limit: int,
) -> dict:
    payload = await memory_service.graph_admin(
        action="edge_detail",
        source=source,
        target=target,
        paragraph_limit=paragraph_limit,
        evidence_node_limit=evidence_node_limit,
    )
    if not bool(payload.get("success", False)):
        raise HTTPException(status_code=404, detail=str(payload.get("error", "未找到边详情")))
    return payload


def _trim_memory_text(value: Any, limit: int = 160) -> str:
    text = str(value or "").strip()
    return text[:limit] + ("..." if len(text) > limit else "")


def _format_memory_relation(subject: Any, predicate: Any, obj: Any) -> str:
    return " ".join(str(item or "").strip() for item in (subject, predicate, obj) if str(item or "").strip())


def _format_graph_paragraph(row: dict[str, Any], entities: list[str], relations: list[dict[str, Any]]) -> dict[str, Any]:
    content = str(row.get("content") or "").strip()
    return {
        "hash": str(row.get("hash") or "").strip(),
        "content": content,
        "preview": _trim_memory_text(content),
        "source": str(row.get("source") or "").strip(),
        "created_at": _safe_float(row.get("created_at")),
        "updated_at": _safe_float(row.get("updated_at")),
        "entity_count": len(entities),
        "relation_count": len(relations),
        "entities": entities,
        "relations": [_format_memory_relation(item.get("subject"), item.get("predicate"), item.get("object")) for item in relations],
    }


def _graph_get_paragraph_detail(paragraph_hash: str, evidence_node_limit: int) -> dict:
    token = str(paragraph_hash or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="paragraph_hash 不能为空")
    rows = _query_memory_records(
        """
        SELECT hash, content, source, created_at, updated_at, metadata, is_deleted, deleted_at
        FROM paragraphs
        WHERE hash = ?
        LIMIT 1
        """,
        (token,),
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"未找到段落: {token}")

    paragraph_row = rows[0]
    if bool(int(paragraph_row.get("is_deleted") or 0)) or paragraph_row.get("deleted_at") is not None:
        raise HTTPException(status_code=404, detail=f"段落已删除: {token}")

    entity_rows = _query_memory_records(
        """
        SELECT e.hash, e.name, pe.mention_count
        FROM paragraph_entities pe
        LEFT JOIN entities e ON e.hash = pe.entity_hash
        WHERE pe.paragraph_hash = ?
        ORDER BY COALESCE(pe.mention_count, 1) DESC, e.name ASC
        """,
        (token,),
    )
    relation_rows = _query_memory_records(
        """
        SELECT r.hash, r.subject, r.predicate, r.object, r.confidence
        FROM paragraph_relations pr
        JOIN relations r ON r.hash = pr.relation_hash
        WHERE pr.paragraph_hash = ?
          AND (r.is_inactive IS NULL OR r.is_inactive = 0)
        ORDER BY r.confidence DESC, r.created_at DESC
        """,
        (token,),
    )
    entities = [str(row.get("name") or row.get("hash") or "").strip() for row in entity_rows]
    entities = [name for name in entities if name]
    paragraph = _format_graph_paragraph(paragraph_row, entities, relation_rows)

    nodes: list[dict[str, Any]] = [
        {
            "id": f"paragraph:{token}",
            "type": "paragraph",
            "content": str(paragraph_row.get("content") or ""),
            "metadata": {
                "hash": token,
                "source": paragraph.get("source"),
                "updated_at": paragraph.get("updated_at"),
                "entity_count": len(entities),
                "relation_count": len(relation_rows),
                "preview": paragraph.get("preview"),
            },
        }
    ]
    edges: list[dict[str, Any]] = []
    node_ids = {f"paragraph:{token}"}

    for row in entity_rows:
        entity_name = str(row.get("name") or row.get("hash") or "").strip()
        if not entity_name:
            continue
        node_id = f"entity:{entity_name}"
        if node_id not in node_ids:
            node_ids.add(node_id)
            nodes.append({"id": node_id, "type": "entity", "content": entity_name, "metadata": {"entity_name": entity_name}})
        mention_count = int(row.get("mention_count") or 1)
        edges.append(
            {
                "source": f"paragraph:{token}",
                "target": node_id,
                "kind": "mentions",
                "label": f"提及 ×{mention_count}" if mention_count > 1 else "提及",
                "weight": float(max(1, mention_count)),
            }
        )

    for row in relation_rows:
        relation_hash = str(row.get("hash") or "").strip()
        if not relation_hash:
            continue
        relation_node_id = f"relation:{relation_hash}"
        relation_text = _format_memory_relation(row.get("subject"), row.get("predicate"), row.get("object"))
        if relation_node_id not in node_ids:
            node_ids.add(relation_node_id)
            nodes.append(
                {
                    "id": relation_node_id,
                    "type": "relation",
                    "content": relation_text,
                    "metadata": {
                        "hash": relation_hash,
                        "subject": str(row.get("subject") or "").strip(),
                        "predicate": str(row.get("predicate") or "").strip(),
                        "object": str(row.get("object") or "").strip(),
                        "confidence": float(row.get("confidence") or 0.0),
                        "paragraph_count": 1,
                        "paragraph_hashes": [token],
                        "text": relation_text,
                    },
                }
            )
        edges.append({"source": f"paragraph:{token}", "target": relation_node_id, "kind": "supports", "label": "支撑", "weight": 1.0})

    if len(nodes) > evidence_node_limit:
        kept_ids = {node["id"] for node in nodes[:evidence_node_limit]}
        nodes = [node for node in nodes if node["id"] in kept_ids]
        edges = [edge for edge in edges if edge["source"] in kept_ids and edge["target"] in kept_ids]

    return {
        "success": True,
        "paragraph": paragraph,
        "evidence_graph": {
            "nodes": nodes,
            "edges": edges,
            "focus_entities": entities,
        },
    }

async def _source_list() -> dict:
    raw = await memory_service.source_admin(action="list")
    return await asyncio.to_thread(_decorate_memory_sources, raw)

async def _query_aggregate(
    query: str,
    *,
    limit: int,
    chat_id: str,
    person_id: str,
    time_start: float | None,
    time_end: float | None,
) -> dict:
    result: MemorySearchResult = await memory_service.search(
        query,
        limit=limit,
        mode="aggregate",
        chat_id=chat_id,
        person_id=person_id,
        time_start=time_start,
        time_end=time_end,
        respect_filter=False,
    )
    return {"success": True, **result.to_dict()}


async def _episode_list(
    *,
    query: str,
    limit: int,
    source: str,
    person_id: str,
    platform: str,
    user_id: str,
    time_start: float | None,
    time_end: float | None,
) -> dict:
    def resolve_person() -> str:
        resolved_person_id = str(person_id or "").strip()
        if not resolved_person_id and str(platform or "").strip() and str(user_id or "").strip():
            resolved_person_id = resolve_person_id_for_memory(
                platform=str(platform or "").strip(),
                user_id=str(user_id or "").strip(),
                strict_known=False,
            )
        return resolved_person_id

    clean_person_id = await asyncio.to_thread(resolve_person)

    payload = await memory_service.episode_admin(
        action="list",
        query=query,
        limit=limit,
        source=source,
        person_id=clean_person_id,
        time_start=time_start,
        time_end=time_end,
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return payload

    person_ids = [_episode_person_id(item) for item in payload["items"] if isinstance(item, dict)]
    identities = await asyncio.to_thread(_get_person_identities, person_ids)
    items = []
    for item in payload["items"]:
        if not isinstance(item, dict):
            items.append(item)
            continue
        items.append(_enrich_episode_person_name(item, identities))

    payload = dict(payload)
    payload["items"] = items
    return payload


async def _episode_get(episode_id: str) -> dict:
    payload = await memory_service.episode_admin(action="get", episode_id=episode_id)
    if isinstance(payload, dict) and isinstance(payload.get("episode"), dict):
        payload = dict(payload)
        episode = payload["episode"]
        identities = await asyncio.to_thread(_get_person_identities, [_episode_person_id(episode)])
        payload["episode"] = _enrich_episode_person_name(episode, identities)
    return payload

async def _profile_query(
    *,
    person_id: str,
    person_keyword: str,
    platform: str,
    user_id: str,
    limit: int,
    force_refresh: bool,
) -> dict:
    clean_person_id = str(person_id or "").strip()
    if not clean_person_id and str(platform or "").strip() and str(user_id or "").strip():
        clean_person_id = await asyncio.to_thread(
            lambda: resolve_person_id_for_memory(
                platform=str(platform or "").strip(),
                user_id=str(user_id or "").strip(),
                strict_known=False,
            )
        )
    if not clean_person_id and person_keyword.strip():
        clean_person_id = await asyncio.to_thread(_resolve_exact_person_id_from_alias_overrides, person_keyword)
    return await memory_service.profile_admin(
        action="query",
        person_id=clean_person_id,
        person_keyword=person_keyword,
        limit=limit,
        force_refresh=force_refresh,
    )


def _iter_person_identities(
    person_ids: Optional[List[str]] = None, *, exclude_person_id: str = "",
) -> Iterator[Tuple[str, str, str, List[str]]]:
    """按需扫描人物身份，供画像展示、关键词检索和同名冲突核对共用。"""
    statement = select(
        PersonInfo.person_id,
        PersonInfo.person_name,
        PersonInfo.user_nickname,
        PersonInfo.group_cardname,
    )
    if person_ids is not None:
        clean_ids = list(dict.fromkeys(pid.strip() for pid in person_ids if pid.strip()))
        if not clean_ids:
            return
        statement = statement.where(col(PersonInfo.person_id).in_(clean_ids))

    try:
        with get_db_session(auto_commit=False) as session:
            for person_id, person_name, user_nickname, group_cardname in session.exec(statement):
                pid = person_id.strip()
                if not pid or pid == exclude_person_id:
                    continue
                # 复用写入侧的群名片格式校验，确保身份匹配不会漏掉损坏的记录。
                try:
                    cardnames = parse_group_cardname_json(group_cardname, strict=True) or []
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"人物 {pid} 的群名片解析失败") from exc
                yield pid, (person_name or "").strip(), user_nickname.strip(), [
                    item.group_cardname for item in cardnames
                ]
    except Exception as exc:
        logger.exception("查询记忆关联的人物身份失败")
        raise HTTPException(status_code=500, detail="查询记忆关联的人物身份失败") from exc


def _get_person_identities(person_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """按页批量读取人物姓名、平台昵称与群名片，供画像与 Episode 展示和检索。"""
    return {
        pid: {"person_name": name, "user_nickname": nickname, "group_cardname_list": cardnames}
        for pid, name, nickname, cardnames in _iter_person_identities(person_ids)
    }


def _episode_person_id(item: dict) -> str:
    item_person_id = str(item.get("person_id", "") or "").strip()
    if item_person_id:
        return item_person_id
    participants = item.get("participants")
    if isinstance(participants, list):
        for participant in participants:
            if isinstance(participant, dict):
                candidate = str(participant.get("person_id", "") or participant.get("id", "") or "").strip()
            else:
                candidate = str(participant or "").strip()
            if candidate:
                return candidate
    return ""


def _enrich_episode_person_name(item: Dict[str, Any], identities: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    enriched = dict(item)
    item_person_id = _episode_person_id(enriched)
    enriched["person_id"] = item_person_id
    enriched["person_name"] = identities.get(item_person_id, {}).get("person_name", "")
    return enriched


async def _profile_list(limit: int) -> dict:
    payload = await memory_service.profile_admin(action="list", limit=limit)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return payload

    # 一次性取回本页所有人物身份，避免逐条查库；身份字段同时用于展示与关键词命中
    profile_person_ids = [
        str(item.get("person_id", "") or "").strip()
        for item in payload["items"]
        if isinstance(item, dict)
    ]
    identities = await asyncio.to_thread(_get_person_identities, profile_person_ids)

    items = []
    for item in payload["items"]:
        if not isinstance(item, dict):
            items.append(item)
            continue
        enriched = dict(item)
        person_id = str(enriched.get("person_id", "") or "").strip()
        identity = identities.get(person_id, {})
        enriched["person_name"] = identity.get("person_name", "")
        enriched["user_nickname"] = identity.get("user_nickname", "")
        enriched["group_cardname_list"] = identity.get("group_cardname_list", [])
        items.append(enriched)

    payload = dict(payload)
    payload["items"] = items
    return payload


def _profile_search_result(
    items: list[dict[str, Any]],
    *,
    limit: int,
    clean_person_id: str,
    person_keyword: str,
    platform: str,
    user_id: str,
) -> dict[str, Any]:
    page = items[:limit]
    return {
        "success": True,
        "items": page,
        "count": len(page),
        "query": {
            "person_id": clean_person_id,
            "person_keyword": person_keyword,
            "platform": platform,
            "user_id": user_id,
        },
    }


_PROFILE_SEARCH_SELECT_COLUMNS = """
    s.person_id,
    s.profile_version,
    s.profile_text,
    s.aliases_json,
    s.updated_at,
    s.expires_at,
    s.source_note,
    o.person_id AS override_person_id,
    o.override_text,
    o.updated_at AS override_updated_at,
    o.updated_by AS override_updated_by,
    o.source AS override_source
"""


def _build_profile_search_items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把画像快照与人工覆写联合行批量组装为画像检索条目。"""

    person_ids = [
        str(row.get("person_id") or "").strip()
        for row in rows
        if str(row.get("person_id") or "").strip()
    ]
    identities = _get_person_identities(person_ids) if person_ids else {}
    items: list[dict[str, Any]] = []
    for row in rows:
        pid = str(row.get("person_id") or "").strip()
        if not pid:
            continue
        override = None
        if row.get("override_person_id") is not None:
            override = {
                "person_id": str(row.get("override_person_id") or ""),
                "override_text": str(row.get("override_text") or ""),
                "updated_at": row.get("override_updated_at"),
                "updated_by": str(row.get("override_updated_by") or ""),
                "source": str(row.get("override_source") or ""),
            }
        raw_aliases = _decode_json_payload(row.get("aliases_json"), [])
        aliases = (
            [str(alias or "").strip() for alias in raw_aliases if str(alias or "").strip()]
            if isinstance(raw_aliases, list)
            else []
        )
        identity = identities.get(pid, {})
        items.append(
            {
                "person_id": pid,
                "profile_version": int(row.get("profile_version") or 0),
                "profile_text": str(row.get("profile_text") or ""),
                "aliases": aliases,
                "updated_at": row.get("updated_at"),
                "expires_at": row.get("expires_at"),
                "source_note": str(row.get("source_note") or ""),
                "has_manual_override": bool(override),
                "manual_override": override,
                "person_name": identity.get("person_name", ""),
                "user_nickname": identity.get("user_nickname", ""),
                "group_cardname_list": identity.get("group_cardname_list", []),
            }
        )
    return items


def _load_profile_search_items(person_ids: list[str]) -> list[dict[str, Any]]:
    """按 person_id 列表单批联合查询最新画像快照与人工覆写，避免逐人 N+1 查库。"""

    clean_ids = list(dict.fromkeys(str(item or "").strip() for item in person_ids if str(item or "").strip()))
    if not clean_ids:
        return []
    rows = _query_memory_records(
        f"""
        SELECT {_PROFILE_SEARCH_SELECT_COLUMNS}
        FROM person_profile_snapshots s
        JOIN (
            SELECT person_id, MAX(profile_version) AS max_version
            FROM person_profile_snapshots
            WHERE person_id IN (SELECT value FROM json_each(?))
            GROUP BY person_id
        ) latest
          ON latest.person_id = s.person_id
         AND latest.max_version = s.profile_version
        LEFT JOIN person_profile_overrides o
          ON o.person_id = s.person_id
        """,
        (json.dumps(clean_ids),),
    )
    order_index = {pid: idx for idx, pid in enumerate(clean_ids)}
    rows.sort(key=lambda row: order_index.get(str(row.get("person_id") or "").strip(), len(order_index)))
    return _build_profile_search_items(rows)


def _search_profile_search_items(keyword: str, limit: int) -> list[dict[str, Any]]:
    """在工作线程内通过单批 SQL（LATEST JOIN + LEFT JOIN）检索并按相关性排序人物画像。"""

    if not keyword:
        rows = _query_memory_records(
            f"""
            SELECT {_PROFILE_SEARCH_SELECT_COLUMNS}
            FROM person_profile_snapshots s
            JOIN (
                SELECT person_id, MAX(profile_version) AS max_version
                FROM person_profile_snapshots
                GROUP BY person_id
            ) latest
              ON latest.person_id = s.person_id
             AND latest.max_version = s.profile_version
            LEFT JOIN person_profile_overrides o
              ON o.person_id = s.person_id
            ORDER BY s.updated_at DESC, s.person_id DESC
            LIMIT ?
            """,
            (limit,),
        )
        return _build_profile_search_items(rows)

    manual_aliases_by_person = _get_person_profile_manual_aliases(None)
    matched_ids = _find_person_ids_by_identity_keyword(keyword, manual_aliases_by_person)
    matched_id_set = set(matched_ids)
    pattern = _memory_like_pattern(keyword)
    rows = _query_memory_records(
        f"""
        WITH latest_profiles AS (
            SELECT {_PROFILE_SEARCH_SELECT_COLUMNS}
            FROM person_profile_snapshots s
            JOIN (
                SELECT person_id, MAX(profile_version) AS max_version
                FROM person_profile_snapshots
                GROUP BY person_id
            ) latest
              ON latest.person_id = s.person_id
             AND latest.max_version = s.profile_version
            LEFT JOIN person_profile_overrides o
              ON o.person_id = s.person_id
        )
        SELECT *
        FROM latest_profiles
        WHERE person_id IN (SELECT value FROM json_each(?))
           OR LOWER(COALESCE(person_id, '')) LIKE ? ESCAPE '\\'
           OR LOWER(COALESCE(profile_text, '')) LIKE ? ESCAPE '\\'
           OR LOWER(COALESCE(source_note, '')) LIKE ? ESCAPE '\\'
           OR EXISTS (
               SELECT 1
               FROM json_each(
                   CASE
                       WHEN json_valid(aliases_json) AND json_type(aliases_json) = 'array'
                       THEN aliases_json
                       ELSE '[]'
                   END
               ) ja
               WHERE LOWER(CAST(ja.value AS TEXT)) LIKE ? ESCAPE '\\'
           )
           OR LOWER(COALESCE(override_text, '')) LIKE ? ESCAPE '\\'
        """,
        (json.dumps(matched_ids), pattern, pattern, pattern, pattern, pattern),
    )
    candidates = _build_profile_search_items(rows)
    scored_items: list[tuple[int, float, int, dict[str, Any]]] = []
    for index, item in enumerate(candidates):
        item_person_id = str(item.get("person_id") or "").strip()
        score = _score_profile_search_match(
            item,
            keyword,
            manual_aliases_by_person.get(item_person_id, []),
            pre_matched=item_person_id in matched_id_set,
        )
        if score > 0:
            scored_items.append((score, _safe_float(item.get("updated_at")) or 0.0, -index, item))
    scored_items.sort(key=lambda entry: (entry[0], entry[1], entry[2]), reverse=True)
    return [entry[3] for entry in scored_items]


def _get_person_profile_manual_aliases(person_ids: Optional[list[str]] = None) -> dict[str, list[str]]:
    """批量读取人工维护的人物画像别名覆盖（person_profile_alias_overrides）。"""

    if person_ids is not None:
        clean_ids = [str(item or "").strip() for item in person_ids if str(item or "").strip()]
        clean_ids = list(dict.fromkeys(clean_ids))
        if not clean_ids:
            return {}
        rows: list[dict[str, Any]] = []
        for chunk in _iter_token_chunks(clean_ids):
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(
                _query_memory_records(
                    f"""
                    SELECT person_id, aliases_json
                    FROM person_profile_alias_overrides
                    WHERE person_id IN ({placeholders})
                    """,
                    tuple(chunk),
                )
            )
    else:
        rows = _query_memory_records(
            """
            SELECT person_id, aliases_json
            FROM person_profile_alias_overrides
            """
        )

    aliases_by_person: dict[str, list[str]] = {}
    for row in rows:
        pid = str(row.get("person_id") or "").strip()
        if not pid:
            continue
        try:
            decoded = json.loads(row["aliases_json"])
        except (json.JSONDecodeError, TypeError) as exc:
            raise HTTPException(status_code=500, detail=f"人物 {pid} 的人工别名数据解析失败") from exc
        if not isinstance(decoded, list) or not all(isinstance(alias, str) for alias in decoded):
            raise HTTPException(status_code=500, detail=f"人物 {pid} 的人工别名必须是字符串列表")
        aliases = [alias.strip() for alias in decoded if alias.strip()]
        if aliases:
            aliases_by_person[pid] = aliases
    return aliases_by_person


def _resolve_exact_person_id_from_alias_overrides(keyword: str) -> str:
    """当人工别名覆盖精确命中唯一人物且与已知档案无同名冲突时，返回对应 person_id。"""

    needle = str(keyword or "").strip()
    if not needle:
        return ""
    folded = needle.casefold()
    manual_aliases = _get_person_profile_manual_aliases()
    override_candidates = {
        pid
        for pid, aliases in manual_aliases.items()
        if pid.casefold() == folded or any(alias.casefold() == folded for alias in aliases)
    }
    if len(override_candidates) != 1:
        return ""

    candidate = next(iter(override_candidates))
    for row in _query_memory_records(
        "SELECT DISTINCT person_id, alias FROM person_identity_aliases"
    ):
        pid = str(row.get("person_id") or "").strip()
        alias = str(row.get("alias") or "").strip()
        if pid and pid != candidate and alias.casefold() == folded:
            return ""

    for pid, name, nickname, cardnames in _iter_person_identities(exclude_person_id=candidate):
        if any(token.casefold() == folded for token in (pid, name, nickname, *cardnames)):
            return ""
    return candidate


def _find_person_ids_by_identity_keyword(keyword: str, manual_aliases: Dict[str, List[str]]) -> List[str]:
    """按姓名、平台昵称、群名片及画像别名覆盖找出 person_id。"""

    needle = str(keyword or "").strip().casefold()
    if not needle:
        return []
    matched: list[str] = []
    for pid, aliases in manual_aliases.items():
        if needle in pid.casefold() or any(needle in alias.casefold() for alias in aliases):
            matched.append(pid)

    for row in _query_memory_records(
        "SELECT DISTINCT person_id, alias FROM person_identity_aliases"
    ):
        pid = str(row.get("person_id") or "").strip()
        alias = str(row.get("alias") or "").strip()
        if pid and alias and needle in alias.casefold():
            matched.append(pid)

    for pid, name, nickname, cardnames in _iter_person_identities():
        if any(needle in token.casefold() for token in (name, nickname, *cardnames)):
            matched.append(pid)
    return list(dict.fromkeys(matched))


def _score_profile_search_match(
    item: dict[str, Any],
    needle: str,
    manual_aliases: list[str],
    *,
    pre_matched: bool = False,
) -> int:
    """对人物画像搜索命中结果按精确度分层打分，0 表示未命中。"""

    item_person_id = str(item.get("person_id", "") or "").strip()
    folded_id = item_person_id.casefold()
    if folded_id == needle:
        return 100

    person_name = str(item.get("person_name", "") or "").strip()
    user_nickname = str(item.get("user_nickname", "") or "").strip()
    raw_cardnames = item.get("group_cardname_list")
    group_cardnames = [
        str(name or "").strip()
        for name in (raw_cardnames if isinstance(raw_cardnames, list) else [])
        if str(name or "").strip()
    ]
    raw_aliases = item.get("aliases")
    snapshot_aliases = [
        str(name or "").strip()
        for name in (raw_aliases if isinstance(raw_aliases, list) else [])
        if str(name or "").strip()
    ]

    primary_tokens = [token for token in (person_name, *manual_aliases) if token]
    if any(token.casefold() == needle for token in primary_tokens):
        return 95

    secondary_tokens = [token for token in (user_nickname, *group_cardnames, *snapshot_aliases) if token]
    if any(token.casefold() == needle for token in secondary_tokens):
        return 90

    identity_tokens = [*primary_tokens, *secondary_tokens]
    if (folded_id and folded_id.startswith(needle)) or any(
        token.casefold().startswith(needle) for token in identity_tokens
    ):
        return 80

    if (folded_id and needle in folded_id) or any(needle in token.casefold() for token in identity_tokens):
        return 70

    if pre_matched:
        return 55

    override = item.get("manual_override")
    override_text = ""
    if isinstance(override, dict):
        override_text = str(override.get("override_text", "") or override.get("text", "") or "")
    elif isinstance(override, str):
        override_text = override

    content_haystack = "\n".join(
        [
            str(item.get("profile_text", "") or ""),
            str(item.get("source_note", "") or ""),
            override_text,
        ]
    ).casefold()
    if needle in content_haystack:
        return 40
    return 0


async def _profile_search(
    *,
    person_id: str,
    person_keyword: str,
    platform: str,
    user_id: str,
    limit: int,
) -> dict:
    clean_person_id = str(person_id or "").strip()
    if not clean_person_id and str(platform or "").strip() and str(user_id or "").strip():
        clean_person_id = await asyncio.to_thread(
            resolve_person_id_for_memory,
            platform=str(platform or "").strip(),
            user_id=str(user_id or "").strip(),
            strict_known=False,
        )

    keyword = str(person_keyword or "").strip().casefold()
    if clean_person_id:
        manual_aliases_by_person: dict[str, list[str]] = {}
        if keyword:
            manual_aliases_by_person = await asyncio.to_thread(
                _get_person_profile_manual_aliases,
                [clean_person_id],
            )
        direct_items = await asyncio.to_thread(_load_profile_search_items, [clean_person_id])
        filtered_items = (
            [
                item
                for item in direct_items
                if str(item.get("person_id", "") or "").strip() == clean_person_id
                and (
                    not keyword
                    or _score_profile_search_match(
                        item,
                        keyword,
                        manual_aliases_by_person.get(clean_person_id, []),
                    )
                    > 0
                )
            ]
        )
        return _profile_search_result(
            filtered_items,
            limit=limit,
            clean_person_id=clean_person_id,
            person_keyword=person_keyword,
            platform=platform,
            user_id=user_id,
        )

    items = await asyncio.to_thread(_search_profile_search_items, keyword, limit)
    return _profile_search_result(
        items,
        limit=limit,
        clean_person_id=clean_person_id,
        person_keyword=person_keyword,
        platform=platform,
        user_id=user_id,
    )

async def _feedback_list(limit: int, status: str, rollback_status: str, query: str) -> dict:
    statuses = [item.strip() for item in str(status or "").split(",") if item.strip()]
    rollback_statuses = [item.strip() for item in str(rollback_status or "").split(",") if item.strip()]
    return await memory_service.feedback_admin(
        action="list",
        limit=limit,
        statuses=statuses,
        rollback_statuses=rollback_statuses,
        query=query,
    )

async def _runtime_config() -> dict:
    payload = await memory_service.runtime_admin(action="get_config")
    raw_config = payload.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    raw_integration = config.get("integration")
    integration = raw_integration if isinstance(raw_integration, dict) else {}
    candidate_limit = integration.get("fuzzy_modify_candidate_limit")
    if candidate_limit is not None:
        payload["fuzzy_modify_candidate_limit"] = candidate_limit
    return payload

async def _runtime_auto_save(enabled: bool | None = None) -> dict:
    if enabled is None:
        config = await memory_service.runtime_admin(action="get_config")
        return {"success": bool(config.get("success", False)), "auto_save": bool(config.get("auto_save", False))}
    return await memory_service.runtime_admin(action="set_auto_save", enabled=enabled)

def _memory_config_get_raw() -> dict:
    raw_payload = a_memorix_host_service.get_raw_config_with_meta()
    return {
        "success": True,
        "config": str(raw_payload.get("config", "") or ""),
        "exists": bool(raw_payload.get("exists", False)),
        "using_default": bool(raw_payload.get("using_default", False)),
        "path": str(a_memorix_host_service.get_config_path()),
    }


async def _memory_config_update(payload: MemoryConfigUpdateRequest) -> dict:
    try:
        return await a_memorix_host_service.update_config(payload.config)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"配置数据验证失败: {exc}") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


async def _memory_config_update_raw(payload: MemoryRawConfigUpdateRequest) -> dict:
    try:
        tomlkit.loads(payload.config)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"TOML 格式错误: {exc}") from exc
    try:
        return await a_memorix_host_service.update_raw_config(payload.config)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"配置数据验证失败: {exc}") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

async def _v5_action(action: str, payload: V5ActionRequest) -> dict:
    kwargs: dict[str, Any] = {
        "target": payload.target,
        "reason": payload.reason,
        "updated_by": payload.updated_by,
    }
    if payload.strength is not None:
        kwargs["strength"] = payload.strength
    return await memory_service.v5_admin(action=action, **kwargs)

async def _fact_update(claim_id: str, payload: FactUpdateRequest) -> dict:
    update_fields = payload.model_dump(exclude_unset=True)
    update_fields.setdefault("reason", payload.reason)
    update_fields.setdefault("updated_by", payload.updated_by)
    return await memory_service.fact_admin(
        action="update",
        claim_id=claim_id,
        **update_fields,
    )

async def _memory_correction_preview(payload: MemoryCorrectionPreviewRequest) -> dict:
    resolved_chat_id = await asyncio.to_thread(_resolve_memory_correction_chat_id, payload.chat_id)
    target_payload: Dict[str, Any] = (
        {"targets": [target.model_dump() for target in payload.targets]} if payload.targets is not None else {}
    )
    return await memory_service.memory_correction_admin(
        action="preview",
        request_text=payload.request_text,
        **target_payload,
        scope=payload.scope,
        person_id=payload.person_id,
        person_keyword=payload.person_keyword,
        chat_id=resolved_chat_id,
        limit=payload.limit,
        requested_by=payload.requested_by,
        reason=payload.reason,
    )

async def _import_guide() -> dict:
    payload = await memory_service.import_admin(action="get_guide")
    if not isinstance(payload, dict):
        return {"success": False, "error": "invalid_payload"}
    if not bool(payload.get("success", False)):
        return payload
    if isinstance(payload.get("content"), str):
        return payload

    settings = payload.get("settings") if isinstance(payload.get("settings"), dict) else None
    if settings is None:
        settings_payload = await memory_service.import_admin(action="get_settings")
        if not isinstance(settings_payload, dict):
            return {"success": False, "error": "invalid_payload"}
        if not bool(settings_payload.get("success", False)):
            return settings_payload
        settings = settings_payload.get("settings") if isinstance(settings_payload.get("settings"), dict) else {}

    return {
        "success": True,
        "source": "local",
        "path": "generated://memory_import_guide",
        "content": _build_import_guide_markdown(settings or {}),
        "settings": settings or {},
    }

async def _import_create(action: str, payload: dict[str, Any]) -> dict:
    normalized = await _validate_import_chat_id(payload)
    return await memory_service.import_admin(action=action, **normalized)


async def _import_list(limit: int) -> dict:
    listing = await memory_service.import_admin(action="list", limit=limit)
    if not isinstance(listing, dict):
        listing = {"success": False, "items": []}
    settings_payload = await memory_service.import_admin(action="get_settings")
    settings = settings_payload.get("settings") if isinstance(settings_payload.get("settings"), dict) else {}
    listing.setdefault("success", True)
    listing.setdefault("items", [])
    listing["settings"] = settings
    return listing

async def _import_retry(task_id: str, payload: dict[str, Any]) -> dict:
    raw = _unwrap_payload(payload)
    overrides = raw.get("overrides") if isinstance(raw.get("overrides"), dict) else raw
    return await memory_service.import_admin(action="retry_failed", task_id=task_id, overrides=overrides)

async def _tuning_profile() -> dict:
    profile = await memory_service.tuning_admin(action="get_profile")
    if not isinstance(profile, dict):
        profile = {"success": False, "profile": {}}
    if not isinstance(profile.get("settings"), dict):
        settings = await memory_service.tuning_admin(action="get_settings")
        profile["settings"] = settings.get("settings") if isinstance(settings.get("settings"), dict) else {}
    return profile

async def _tuning_apply_best(task_id: str, payload: TuningApplyBestRequest | None = None) -> dict:
    body = payload or TuningApplyBestRequest()
    result = await memory_service.tuning_admin(
        action="apply_best",
        task_id=task_id,
        validate=body.validate_result,
    )
    if not isinstance(result, dict):
        return {"success": False, "error": "invalid_payload", "persisted": False}
    result.setdefault("persisted", False)
    if not bool(result.get("success", False)) or not body.persist:
        return result

    runtime_payload = await memory_service.runtime_admin(action="get_config")
    runtime_config = runtime_payload.get("config") if isinstance(runtime_payload, dict) else None
    if not isinstance(runtime_config, dict):
        result["persisted"] = False
        result["persist_error"] = "runtime_config_unavailable"
        return result

    try:
        persist_payload = await a_memorix_host_service.update_config(runtime_config)
    except Exception as exc:
        logger.warning(f"持久化最佳检索调优配置失败: task_id={task_id}, error={exc}")
        result["persisted"] = False
        result["persist_error"] = f"persist_failed: {exc}"
        return result
    result["persisted"] = bool(isinstance(persist_payload, dict) and persist_payload.get("success", False))
    result["persist_result"] = persist_payload
    return result


async def _tuning_report(task_id: str, fmt: str) -> dict:
    payload_raw = await memory_service.tuning_admin(action="get_report", task_id=task_id, format=fmt)
    payload = payload_raw if isinstance(payload_raw, dict) else {}
    report_raw = payload.get("report")
    report = report_raw if isinstance(report_raw, dict) else {}
    return {
        "success": bool(payload.get("success", False)),
        "format": report.get("format", fmt),
        "content": report.get("content", ""),
        "path": report.get("path", ""),
        "error": payload.get("error", ""),
    }


async def _parse_upload_payload(payload_json: str) -> Dict[str, Any]:
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"payload_json 不是有效 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload_json 必须为对象")
    return await _validate_import_chat_id(payload)


_UPLOAD_STAGE_CHUNK_SIZE = 1024 * 1024
_DEFAULT_MAX_IMPORT_FILES = 200
_DEFAULT_MAX_IMPORT_FILE_BYTES = 20 * 1024 * 1024
_DEFAULT_MAX_IMPORT_TOTAL_BYTES = 256 * 1024 * 1024
_MAX_BUNDLE_UPLOAD_BYTES = 1024 * 1024 * 1024


def _import_upload_limits() -> tuple[int, int, int]:
    """读取导入任务的文件数与单文件/总大小上限。"""
    global_cfg = config_manager.global_config
    if global_cfg is None:
        return _DEFAULT_MAX_IMPORT_FILES, _DEFAULT_MAX_IMPORT_FILE_BYTES, _DEFAULT_MAX_IMPORT_TOTAL_BYTES
    import_cfg = global_cfg.a_memorix.web.import_config
    max_files = max(1, int(import_cfg.max_files_per_task))
    max_file_bytes = max(1, int(import_cfg.max_file_size_mb)) * 1024 * 1024
    return max_files, max_file_bytes, max(_DEFAULT_MAX_IMPORT_TOTAL_BYTES, max_file_bytes)


def _safe_staged_filename(raw_filename: Optional[str], index: int) -> str:
    candidate = Path(raw_filename or f"upload_{index}.txt").name
    if candidate in {"", ".", ".."}:
        return f"upload_{index}.txt"
    return candidate


async def _stage_upload_files(
    files: list[UploadFile],
    *,
    max_files: Optional[int] = None,
    max_file_bytes: Optional[int] = None,
    max_total_bytes: Optional[int] = None,
) -> tuple[Path, list[dict[str, Any]]]:
    if max_files is not None and len(files) > max_files:
        raise HTTPException(status_code=413, detail=f"单次上传文件数超过上限 ({max_files})")

    staging_root = _upload_staging_root()
    staging_dir = staging_root / uuid.uuid4().hex
    await asyncio.to_thread(staging_dir.mkdir, parents=True, exist_ok=True)
    staged_files: list[dict[str, Any]] = []
    total_size = 0
    try:
        for index, upload in enumerate(files):
            filename = _safe_staged_filename(upload.filename, index)
            target = staging_dir / f"{index:03d}_{filename}"
            file_size = 0
            async with await anyio.open_file(target, "wb") as handle:
                while True:
                    chunk = await upload.read(_UPLOAD_STAGE_CHUNK_SIZE)
                    if not chunk:
                        break
                    chunk_size = len(chunk)
                    file_size += chunk_size
                    total_size += chunk_size
                    if max_file_bytes is not None and file_size > max_file_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"文件 {filename} 超过大小上限 ({max_file_bytes // (1024 * 1024)} MiB)",
                        )
                    if max_total_bytes is not None and total_size > max_total_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"上传总大小超过上限 ({max_total_bytes // (1024 * 1024)} MiB)",
                        )
                    await handle.write(chunk)
            staged_files.append(
                {
                    "filename": filename,
                    "staged_path": str(target.resolve()),
                    "size": file_size,
                }
            )
        return staging_dir, staged_files
    except BaseException:
        try:
            await asyncio.shield(asyncio.to_thread(_cleanup_upload_staging, staging_dir))
        except BaseException:
            _cleanup_upload_staging(staging_dir)
        raise
    finally:
        for upload in files:
            await upload.close()


def _cleanup_upload_staging(staging_dir: Path) -> None:
    """清理失败需要留痕，同时保留导入服务已经给出的结果。"""
    try:
        shutil.rmtree(staging_dir)
    except OSError:
        logger.exception(f"清理记忆导入暂存目录失败: {staging_dir}")


def _register_endpoints(
    handler: Callable[..., Any],
    *,
    methods: list[str],
    webui_paths: tuple[str, ...] = (),
    compat_paths: tuple[str, ...] = (),
    response_model: Any = None,
    response_class: Any = None,
    **extra: Any,
) -> None:
    """把同一个端点函数挂到 WebUI 路由和兼容路由的全部别名路径。"""

    method_token = "_".join(method.lower() for method in methods)
    for api_router, paths, scope in (
        (router, webui_paths, "webui"),
        (compat_router, compat_paths, "compat"),
    ):
        for path in paths:
            path_token = path.strip("/").replace("{", "").replace("}", "").replace("/", "_")
            operation_id = f"{scope}_{method_token}_{handler.__name__}_{path_token}"
            kwargs: dict[str, Any] = {
                "methods": list(methods),
                "name": operation_id,
                "operation_id": operation_id,
                **extra,
            }
            if response_model is not None:
                kwargs["response_model"] = response_model
            if response_class is not None:
                kwargs["response_class"] = response_class
            api_router.add_api_route(path, handler, **kwargs)

@router.get("/records/search")
def search_memory_records(
    query: str = Query(""),
    types: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    include_inactive: bool = Query(False),
):
    return _memory_records_search(
        query,
        record_types=types,
        limit=limit,
        include_inactive=include_inactive,
    )

@router.get("/facts")
async def list_memory_facts(
    scope_type: str = Query("person"),
    scope_id: str = Query(..., min_length=1),
    statuses: str = Query("active"),
    limit: int = Query(200, ge=1, le=500),
):
    normalized_statuses = [item.strip() for item in statuses.split(",") if item.strip()]
    return await memory_service.fact_admin(
        action="list",
        scope_type=scope_type,
        scope_id=scope_id,
        statuses=normalized_statuses,
        limit=limit,
    )

@router.post("/facts")
async def create_memory_fact(payload: FactCreateRequest):
    return await memory_service.fact_admin(action='create', **payload.model_dump())

@router.get("/facts/{claim_id}")
async def get_memory_fact(claim_id: str):
    return await memory_service.fact_admin(action="get", claim_id=claim_id)

@router.patch("/facts/{claim_id}")
async def update_memory_fact(claim_id: str, payload: FactUpdateRequest):
    return await _fact_update(claim_id, payload)

@router.post("/facts/{claim_id}/retract")
async def retract_memory_fact(claim_id: str, payload: FactStatusRequest):
    return await memory_service.fact_admin(action='retract', claim_id=claim_id, reason=payload.reason, requested_by=payload.requested_by)

@router.post("/facts/{claim_id}/restore")
async def restore_memory_fact(claim_id: str, payload: FactStatusRequest):
    return await memory_service.fact_admin(action='restore', claim_id=claim_id, reason=payload.reason, requested_by=payload.requested_by)

@router.get("/records/{record_type}/{record_id}")
def get_memory_record_context(
    record_type: str,
    record_id: str,
    limit: int = Query(50, ge=1, le=200),
):
    return _memory_record_context(record_type, record_id, limit)

async def get_memory_graph(limit: int = Query(200, ge=1, le=5000)):
    return await memory_service.graph_admin(action='get_graph', limit=limit)

_register_endpoints(
    get_memory_graph,
    methods=["GET"],
    webui_paths=("/graph",),
    compat_paths=("/graph",),
)

@router.get("/graph/search")
async def search_memory_graph(
    query: str = Query(..., min_length=1),
    limit: int = Query(50, ge=1, le=200),
):
    return await memory_service.graph_admin(action='search', query=query, limit=limit)

@router.get("/graph/node-detail")
async def get_memory_graph_node_detail(
    node_id: str = Query(..., min_length=1),
    relation_limit: int = Query(20, ge=1, le=100),
    paragraph_limit: int = Query(20, ge=1, le=100),
    evidence_node_limit: int = Query(80, ge=12, le=200),
):
    return await _graph_get_node_detail(
        node_id,
        relation_limit=relation_limit,
        paragraph_limit=paragraph_limit,
        evidence_node_limit=evidence_node_limit,
    )

@router.get("/graph/edge-detail")
async def get_memory_graph_edge_detail(
    source: str = Query(..., min_length=1),
    target: str = Query(..., min_length=1),
    paragraph_limit: int = Query(20, ge=1, le=100),
    evidence_node_limit: int = Query(80, ge=12, le=200),
):
    return await _graph_get_edge_detail(
        source,
        target,
        paragraph_limit=paragraph_limit,
        evidence_node_limit=evidence_node_limit,
    )

@router.get("/graph/paragraph-detail")
def get_memory_graph_paragraph_detail(
    paragraph_hash: str = Query(..., min_length=1),
    evidence_node_limit: int = Query(80, ge=12, le=200),
):
    return _graph_get_paragraph_detail(paragraph_hash, evidence_node_limit)

async def create_memory_node(payload: NodeRequest):
    return await memory_service.graph_admin(action='create_node', name=payload.name, reason=payload.reason, updated_by=payload.updated_by)

_register_endpoints(
    create_memory_node,
    methods=["POST"],
    webui_paths=("/graph/node",),
    compat_paths=("/node",),
)

async def delete_memory_node(payload: NodeRequest):
    return await memory_service.graph_admin(action='delete_node', name=payload.name, reason=payload.reason, updated_by=payload.updated_by)

_register_endpoints(
    delete_memory_node,
    methods=["DELETE"],
    webui_paths=("/graph/node",),
    compat_paths=("/node",),
)

async def rename_memory_node(payload: NodeRenameRequest):
    return await memory_service.graph_admin(action='rename_node', old_name=payload.old_name, new_name=payload.new_name, reason=payload.reason, updated_by=payload.updated_by)

_register_endpoints(
    rename_memory_node,
    methods=["POST"],
    webui_paths=("/graph/node/rename",),
    compat_paths=("/node/rename",),
)

async def create_memory_edge(payload: EdgeCreateRequest):
    return await memory_service.graph_admin(action='create_edge', subject=payload.subject, predicate=payload.predicate, object=payload.object, confidence=payload.confidence, reason=payload.reason, updated_by=payload.updated_by)

_register_endpoints(
    create_memory_edge,
    methods=["POST"],
    webui_paths=("/graph/edge",),
    compat_paths=("/edge",),
)

async def delete_memory_edge(payload: EdgeDeleteRequest):
    return await memory_service.graph_admin(action='delete_edge', hash=payload.hash, subject=payload.subject, object=payload.object, reason=payload.reason, updated_by=payload.updated_by)

_register_endpoints(
    delete_memory_edge,
    methods=["DELETE"],
    webui_paths=("/graph/edge",),
    compat_paths=("/edge",),
)

async def update_memory_edge_weight(payload: EdgeWeightRequest):
    return await memory_service.graph_admin(action='update_edge_weight', hash=payload.hash, subject=payload.subject, object=payload.object, weight=payload.weight, reason=payload.reason, updated_by=payload.updated_by)

_register_endpoints(
    update_memory_edge_weight,
    methods=["POST"],
    webui_paths=("/graph/edge/weight",),
    compat_paths=("/edge/weight",),
)

async def list_memory_sources():
    return await _source_list()

_register_endpoints(
    list_memory_sources,
    methods=["GET"],
    webui_paths=("/sources",),
    compat_paths=("/source/list",),
)

async def delete_memory_source(payload: SourceDeleteRequest):
    return await memory_service.source_admin(action='delete', source=payload.source)

_register_endpoints(
    delete_memory_source,
    methods=["POST"],
    webui_paths=("/sources/delete",),
    compat_paths=("/source/delete",),
)

async def batch_delete_memory_sources(payload: SourceBatchDeleteRequest):
    return await memory_service.source_admin(action='batch_delete', sources=payload.sources)

_register_endpoints(
    batch_delete_memory_sources,
    methods=["POST"],
    webui_paths=("/sources/batch-delete",),
    compat_paths=("/source/batch_delete",),
)

async def query_memory_aggregate(
    query: str = Query(""),
    limit: int = Query(20, ge=1, le=200),
    chat_id: str = Query(""),
    person_id: str = Query(""),
    time_start: float | None = Query(None),
    time_end: float | None = Query(None),
):
    return await _query_aggregate(
        query,
        limit=limit,
        chat_id=chat_id,
        person_id=person_id,
        time_start=time_start,
        time_end=time_end,
    )

_register_endpoints(
    query_memory_aggregate,
    methods=["GET"],
    webui_paths=("/query/aggregate",),
    compat_paths=("/query/aggregate",),
)

async def get_memory_timeline(
    chat_id: str = Query(..., min_length=1),
    time_start: float | None = Query(None),
    time_end: float | None = Query(None),
    types: str = Query(""),
    limit: int = Query(100, ge=1, le=500),
):
    return await _memory_timeline(
        chat_id=chat_id,
        time_start=time_start,
        time_end=time_end,
        types=types,
        limit=limit,
    )

_register_endpoints(
    get_memory_timeline,
    methods=["GET"],
    webui_paths=("/timeline",),
    compat_paths=("/timeline",),
    response_model=MemoryTimelineResponse,
)

async def list_memory_episodes(
    query: str = Query(""),
    limit: int = Query(20, ge=1, le=200),
    source: str = Query(""),
    person_id: str = Query(""),
    platform: str = Query(""),
    user_id: str = Query(""),
    time_start: float | None = Query(None),
    time_end: float | None = Query(None),
):
    return await _episode_list(
        query=query,
        limit=limit,
        source=source,
        person_id=person_id,
        platform=platform,
        user_id=user_id,
        time_start=time_start,
        time_end=time_end,
    )

_register_endpoints(
    list_memory_episodes,
    methods=["GET"],
    webui_paths=("/episodes",),
    compat_paths=("/episodes",),
)

async def get_memory_episode_status(limit: int = Query(20, ge=1, le=200)):
    return await memory_service.episode_admin(action='status', limit=limit)

_register_endpoints(
    get_memory_episode_status,
    methods=["GET"],
    webui_paths=("/episodes/status",),
    compat_paths=("/episodes/status",),
)

async def get_memory_episode_migration_backfill():
    return await memory_service.episode_admin(action='discard_migration_backfill', dry_run=True)

_register_endpoints(
    get_memory_episode_migration_backfill,
    methods=["GET"],
    webui_paths=("/episodes/migration-backfill",),
    compat_paths=("/episodes/migration_backfill",),
)

async def discard_memory_episode_migration_backfill():
    return await memory_service.episode_admin(action='discard_migration_backfill', dry_run=False)

_register_endpoints(
    discard_memory_episode_migration_backfill,
    methods=["POST"],
    webui_paths=("/episodes/migration-backfill/discard",),
    compat_paths=("/episodes/migration_backfill/discard",),
)

async def get_memory_episode(episode_id: str):
    return await _episode_get(episode_id)

_register_endpoints(
    get_memory_episode,
    methods=["GET"],
    webui_paths=("/episodes/{episode_id}",),
    compat_paths=("/episodes/{episode_id}",),
)

async def rebuild_memory_episodes(payload: EpisodeRebuildRequest):
    return await memory_service.episode_admin(action='rebuild', source=payload.source, sources=payload.sources, all=payload.all)

_register_endpoints(
    rebuild_memory_episodes,
    methods=["POST"],
    webui_paths=("/episodes/rebuild",),
    compat_paths=("/episodes/rebuild",),
)

async def process_memory_episode_pending(payload: EpisodeProcessPendingRequest):
    return await memory_service.episode_admin(action='process_sources', limit=payload.limit, max_retry=payload.max_retry)

_register_endpoints(
    process_memory_episode_pending,
    methods=["POST"],
    webui_paths=("/episodes/process-pending",),
    compat_paths=("/episodes/process_pending",),
)

async def query_memory_profile(
    person_id: str = Query(""),
    person_keyword: str = Query(""),
    platform: str = Query(""),
    user_id: str = Query(""),
    limit: int = Query(12, ge=1, le=100),
    force_refresh: bool = Query(False),
):
    return await _profile_query(
        person_id=person_id,
        person_keyword=person_keyword,
        platform=platform,
        user_id=user_id,
        limit=limit,
        force_refresh=force_refresh,
    )

_register_endpoints(
    query_memory_profile,
    methods=["GET"],
    webui_paths=("/profiles/query",),
    compat_paths=("/person_profile/query",),
)

async def list_memory_profiles(limit: int = Query(50, ge=1, le=200)):
    return await _profile_list(limit)

_register_endpoints(
    list_memory_profiles,
    methods=["GET"],
    webui_paths=("/profiles",),
    compat_paths=("/person_profile/list",),
)

async def search_memory_profiles(
    person_id: str = Query(""),
    person_keyword: str = Query(""),
    platform: str = Query(""),
    user_id: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
):
    return await _profile_search(
        person_id=person_id,
        person_keyword=person_keyword,
        platform=platform,
        user_id=user_id,
        limit=limit,
    )

_register_endpoints(
    search_memory_profiles,
    methods=["GET"],
    webui_paths=("/profiles/search",),
    compat_paths=("/person_profile/search",),
)

async def set_memory_profile_override(payload: ProfileOverrideRequest):
    return await memory_service.profile_admin(action='set_override', person_id=payload.person_id, override_text=payload.override_text, updated_by=payload.updated_by, source=payload.source)

_register_endpoints(
    set_memory_profile_override,
    methods=["POST"],
    webui_paths=("/profiles/override",),
    compat_paths=("/person_profile/override",),
)

async def delete_memory_profile_override(person_id: str):
    return await memory_service.profile_admin(action='delete_override', person_id=person_id)

_register_endpoints(
    delete_memory_profile_override,
    methods=["DELETE"],
    webui_paths=("/profiles/override/{person_id}",),
    compat_paths=("/person_profile/override/{person_id}",),
)

@router.get("/profiles/{person_id}/aliases")
async def get_memory_profile_aliases(person_id: str):
    return await memory_service.profile_admin(action='get_aliases', person_id=person_id)

@router.put("/profiles/{person_id}/aliases")
async def set_memory_profile_aliases(person_id: str, payload: ProfileAliasesRequest):
    return await memory_service.profile_admin(action='set_aliases', person_id=person_id, aliases=payload.aliases, updated_by=payload.updated_by, source=payload.source)

@router.delete("/profiles/{person_id}/aliases")
async def delete_memory_profile_aliases(person_id: str):
    return await memory_service.profile_admin(action='delete_aliases', person_id=person_id)

@router.get("/profiles/{person_id}/evidence")
async def get_memory_profile_evidence(
    person_id: str,
    limit: int = Query(12, ge=1, le=100),
    force_refresh: bool = Query(False),
):
    return await memory_service.profile_admin(action='evidence', person_id=person_id, limit=limit, force_refresh=force_refresh)

@router.post("/profiles/{person_id}/evidence/correct")
async def correct_memory_profile_evidence(person_id: str, payload: ProfileEvidenceCorrectRequest):
    return await memory_service.profile_admin(action='correct_evidence', person_id=person_id, evidence_type=payload.evidence_type, hash=payload.hash, requested_by=payload.requested_by, reason=payload.reason, refresh=payload.refresh, limit=payload.limit)

@router.get("/feedback-corrections")
async def list_memory_feedback_corrections(
    limit: int = Query(50, ge=1, le=200),
    status: str = Query(""),
    rollback_status: str = Query(""),
    query: str = Query(""),
):
    return await _feedback_list(limit, status, rollback_status, query)

@router.get("/feedback-corrections/{task_id}")
async def get_memory_feedback_correction(task_id: int):
    return await memory_service.feedback_admin(action='get', task_id=task_id)

@router.post("/feedback-corrections/{task_id}/rollback")
async def rollback_memory_feedback_correction(task_id: int, payload: FeedbackRollbackRequest):
    return await memory_service.feedback_admin(action='rollback', task_id=task_id, requested_by=payload.requested_by, reason=payload.reason)

async def save_memory_runtime():
    return await memory_service.runtime_admin(action='save')

_register_endpoints(
    save_memory_runtime,
    methods=["POST"],
    webui_paths=("/runtime/save",),
    compat_paths=("/save",),
)

@router.get("/config/schema")
def get_memory_config_schema():
    return {'success': True, 'schema': a_memorix_host_service.get_config_schema(), 'path': str(a_memorix_host_service.get_config_path())}

@router.get("/config")
def get_memory_config():
    return {'success': True, 'config': a_memorix_host_service.get_config(), 'path': str(a_memorix_host_service.get_config_path())}

@router.put("/config")
async def update_memory_config(payload: MemoryConfigUpdateRequest):
    return await _memory_config_update(payload)

@router.get("/config/raw")
def get_memory_config_raw():
    return _memory_config_get_raw()

@router.put("/config/raw")
async def update_memory_config_raw(payload: MemoryRawConfigUpdateRequest):
    return await _memory_config_update_raw(payload)

async def get_memory_runtime_config():
    return await _runtime_config()

_register_endpoints(
    get_memory_runtime_config,
    methods=["GET"],
    webui_paths=("/runtime/config",),
    compat_paths=("/config",),
)

async def get_memory_runtime_self_check():
    return await memory_service.runtime_admin(action="self_check")

_register_endpoints(
    get_memory_runtime_self_check,
    methods=["GET"],
    webui_paths=("/runtime/self-check",),
    compat_paths=("/runtime/self_check",),
)

async def refresh_memory_runtime_self_check():
    return await memory_service.runtime_admin(action="refresh_self_check")

_register_endpoints(
    refresh_memory_runtime_self_check,
    methods=["POST"],
    webui_paths=("/runtime/self-check/refresh",),
    compat_paths=("/runtime/self_check/refresh",),
)

async def get_memory_runtime_auto_save():
    return await _runtime_auto_save(None)

_register_endpoints(
    get_memory_runtime_auto_save,
    methods=["GET"],
    webui_paths=("/runtime/auto-save",),
    compat_paths=("/config/auto_save",),
)

async def set_memory_runtime_auto_save(payload: AutoSaveRequest):
    return await _runtime_auto_save(payload.enabled)

_register_endpoints(
    set_memory_runtime_auto_save,
    methods=["POST"],
    webui_paths=("/runtime/auto-save",),
    compat_paths=("/config/auto_save",),
)

async def rebuild_memory_runtime_vectors(payload: VectorRebuildRequest):
    return await memory_service.runtime_admin(action='rebuild_all_vectors', timeout_ms=600000, dry_run=payload.dry_run, batch_size=payload.batch_size, include_relations=payload.include_relations)

_register_endpoints(
    rebuild_memory_runtime_vectors,
    methods=["POST"],
    webui_paths=("/runtime/vectors/rebuild",),
    compat_paths=("/runtime/vectors/rebuild",),
)

@router.get("/runtime/vectors/spaces")
async def list_memory_vector_spaces():
    return await memory_service.runtime_admin(action="list_vector_spaces")

@router.delete("/runtime/vectors/spaces/{space_id}")
async def delete_memory_vector_space(space_id: str):
    result = await memory_service.runtime_admin(action="delete_vector_space", space_id=space_id)
    if not result.get("success"):
        error = result.get("error", "删除向量库失败")
        status = 409 if error == "vector_space_in_use" else 404 if error == "vector_space_not_found" else 500
        raise HTTPException(status_code=status, detail=error)
    return result

async def get_memory_recycle_bin(limit: int = Query(50, ge=1, le=200)):
    return await memory_service.get_recycle_bin(limit=limit)

_register_endpoints(
    get_memory_recycle_bin,
    methods=["GET"],
    webui_paths=("/maintenance/recycle-bin",),
    compat_paths=("/memory/recycle_bin",),
)

async def restore_memory_relation(payload: MaintainRequest):
    return (await memory_service.restore_memory(target=payload.target)).to_dict()

_register_endpoints(
    restore_memory_relation,
    methods=["POST"],
    webui_paths=("/maintenance/restore",),
    compat_paths=("/memory/restore",),
)

async def reinforce_memory_relation(payload: MaintainRequest):
    # 使用同一强化实现并保留操作审计，时间线才能区分显式强化与新证据入库。
    return await memory_service.v5_admin(action='reinforce', target=payload.target, updated_by='webui', reason='WebUI 手动强化')

_register_endpoints(
    reinforce_memory_relation,
    methods=["POST"],
    webui_paths=("/maintenance/reinforce",),
    compat_paths=("/memory/reinforce",),
)

async def freeze_memory_relation(payload: MaintainRequest):
    return (await memory_service.freeze_memory(target=payload.target)).to_dict()

_register_endpoints(
    freeze_memory_relation,
    methods=["POST"],
    webui_paths=("/maintenance/freeze",),
    compat_paths=("/memory/freeze",),
)

async def protect_memory_relation(payload: MaintainRequest):
    return (await memory_service.protect_memory(target=payload.target, hours=payload.hours)).to_dict()

_register_endpoints(
    protect_memory_relation,
    methods=["POST"],
    webui_paths=("/maintenance/protect",),
    compat_paths=("/memory/protect",),
)

@router.get("/v5/status")
async def get_memory_v5_status(
    target: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
):
    return await memory_service.v5_admin(action='status', target=target, limit=limit)

@router.get("/v5/recycle-bin")
async def get_memory_v5_recycle_bin(limit: int = Query(50, ge=1, le=200)):
    return await memory_service.v5_admin(action='recycle_bin', limit=limit)

@router.post("/v5/reinforce")
async def reinforce_memory_v5(payload: V5ActionRequest):
    return await _v5_action("reinforce", payload)

@router.post("/v5/weaken")
async def weaken_memory_v5(payload: V5ActionRequest):
    return await _v5_action("weaken", payload)

@router.post("/v5/remember-forever")
async def remember_forever_memory_v5(payload: V5ActionRequest):
    return await _v5_action("remember_forever", payload)

@router.post("/v5/forget")
async def forget_memory_v5(payload: V5ActionRequest):
    return await _v5_action("forget", payload)

@router.post("/v5/restore")
async def restore_memory_v5(payload: V5ActionRequest):
    return await _v5_action("restore", payload)

@router.post("/delete/preview")
async def preview_memory_delete(payload: DeleteActionRequest):
    return await memory_service.delete_admin(action='preview', mode=payload.mode, selector=payload.selector)

@router.post("/delete/execute")
async def execute_memory_delete(payload: DeleteActionRequest):
    return await memory_service.delete_admin(action='execute', mode=payload.mode, selector=payload.selector, reason=payload.reason, requested_by=payload.requested_by)

@router.post("/delete/restore")
async def restore_memory_delete(payload: DeleteRestoreRequest):
    return await memory_service.delete_admin(action='restore', mode=payload.mode, selector=payload.selector, operation_id=payload.operation_id, reason=payload.reason, requested_by=payload.requested_by)

@router.get("/delete/operations")
async def list_memory_delete_operations(
    limit: int = Query(50, ge=1, le=200),
    mode: str = Query(""),
):
    return await memory_service.delete_admin(action='list_operations', limit=limit, mode=mode)

@router.get("/delete/operations/{operation_id}")
async def get_memory_delete_operation(operation_id: str):
    return await memory_service.delete_admin(action='get_operation', operation_id=operation_id)

@router.post("/delete/purge")
async def purge_memory_delete(payload: DeletePurgeRequest):
    return await memory_service.delete_admin(action='purge', grace_hours=payload.grace_hours, limit=payload.limit)

@router.post("/corrections/preview")
async def preview_memory_fuzzy_modify(payload: MemoryCorrectionPreviewRequest):
    return await _memory_correction_preview(payload)


@router.post("/corrections/execute")
async def execute_memory_fuzzy_modify(payload: MemoryCorrectionExecuteRequest):
    return await memory_service.memory_correction_admin(action='execute', plan_id=payload.plan_id, confirmed=payload.confirmed, requested_by=payload.requested_by, reason=payload.reason)


@router.get("/corrections/plans")
async def list_memory_fuzzy_modify_plans(
    limit: int = Query(50, ge=1, le=200),
    status: str = Query(""),
    scope: str = Query(""),
):
    return await memory_service.memory_correction_admin(
        action="list",
        limit=limit,
        status=status,
        scope=scope,
    )


@router.get("/corrections/plans/{plan_id}")
async def get_memory_fuzzy_modify_plan(plan_id: str):
    return await memory_service.memory_correction_admin(action="get", plan_id=plan_id)


@router.post("/corrections/plans/{plan_id}/rollback")
async def rollback_memory_fuzzy_modify_plan(plan_id: str, payload: MemoryCorrectionRollbackRequest):
    return await memory_service.memory_correction_admin(action='rollback', plan_id=plan_id, requested_by=payload.requested_by, reason=payload.reason)

async def get_memory_import_settings():
    return await memory_service.import_admin(action='get_settings')

_register_endpoints(
    get_memory_import_settings,
    methods=["GET"],
    webui_paths=("/import/settings",),
    compat_paths=("/import/settings",),
)

async def get_memory_import_path_aliases():
    return await memory_service.import_admin(action='get_path_aliases')

_register_endpoints(
    get_memory_import_path_aliases,
    methods=["GET"],
    webui_paths=("/import/path-aliases",),
    compat_paths=("/import/path_aliases",),
)

@router.get("/import/chat-targets", response_model=ImportChatTargetsResponse)
def get_memory_import_chat_targets() -> ImportChatTargetsResponse:
    return _load_import_chat_targets()

async def get_memory_import_guide():
    return await _import_guide()

_register_endpoints(
    get_memory_import_guide,
    methods=["GET"],
    webui_paths=("/import/guide",),
    compat_paths=("/import/guide",),
)

async def resolve_memory_import_path(payload: dict[str, Any] = Body(default_factory=dict)):
    return await memory_service.import_admin(action='resolve_path', **_unwrap_payload(payload))

_register_endpoints(
    resolve_memory_import_path,
    methods=["POST"],
    webui_paths=("/import/resolve-path",),
    compat_paths=("/import/resolve_path",),
)

async def create_memory_import_upload(
    files: list[UploadFile] = File(...),
    payload_json: str = Form("{}"),
):
    try:
        payload = await _parse_upload_payload(payload_json)
    except BaseException:
        for upload in files:
            await upload.close()
        raise
    max_files, max_file_bytes, max_total_bytes = _import_upload_limits()
    staging_dir, staged_files = await _stage_upload_files(
        files,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
    )
    try:
        payload["staged_files"] = staged_files
        return await memory_service.import_admin(action="create_upload", **payload)
    finally:
        await asyncio.to_thread(_cleanup_upload_staging, staging_dir)

_register_endpoints(
    create_memory_import_upload,
    methods=["POST"],
    webui_paths=("/import/upload",),
    compat_paths=("/import/upload", "/import/tasks/upload"),
)

async def create_memory_import_paste(payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_create("create_paste", payload)

_register_endpoints(
    create_memory_import_paste,
    methods=["POST"],
    webui_paths=("/import/paste",),
    compat_paths=("/import/paste", "/import/tasks/paste"),
)

async def create_memory_import_raw_scan(payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_create("create_raw_scan", payload)

_register_endpoints(
    create_memory_import_raw_scan,
    methods=["POST"],
    webui_paths=("/import/raw-scan",),
    compat_paths=("/import/raw_scan", "/import/tasks/raw_scan"),
)

async def create_memory_import_lpmm_openie(payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_create("create_lpmm_openie", payload)

_register_endpoints(
    create_memory_import_lpmm_openie,
    methods=["POST"],
    webui_paths=("/import/lpmm-openie",),
    compat_paths=("/import/lpmm_openie", "/import/tasks/lpmm_openie"),
)

async def create_memory_import_lpmm_convert(payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_create("create_lpmm_convert", payload)

_register_endpoints(
    create_memory_import_lpmm_convert,
    methods=["POST"],
    webui_paths=("/import/lpmm-convert",),
    compat_paths=("/import/lpmm_convert", "/import/tasks/lpmm_convert"),
)

async def create_memory_import_temporal_backfill(payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_create("create_temporal_backfill", payload)

_register_endpoints(
    create_memory_import_temporal_backfill,
    methods=["POST"],
    webui_paths=("/import/temporal-backfill",),
    compat_paths=("/import/temporal_backfill", "/import/tasks/temporal_backfill"),
)

async def create_memory_import_maibot_migration(payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_create("create_maibot_migration", payload)

_register_endpoints(
    create_memory_import_maibot_migration,
    methods=["POST"],
    webui_paths=("/import/maibot-migration",),
    compat_paths=("/import/maibot_migration", "/import/tasks/maibot_migration"),
)

async def list_memory_import_tasks(limit: int = Query(50, ge=1, le=200)):
    return await _import_list(limit)

_register_endpoints(
    list_memory_import_tasks,
    methods=["GET"],
    webui_paths=("/import/tasks",),
    compat_paths=("/import/tasks",),
)

async def get_memory_import_task(task_id: str, include_chunks: bool = Query(False)):
    return await memory_service.import_admin(action='get', task_id=task_id, include_chunks=include_chunks)

_register_endpoints(
    get_memory_import_task,
    methods=["GET"],
    webui_paths=("/import/tasks/{task_id}",),
    compat_paths=("/import/tasks/{task_id}",),
)

async def get_memory_import_chunks(
    task_id: str,
    file_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    return await memory_service.import_admin(action='get_chunks', task_id=task_id, file_id=file_id, offset=offset, limit=limit)

_register_endpoints(
    get_memory_import_chunks,
    methods=["GET"],
    webui_paths=("/import/tasks/{task_id}/chunks/{file_id}",),
    compat_paths=("/import/tasks/{task_id}/chunks/{file_id}", "/import/tasks/{task_id}/files/{file_id}/chunks"),
)

async def cancel_memory_import_task(task_id: str):
    return await memory_service.import_admin(action='cancel', task_id=task_id)

_register_endpoints(
    cancel_memory_import_task,
    methods=["POST"],
    webui_paths=("/import/tasks/{task_id}/cancel",),
    compat_paths=("/import/tasks/{task_id}/cancel",),
)

async def retry_memory_import_task(task_id: str, payload: dict[str, Any] = Body(default_factory=dict)):
    return await _import_retry(task_id, payload)

_register_endpoints(
    retry_memory_import_task,
    methods=["POST"],
    webui_paths=("/import/tasks/{task_id}/retry",),
    compat_paths=("/import/tasks/{task_id}/retry", "/import/tasks/{task_id}/retry_failed"),
)

@router.post("/bundles/export")
async def export_memory_bundle(payload: dict[str, Any] = Body(default_factory=dict)):
    return await memory_service.bundle_admin(action="export", timeout_ms=600000, **_unwrap_payload(payload))

@router.post("/bundles/import")
async def import_memory_bundle(
    file: UploadFile = File(...),
    payload_json: str = Form("{}"),
    preview: bool = Form(False),
):
    try:
        payload = await _parse_upload_payload(payload_json)
    except BaseException:
        await file.close()
        raise
    staging_dir, staged_files = await _stage_upload_files(
        [file],
        max_files=1,
        max_file_bytes=_MAX_BUNDLE_UPLOAD_BYTES,
        max_total_bytes=_MAX_BUNDLE_UPLOAD_BYTES,
    )
    try:
        staged_path = str(staged_files[0]["staged_path"])
        if preview:
            return await memory_service.bundle_admin(action="inspect", path=staged_path, timeout_ms=600000)
        return await memory_service.bundle_admin(
            action="import",
            path=staged_path,
            timeout_ms=600000,
            **payload,
        )
    finally:
        await asyncio.to_thread(_cleanup_upload_staging, staging_dir)

@router.get("/bundles")
async def list_memory_bundles(limit: int = Query(50, ge=1, le=200)):
    return await memory_service.bundle_admin(action="list", limit=limit)

@router.get("/bundles/download/{file_name}", response_class=FileResponse)
async def download_memory_bundle(file_name: str) -> FileResponse:
    payload = await memory_service.bundle_admin(action="resolve_file", file_name=Path(file_name).name)
    if not bool(payload.get("success", False)):
        raise HTTPException(status_code=404, detail=str(payload.get("error", "记忆包不存在")))
    path = Path(str(payload.get("path", "") or ""))
    return FileResponse(
        path,
        media_type="application/vnd.a-memorix.bundle+zip",
        filename=path.name,
    )

@router.delete("/bundles/{installation_id}")
async def uninstall_memory_bundle(installation_id: str):
    return await memory_service.bundle_admin(action="uninstall", installation_id=installation_id)

@router.get("/images/status")
async def get_image_memory_status():
    """读取图片索引空间、任务队列和图片语义记录的状态。"""

    return await memory_service.image_memory(action="status")

@router.get("/images")
async def list_image_memories(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    chat_id: str = Query(""),
):
    """列出图片资产；chat_id 非空时按聊天浏览。"""
    return await memory_service.image_memory(
        action="list", limit=limit, offset=offset, chat_id=chat_id
    )

@router.get("/images/chats")
async def list_image_memory_chats():
    """按聊天聚合图片资产数量，供按聊天浏览筛选；名称解析为真实聊天流名。"""
    payload = await memory_service.image_memory(action="list_chats")
    rows = []
    chat_ids: list[str] = []
    for row in payload.get("items") or []:
        chat_id = str(row.get("chat_id") or "").strip()
        if not chat_id:
            continue
        rows.append(row)
        chat_ids.append(chat_id)
    chat_names = await asyncio.to_thread(_resolve_source_chat_names, chat_ids)
    items = [
        {
            "chat_id": chat_id,
            "chat_name": chat_names.get(chat_id) or chat_id,
            "asset_count": int(row.get("asset_count") or 0),
        }
        for row, chat_id in zip(rows, chat_ids, strict=True)
    ]
    return {"success": True, "items": items}

@router.get("/images/{asset_id}")
async def get_image_memory(asset_id: str):
    payload = await memory_service.image_memory(action="get", asset_id=asset_id, chat_ids=None)
    occurrences = payload.get("occurrences") or []
    chat_ids = [
        chat_id
        for occurrence in occurrences
        if (chat_id := str(occurrence.get("chat_id") or "").strip())
    ]
    chat_names = await asyncio.to_thread(_resolve_source_chat_names, chat_ids)
    for occurrence in occurrences:
        chat_id = str(occurrence.get("chat_id") or "").strip()
        if not chat_id:
            occurrence["chat_name"] = "全局记忆"
            continue
        occurrence["chat_name"] = chat_names.get(chat_id) or chat_id
    return payload

@router.get("/image-jobs")
async def list_image_memory_jobs(
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), status: str = "",
):
    return await memory_service.image_memory(action="jobs", limit=limit, offset=offset, status=status)

def _resolve_existing_chat_names(session_ids: list[str]) -> dict[str, str]:
    """按 session_id 批量解析现有聊天流展示名，先查内存缓存再单批查询数据库。"""

    clean_ids = list(dict.fromkeys(str(item or "").strip() for item in session_ids if str(item or "").strip()))
    if not clean_ids:
        return {}
    sessions_by_id: dict[str, Any] = {}
    missing_ids: list[str] = []
    for session_id in clean_ids:
        chat_session = _chat_manager.get_session_by_session_id(session_id)
        if chat_session is not None:
            sessions_by_id[session_id] = chat_session
        else:
            missing_ids.append(session_id)
    if missing_ids:
        with get_db_session(auto_commit=False) as db_session:
            sessions_by_id.update(load_chat_sessions(missing_ids, db_session))
    return {
        session_id: _get_chat_name(chat_session, {})
        for session_id, chat_session in sessions_by_id.items()
    }


@router.get("/image-writeback-jobs")
def list_image_writeback_jobs(
    limit: int = Query(25, ge=1, le=200), offset: int = Query(0, ge=0), status: str = '',
):
    payload = memory_automation_service.image_writeback.list_jobs(status, limit, offset)
    items = payload.get("items") or []
    chat_names = _resolve_existing_chat_names([str(item.get("session_id") or "") for item in items])
    for item in items:
        session_id = str(item.get("session_id") or "").strip()
        item["chat_name"] = chat_names.get(session_id, "来源聊天流已移除")
    return payload

@router.post("/image-writeback-jobs/retry")
def retry_image_writeback_jobs():
    count = memory_automation_service.image_writeback.retry_failed()
    return {'success': True, 'count': count}

@router.post("/image-jobs/retry")
async def retry_failed_image_memory_jobs():
    """重排失败的图片嵌入与描述补偿任务。"""
    result = await memory_service.image_memory(action="retry_failed_jobs")
    if not result.get("success"):
        raise HTTPException(status_code=503, detail=str(result.get("error") or "图片任务重新排队失败"))
    return result

@router.post("/images/{asset_id}/search")
async def search_image_memories(
    asset_id: str, limit: int = Query(8, ge=1, le=100), threshold: float = Query(0.72, ge=-1, le=1),
    chat_id: Optional[str] = None,
):
    if chat_id and (await asyncio.to_thread(_chat_manager.get_existing_session_by_session_id, chat_id)) is None:
        raise HTTPException(status_code=400, detail="聊天流不存在")
    asset = await memory_service.image_memory(action="get", asset_id=asset_id, chat_ids=None)
    if not asset.get("success"):
        raise HTTPException(status_code=404, detail="图片不存在")
    result = await memory_service.image_memory(
        action="search", content_hash=asset["asset"]["content_hash"],
        chat_ids=[chat_id] if chat_id else None, candidate_limit=limit, similarity_threshold=threshold,
    )
    if result.get("success") is False:
        raise HTTPException(status_code=502, detail=str(result.get("error") or "图片检索失败"))
    hits = result.get("hits") or []
    chat_ids = [
        token
        for hit in hits
        for occurrence in hit["occurrences"]
        if (token := str(occurrence["chat_id"] or "").strip())
    ]
    chat_names = await asyncio.to_thread(_resolve_source_chat_names, chat_ids)
    for hit in hits:
        for occurrence in hit["occurrences"]:
            token = str(occurrence["chat_id"] or "").strip()
            occurrence["chat_name"] = (chat_names.get(token) or "全局或来源已移除") if token else "全局或来源已移除"
    return {"success": True, **result}

@router.get("/images/{asset_id}/content", response_class=FileResponse)
def get_image_memory_content(asset_id: str) -> FileResponse:
    """从内容寻址资产库返回已登记图片，不接受客户端提供文件路径。"""

    if a_memorix_host_service._shutting_down:
        raise HTTPException(status_code=503, detail="图片记忆正在关闭或重载")
    kernel = get_runtime_kernel()
    if kernel is None or kernel.image_memory_runtime is None:
        raise HTTPException(status_code=503, detail="图片记忆未启用")
    runtime = kernel.image_memory_runtime
    metadata_store = runtime.metadata_store
    if _is_metadata_store_closed(metadata_store):
        raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库尚未就绪")
    with _metadata_read_lease(metadata_store):
        try:
            asset = metadata_store.get_image_asset(asset_id)
        except Exception as exc:
            if _is_store_closed_error(exc):
                _mark_metadata_store_lease_closed(metadata_store)
                raise HTTPException(status_code=503, detail="长期记忆 metadata 数据库正在关闭或尚未就绪") from exc
            raise
    if asset is None or asset["status"] != "active":
        raise HTTPException(status_code=404, detail="图片不存在")
    try:
        path = runtime.asset_store.path_for_read(str(asset["storage_key"]))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="图片资产文件不存在") from exc
    return FileResponse(path=path, media_type=str(asset["mime_type"]))

@router.post("/images/reindex")
async def reindex_image_memories():
    return await memory_service.image_memory(action="process_jobs", timeout_ms=600000)

def _load_backfill_message_records(
    limit: int, before_id: Optional[int], upper_id: Optional[int],
) -> list[Any]:
    """在工作线程读取回填分页，避免同步 SQLite 占住 WebUI 事件循环。"""

    statement = select(Messages)
    if before_id is not None:
        statement = statement.where(col(Messages.id) < before_id)
    if upper_id is not None:
        statement = statement.where(col(Messages.id) <= upper_id)
    statement = statement.order_by(col(Messages.id).desc()).limit(limit)
    with get_db_session(auto_commit=False) as session:
        return list(session.exec(statement).all())

def _prepare_backfill_page(
    limit: int, before_id: Optional[int], upper_id: Optional[int],
) -> tuple[list[dict[str, Any]], list[int]]:
    """在工作线程完成回填页读取、消息反序列化以及按唯一 session_id 批量解析聊天名。"""

    records = _load_backfill_message_records(limit, before_id, upper_id)
    raw_entries: list[dict[str, Any]] = []
    unique_session_ids: list[str] = []
    seen_session_ids: set[str] = set()

    for record in records:
        try:
            message = SessionMessage.from_db_instance(record)
        except Exception as exc:
            raw_entries.append(
                {"kind": "error", "item": {"record_id": record.id, "category": "missing_source", "error": str(exc)}}
            )
            continue
        components = list(iter_message_image_components(message.raw_message.components))
        if not components:
            continue
        session_id = str(message.session_id)
        if session_id not in seen_session_ids:
            seen_session_ids.add(session_id)
            unique_session_ids.append(session_id)
        for component_path, component in components:
            raw_entries.append(
                {
                    "kind": "component",
                    "record_id": record.id,
                    "session_id": session_id,
                    "message": message,
                    "component_path": component_path,
                    "component": component,
                }
            )

    chat_info_by_session: dict[str, tuple[bool, str]] = {}
    for session_id in unique_session_ids:
        chat_session = _chat_manager.get_existing_session_by_session_id(session_id)
        chat_name = _get_chat_name(chat_session, {}) if chat_session else "来源聊天流无法解析"
        chat_info_by_session[session_id] = (chat_session is not None, chat_name)

    for entry in raw_entries:
        if entry["kind"] == "component":
            has_chat, chat_name = chat_info_by_session[entry["session_id"]]
            entry["has_chat"] = has_chat
            entry["chat_name"] = chat_name

    record_ids = [int(record.id) for record in records if record.id is not None]
    return raw_entries, record_ids


@router.post("/images/backfill")
async def backfill_image_memories(
    limit: int = Query(500, ge=1, le=5000),
    before_id: Optional[int] = Query(None, ge=1),
    upper_id: Optional[int] = Query(None, ge=1),
    preview: bool = Query(False),
):
    """按固定消息上界分页检查，预览不写入，执行时重新校验每张图片。"""

    # 旧消息的 is_picture 标志不一定覆盖嵌套转发，在工作线程内批量反序列化并按唯一 session 解析聊天名。
    prepared_entries, record_ids = await asyncio.to_thread(_prepare_backfill_page, limit, before_id, upper_id)
    kernel = get_runtime_kernel()
    if kernel is None or kernel.image_memory_runtime is None:
        raise HTTPException(status_code=503, detail="图片记忆未启用")
    runtime = kernel.image_memory_runtime
    items = []
    counts: dict[str, int] = {}
    processed_ids = set()
    failed_ids = set()
    for entry in prepared_entries:
        if entry["kind"] == "error":
            item = entry["item"]
            items.append(item)
            category = str(item["category"])
            counts[category] = counts.get(category, 0) + 1
            failed_ids.add(item["record_id"])
            continue

        record_id = entry["record_id"]
        message = entry["message"]
        component_path = entry["component_path"]
        component = entry["component"]
        has_chat = bool(entry["has_chat"])
        item = {
            "record_id": record_id,
            "message_id": message.message_id,
            "component_path": component_path,
            "chat_name": entry["chat_name"],
        }
        category = "ready"
        try:
            if not message.message_id:
                category = "missing_source"
                raise ValueError("缺少来源消息ID")
            if not has_chat:
                category = "missing_chat"
                raise ValueError("无法解析已注册的真实聊天流")
            category = "missing_file"
            await component.load_image_binary()
            if not component.binary_data:
                raise FileNotFoundError("图片缓存不存在或无法读取")
            category = "invalid_image"
            inspected = await asyncio.to_thread(runtime.asset_store.inspect, bytes(component.binary_data))
            if inspected.frame_count > 1:
                raise ValueError("仅支持静态图片")
            category = "ready"
            if not preview:
                category = "write_failed"
                await memory_automation_service.image_writeback.backfill_message(
                    message, component_paths=[component_path],
                )
                category = "processed"
                processed_ids.add(record_id)
        except Exception as exc:
            item["error"] = str(exc)
            failed_ids.add(record_id)
        finally:
            component.binary_data = b""
        item["category"] = category
        items.append(item)
        counts[category] = counts.get(category, 0) + 1
    return {
        "success": not failed_ids,
        "preview": preview,
        "scanned_messages": len(record_ids),
        "processed_messages": len(processed_ids),
        "failed_messages": len(failed_ids),
        "items": items,
        "counts": counts,
        "upper_id": upper_id or (max(record_ids) if record_ids else None),
        "next_before_id": min(record_ids) if len(record_ids) == limit and record_ids else None,
    }

@router.delete("/images/occurrences/{occurrence_id}")
async def delete_image_memory_occurrence(occurrence_id: str):
    return await memory_service.image_memory(action="delete_occurrence", occurrence_id=occurrence_id)

@router.post("/images/observations")
async def save_image_memory_observation(payload: ImageObservationRequest):
    return await memory_service.image_memory(
        action="observe",
        occurrence_id=payload.occurrence_id,
        text=payload.text,
        source_kind="manual",
        confirm_status=payload.confirm_status,
        supersedes_id=payload.supersedes_id,
        evidence={"source": "webui"},
    )

@router.delete("/images/links/{link_id}")
async def delete_image_memory_link(link_id: str):
    return await memory_service.image_memory(action="unlink", link_id=link_id)

async def get_memory_tuning_settings():
    return await memory_service.tuning_admin(action='get_settings')

_register_endpoints(
    get_memory_tuning_settings,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/settings",),
    compat_paths=("/retrieval_tuning/settings",),
)

async def get_memory_tuning_profile():
    return await _tuning_profile()

_register_endpoints(
    get_memory_tuning_profile,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/profile",),
    compat_paths=("/retrieval_tuning/profile",),
)

async def apply_memory_tuning_profile(payload: TuningApplyProfileRequest):
    return await memory_service.tuning_admin(action='apply_profile', profile=payload.profile, reason=payload.reason, validate=payload.validate_result)

_register_endpoints(
    apply_memory_tuning_profile,
    methods=["POST"],
    webui_paths=("/retrieval_tuning/profile/apply",),
    compat_paths=("/retrieval_tuning/profile/apply",),
)

async def rollback_memory_tuning_profile():
    return await memory_service.tuning_admin(action='rollback_profile')

_register_endpoints(
    rollback_memory_tuning_profile,
    methods=["POST"],
    webui_paths=("/retrieval_tuning/profile/rollback",),
    compat_paths=("/retrieval_tuning/profile/rollback",),
)

async def export_memory_tuning_profile():
    return await memory_service.tuning_admin(action='export_profile')

_register_endpoints(
    export_memory_tuning_profile,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/profile/export",),
    compat_paths=("/retrieval_tuning/profile/export", "/retrieval_tuning/profile/export_toml"),
)

async def create_memory_tuning_task(payload: dict[str, Any] = Body(default_factory=dict)):
    return await memory_service.tuning_admin(action='create_task', payload=_unwrap_payload(payload))

_register_endpoints(
    create_memory_tuning_task,
    methods=["POST"],
    webui_paths=("/retrieval_tuning/tasks",),
    compat_paths=("/retrieval_tuning/tasks",),
)

async def list_memory_tuning_tasks(limit: int = Query(50, ge=1, le=200)):
    return await memory_service.tuning_admin(action='list_tasks', limit=limit)

_register_endpoints(
    list_memory_tuning_tasks,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/tasks",),
    compat_paths=("/retrieval_tuning/tasks",),
)

async def get_memory_tuning_task(task_id: str, include_rounds: bool = Query(False)):
    return await memory_service.tuning_admin(action='get_task', task_id=task_id, include_rounds=include_rounds)

_register_endpoints(
    get_memory_tuning_task,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/tasks/{task_id}",),
    compat_paths=("/retrieval_tuning/tasks/{task_id}",),
)

async def get_memory_tuning_rounds(
    task_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    return await memory_service.tuning_admin(action='get_rounds', task_id=task_id, offset=offset, limit=limit)

_register_endpoints(
    get_memory_tuning_rounds,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/tasks/{task_id}/rounds",),
    compat_paths=("/retrieval_tuning/tasks/{task_id}/rounds",),
)

async def cancel_memory_tuning_task(task_id: str):
    return await memory_service.tuning_admin(action='cancel', task_id=task_id)

_register_endpoints(
    cancel_memory_tuning_task,
    methods=["POST"],
    webui_paths=("/retrieval_tuning/tasks/{task_id}/cancel",),
    compat_paths=("/retrieval_tuning/tasks/{task_id}/cancel",),
)

async def apply_best_memory_tuning_profile(
    task_id: str,
    payload: TuningApplyBestRequest = Body(default_factory=TuningApplyBestRequest),
):
    return await _tuning_apply_best(task_id, payload)

_register_endpoints(
    apply_best_memory_tuning_profile,
    methods=["POST"],
    webui_paths=("/retrieval_tuning/tasks/{task_id}/apply-best",),
    compat_paths=("/retrieval_tuning/tasks/{task_id}/apply_best", "/retrieval_tuning/tasks/{task_id}/apply-best"),
)

async def get_memory_tuning_report(task_id: str, format: str = Query("md")):
    return await _tuning_report(task_id, format)

_register_endpoints(
    get_memory_tuning_report,
    methods=["GET"],
    webui_paths=("/retrieval_tuning/tasks/{task_id}/report",),
    compat_paths=("/retrieval_tuning/tasks/{task_id}/report",),
)

