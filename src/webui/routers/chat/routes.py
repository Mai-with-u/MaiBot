"""本地聊天室路由 - WebUI 与麦麦直接对话。"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional, cast

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, delete, func
from sqlmodel import col, select
import asyncio
import json
import tomlkit

from src.chat.heart_flow.heartflow_manager import heartflow_manager
from src.chat.message_receive.chat_manager import chat_manager as core_chat_manager
from src.common.async_work import run_sync_work
from src.common.database.jargon_snapshots import detach_snapshots
from src.common.database.database import get_db_session
from src.common.database.database_model import (
    ChatSession,
    Expression,
    HighFrequencyTerm,
    Jargon,
    JargonEvidenceLink,
    JargonLearningRecord,
    Messages,
    Individual,
    PersonInfo,
    StatisticsMessageHourly,
    ToolRecord,
)
from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.common.utils.utils_config import (
    ChatConfigUtils,
    ExpressionConfigUtils,
    JargonConfigUtils,
)
from src.config.config import BOT_CONFIG_PATH, config_manager, global_config
from src.config.config_utils import recursive_parse_item_to_table
from src.config.official_configs import TalkRuleGroups, TalkRulesItem, get_active_talk_rule_group
from src.core.chat_pause import chat_pause_state
from src.maisaka.scenes.group.scheduling import GroupTurnScheduler
from src.platform_io import (
    AdapterIdentity,
    AdapterPolicyManager,
    DriverKind,
    RouteKey,
    get_adapter_policy_manager,
    get_platform_io_manager,
)
from src.services.chat_migration_gate import chat_migration_gate
from src.webui.utils.toml_utils import save_toml_with_format

from .service import (
    INTERNAL_CHAT_USER_ID,
    INTERNAL_CHAT_PLATFORM,
    chat_history,
    chat_manager,
    get_chat_bot_qq,
)

logger = get_logger("webui.chat")

router = APIRouter(prefix="/api/chat", tags=["LocalChat"])


class TalkFrequencyUpdateRequest(BaseModel):
    """聊天流查看频率编辑请求。"""

    previous_time: Optional[str] = None
    time: str = Field(default="*")
    value: float = Field(ge=0, le=1)
    enabled: Optional[bool] = None
    active_group: Optional[str] = None


class PrivateReplyPauseUpdateRequest(BaseModel):
    """单个私聊暂停设置；null 表示恢复跟随全局。"""

    paused: Optional[bool]


class LearningUpdateRequest(BaseModel):
    """聊天流学习配置编辑请求。"""

    use: bool = True
    learn: bool = True


class ChatPromptUpdateRequest(BaseModel):
    """聊天流专属 Prompt 编辑请求。"""

    prompt: str = Field(default="")


class AdapterPolicyUpdateRequest(BaseModel):
    """聊天流适配器放行策略编辑请求。"""

    adapter_id: str = Field(default="")
    action: str = Field(default="")


class AdapterPolicyDefaultsUpdateRequest(BaseModel):
    """适配器全局默认放行策略编辑请求。"""

    group: Literal["allow", "block"] = Field(default="allow")
    private: Literal["allow", "block"] = Field(default="allow")


class AdapterHostPolicySectionRequest(BaseModel):
    """单类聊天的主程序适配器放行规则。"""

    default_action: Literal["inherit", "allow", "block"] = Field(default="inherit")
    disabled_ids: List[str] = Field(default_factory=list)
    allow_ids: List[str] = Field(default_factory=list)
    deny_ids: List[str] = Field(default_factory=list)


class AdapterHostPolicyGroupRequest(BaseModel):
    """配置域内保存的一组群聊与私聊策略。"""

    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    group: AdapterHostPolicySectionRequest = Field(default_factory=AdapterHostPolicySectionRequest)
    private: AdapterHostPolicySectionRequest = Field(default_factory=AdapterHostPolicySectionRequest)


class AdapterHostPolicyUpdateRequest(BaseModel):
    """按适配器插件编辑主程序放行规则的请求。"""

    group: AdapterHostPolicySectionRequest = Field(default_factory=AdapterHostPolicySectionRequest)
    private: AdapterHostPolicySectionRequest = Field(default_factory=AdapterHostPolicySectionRequest)
    policy_groups: Optional[List[AdapterHostPolicyGroupRequest]] = None
    active_group: Optional[str] = None


class ChatTargetResolveItem(BaseModel):
    """配置目标解析请求项。"""

    platform: str = Field(default="")
    item_id: str = Field(default="")
    rule_type: str = Field(default="group")


class ChatTargetResolveBatchRequest(BaseModel):
    """批量解析配置目标请求。"""

    targets: List[ChatTargetResolveItem] = Field(default_factory=list)


class SessionAdapterStatusRequest(BaseModel):
    """批量查询聊天流适配器放行状态的请求。"""

    session_ids: List[str] = Field(default_factory=list)


def _datetime_to_timestamp(value: Optional[datetime]) -> Optional[float]:
    """将数据库时间转换为前端更易处理的秒级时间戳。"""

    return value.timestamp() if value else None


def _get_chat_type(chat_session: ChatSession) -> str:
    """根据会话记录判断聊天流类型。"""

    return "group" if chat_session.group_id else "private"


def _get_chat_target_id(chat_session: ChatSession) -> str:
    """获取配置规则实际匹配的群号或用户 ID。"""

    return chat_session.group_id or chat_session.user_id or ""


def _get_chat_display_name(chat_session: ChatSession, latest_message: Optional[Any]) -> str:
    """优先展示聊天流实际名称，缺失时再退回到可读的 ID 名称。"""

    if chat_session.group_id:
        # 群聊会话只能使用仍带群聊身份的消息补齐名称，避免发送侧消息缺少群信息时显示成私聊。
        if latest_message and latest_message.group_id:
            group_name = str(latest_message.group_name or "").strip()
            if group_name:
                return group_name
        if chat_session.group_name:
            return chat_session.group_name
        return f"群聊{chat_session.group_id}"

    if latest_message and not latest_message.group_id:
        private_name = str(
            latest_message.user_cardname
            or latest_message.user_nickname
            or (f"用户{latest_message.user_id}" if latest_message.user_id else "")
        ).strip()
        if private_name:
            return f"{private_name}的私聊"

    private_name = chat_session.user_cardname or chat_session.user_nickname or (
        f"用户{chat_session.user_id}" if chat_session.user_id else ""
    )
    return f"{private_name}的私聊" if private_name else chat_session.session_id


def _needs_latest_message_for_display_name(chat_session: ChatSession) -> bool:
    """判断是否需要读取最新消息来补齐聊天流名称。"""

    if chat_session.group_id:
        return not str(chat_session.group_name or "").strip()
    return not str(
        chat_session.user_cardname
        or chat_session.user_nickname
        or (f"用户{chat_session.user_id}" if chat_session.user_id else "")
    ).strip()


def _get_latest_messages_by_session(session_ids: List[str]) -> Dict[str, Any]:
    """批量获取每个聊天流的最新消息。"""

    if not session_ids:
        return {}

    with get_db_session() as session:
        latest_timestamp_subquery = (
            select(
                col(Messages.session_id),
                func.max(col(Messages.timestamp)).label("latest_timestamp"),
            )
            .where(col(Messages.session_id).in_(session_ids))
            .group_by(col(Messages.session_id))
            .subquery()
        )
        statement = (
            cast(Any, select)(
                col(Messages.session_id),
                col(Messages.group_id),
                col(Messages.group_name),
                col(Messages.user_id),
                col(Messages.user_nickname),
                col(Messages.user_cardname),
                col(Messages.timestamp),
            )
            .join(
                latest_timestamp_subquery,
                and_(
                    col(Messages.session_id) == latest_timestamp_subquery.c.session_id,
                    col(Messages.timestamp) == latest_timestamp_subquery.c.latest_timestamp,
                ),
            )
            .order_by(col(Messages.session_id).asc(), col(Messages.id).desc())
        )
        latest_messages: Dict[str, Any] = {}
        for row in session.exec(statement).all():
            session_id = str(row.session_id or "").strip()
            if session_id and session_id not in latest_messages:
                latest_messages[session_id] = SimpleNamespace(
                    session_id=row.session_id,
                    group_id=row.group_id,
                    group_name=row.group_name,
                    user_id=row.user_id,
                    user_nickname=row.user_nickname,
                    user_cardname=row.user_cardname,
                    timestamp=row.timestamp,
                )
        return latest_messages


def _get_message_counts_by_session(session_ids: List[str]) -> Dict[str, int]:
    """批量统计每个聊天流的消息数量。"""

    if not session_ids:
        return {}

    with get_db_session() as session:
        statement = (
            select(col(Messages.session_id), func.count(col(Messages.id)))
            .where(col(Messages.session_id).in_(session_ids))
            .group_by(col(Messages.session_id))
        )
        return {
            str(session_id): int(count)
            for session_id, count in session.exec(statement).all()
            if session_id
        }


def _get_expression_counts_by_session(session_ids: List[str]) -> Dict[str, int]:
    """批量统计每个聊天流的表达数量。"""

    if not session_ids:
        return {}

    with get_db_session() as session:
        statement = (
            select(col(Expression.session_id), func.count(col(Expression.id)))
            .where(col(Expression.session_id).in_(session_ids))
            .group_by(col(Expression.session_id))
        )
        return {
            str(session_id): int(count)
            for session_id, count in session.exec(statement).all()
            if session_id
        }


def _get_jargon_counts_by_session(session_ids: List[str]) -> Dict[str, int]:
    """批量统计每个聊天流关联的黑话数量。"""

    if not session_ids:
        return {}

    with get_db_session(auto_commit=False) as session:
        counts = dict(session.exec(select(Jargon.scope_id, func.count()).where(
            Jargon.scope_kind == "chat", col(Jargon.scope_id).in_(session_ids), col(Jargon.archived).is_(False)
        ).group_by(Jargon.scope_id)).all())
        # 每个快照只统计一次总词数；扣除该聊天已分离（包括已归档）的词。
        for chat, inherited in session.connection().exec_driver_sql("""WITH members AS (
                SELECT * FROM jargon_snapshot_members WHERE chat IN (SELECT value FROM json_each(?))
            ), sizes AS (
                SELECT scope_id,count(*) n FROM jargons WHERE scope_kind='snapshot'
                AND scope_id IN (SELECT snapshot FROM members) GROUP BY scope_id
            ), overrides AS (
                SELECT m.chat,count(*) n FROM jargons j JOIN members m ON m.end_id=(
                    SELECT min(end_id) FROM jargon_snapshot_members WHERE end_id>=-j.id)
                WHERE j.id<0 GROUP BY m.chat
            )
            SELECT m.chat,s.n-coalesce(o.n,0) FROM members m JOIN sizes s ON m.snapshot=s.scope_id
            LEFT JOIN overrides o ON o.chat=m.chat""", (json.dumps(session_ids),)):
            counts[chat] = counts.get(chat, 0) + inherited
        return counts


def _chat_session_to_response(
    chat_session: ChatSession,
    latest_message: Optional[Any],
    message_count: int,
    expression_count: int,
    jargon_count: int,
) -> Dict[str, Any]:
    """将 ChatSession 转换为 WebUI 列表项。"""

    chat_type = _get_chat_type(chat_session)
    return {
        "id": chat_session.id,
        "session_id": chat_session.session_id,
        "display_name": _get_chat_display_name(chat_session, latest_message),
        "chat_type": chat_type,
        "target_id": _get_chat_target_id(chat_session),
        "platform": chat_session.platform,
        "account_id": chat_session.account_id,
        "scope": chat_session.scope,
        "user_id": chat_session.user_id,
        "user_nickname": chat_session.user_nickname,
        "user_cardname": chat_session.user_cardname,
        "group_id": chat_session.group_id,
        "group_name": chat_session.group_name,
        "message_count": message_count,
        "expression_count": expression_count,
        "jargon_count": jargon_count,
        "created_at": _datetime_to_timestamp(chat_session.created_timestamp),
        "last_active_at": _datetime_to_timestamp(chat_session.last_active_timestamp),
        "latest_message": "",
        "latest_message_at": _datetime_to_timestamp(latest_message.timestamp) if latest_message else None,
    }


def _resolve_chat_targets(targets: List[ChatTargetResolveItem]) -> List[Dict[str, Any]]:
    """批量解析配置目标到真实聊天流。"""

    normalized_targets: List[tuple[str, str, str]] = []
    for target in targets:
        platform = str(target.platform or "").strip()
        item_id = str(target.item_id or "").strip()
        rule_type = "private" if str(target.rule_type or "").strip() == "private" else "group"
        normalized_targets.append((platform, item_id, rule_type))

    resolved_by_key: Dict[tuple[str, str, str], ChatSession] = {}
    query_keys = {
        (platform, item_id, rule_type)
        for platform, item_id, rule_type in normalized_targets
        if platform and item_id
    }

    with get_db_session() as session:
        for rule_type, target_attr in (("group", "group_id"), ("private", "user_id")):
            scoped_keys = [(platform, item_id) for platform, item_id, key_rule_type in query_keys if key_rule_type == rule_type]
            if not scoped_keys:
                continue

            platform_values = {platform for platform, _ in scoped_keys}
            item_values = {item_id for _, item_id in scoped_keys}
            statement = (
                select(ChatSession)
                .where(
                    col(ChatSession.platform).in_(platform_values),
                    col(getattr(ChatSession, target_attr)).in_(item_values),
                )
                .order_by(
                    case((col(ChatSession.last_active_timestamp).is_(None), 1), else_=0),
                    col(ChatSession.last_active_timestamp).desc(),
                    col(ChatSession.created_timestamp).desc(),
                )
            )
            for chat_session in session.exec(statement).all():
                platform = str(chat_session.platform or "").strip()
                item_id = str(getattr(chat_session, target_attr) or "").strip()
                key = (platform, item_id, rule_type)
                if key in query_keys and key not in resolved_by_key:
                    resolved_by_key[key] = chat_session

    fallback_session_ids = [
        chat_session.session_id
        for chat_session in resolved_by_key.values()
        if chat_session.session_id and _needs_latest_message_for_display_name(chat_session)
    ]
    latest_messages = _get_latest_messages_by_session(fallback_session_ids)

    results: List[Dict[str, Any]] = []
    for key in normalized_targets:
        chat_session = resolved_by_key.get(key)
        if chat_session is None:
            results.append({"found": False, "session": None})
            continue

        results.append(
            {
                "found": True,
                "session": _chat_session_to_response(
                    chat_session=chat_session,
                    latest_message=latest_messages.get(chat_session.session_id),
                    message_count=0,
                    expression_count=0,
                    jargon_count=0,
                ),
            }
        )

    return results


def _target_config_to_dict(config_item: Any) -> Optional[Dict[str, Any]]:
    """序列化学习配置项，方便前端展示命中的规则来源。"""

    if config_item is None:
        return None

    platform, item_id, rule_type = ChatConfigUtils._target_values(config_item)
    return {
        "platform": platform,
        "item_id": item_id,
        "type": rule_type,
        "use": bool(getattr(config_item, "use", True)),
        "learn": bool(getattr(config_item, "learn", True)),
        "is_default": ChatConfigUtils.is_default_target(config_item),
        "is_platform_default": ChatConfigUtils.is_platform_default_target(config_item),
        "is_wildcard": ChatConfigUtils.is_wildcard_target(config_item),
    }


def _learning_item_to_config_dict(config_item: Any) -> Dict[str, Any]:
    """把学习配置项转换为可保存的普通字典。"""

    platform, item_id, rule_type = ChatConfigUtils._target_values(config_item)
    return {
        "platform": platform,
        "item_id": item_id,
        "type": rule_type or "group",
        "use": bool(getattr(config_item, "use", True) if not isinstance(config_item, dict) else config_item.get("use", True)),
        "learn": bool(
            getattr(config_item, "learn", True) if not isinstance(config_item, dict) else config_item.get("learn", True)
        ),
    }


def _is_same_learning_target(rule: Dict[str, Any], chat_session: ChatSession) -> bool:
    """判断学习规则是否精确作用于当前聊天流。"""

    return (
        str(rule.get("platform") or "").strip() == str(chat_session.platform or "").strip()
        and str(rule.get("item_id") or "").strip() == _get_chat_target_id(chat_session)
        and str(rule.get("type") or rule.get("rule_type") or "").strip() == _get_chat_type(chat_session)
    )


def _format_frequency(value: float) -> str:
    normalized_value = max(0.0, float(value))
    prob = min(1.0, max(0.0, normalized_value)) ** 2
    return f"{normalized_value:.2f}（查看概率 {prob * 100:.1f}%）"


def _talk_rule_to_dict(
    rule: TalkRulesItem, session_id: str, is_group_chat: bool, now_min: int
) -> Optional[Dict[str, Any]]:
    """序列化一条匹配当前聊天流的查看频率规则。"""

    target_priority = ChatConfigUtils._talk_rule_target_priority(rule, session_id, is_group_chat)
    if target_priority is None:
        return None

    platform, item_id, rule_type = ChatConfigUtils._target_values(rule)
    rule_time = ChatConfigUtils._get_rule_time(rule)
    time_priority = ChatConfigUtils._talk_rule_time_priority(rule_time, now_min)
    value = ChatConfigUtils._get_rule_value(rule)
    return {
        "platform": platform,
        "item_id": item_id,
        "type": rule_type,
        "time": rule_time,
        "value": value,
        "enabled": rule.enabled,
        "value_label": _format_frequency(value),
        "target_priority": target_priority,
        "time_priority": time_priority,
        "time_active": time_priority is not None,
        "is_effective": False,
        "is_default_target": not platform and not item_id,
    }


def _get_talk_rule_details(chat_session: ChatSession) -> Dict[str, Any]:
    """获取聊天流查看频率默认值、生效值与匹配规则。"""

    session_id = chat_session.session_id
    is_group_chat = _get_chat_type(chat_session) == "group"
    if not is_group_chat:
        value = ChatConfigUtils.get_talk_value(session_id, is_group_chat=False)
        label = "已暂停" if value == 0 else "正常回复"
        return {
            "base_value": value,
            "base_value_label": label,
            "effective_value": value,
            "effective_value_label": label,
            "current_time": datetime.now().strftime("%H:%M"),
            "active_group": None,
            "matched_rules": [],
        }
    reply_timing_config = global_config.chat.reply_timing
    active_group = get_active_talk_rule_group(reply_timing_config.talk_rule_groups)
    base_value = float(reply_timing_config.talk_value)
    effective_value = float(ChatConfigUtils.get_talk_value(session_id, is_group_chat=is_group_chat))
    local_time = datetime.now().strftime("%H:%M")
    current_time = datetime.now().time()
    now_min = current_time.hour * 60 + current_time.minute
    rules = [
        rule_detail
        for rule in active_group.rules
        if (rule_detail := _talk_rule_to_dict(rule, session_id, is_group_chat, now_min)) is not None
    ]
    selected_index: Optional[int] = None
    selected_priority = (0, 0)
    for index, rule in enumerate(rules):
        time_priority = rule["time_priority"]
        if not rule["enabled"] or time_priority is None:
            continue
        priority = (rule["target_priority"], time_priority)
        if priority <= selected_priority:
            continue
        selected_priority = priority
        selected_index = index

    if selected_index is not None:
        rules[selected_index]["is_effective"] = True

    sorted_rules = sorted(
        rules,
        key=lambda rule: (
            1 if rule["is_effective"] else 0,
            rule["target_priority"],
            rule["time_priority"] or 0,
        ),
        reverse=True,
    )

    return {
        "base_value": base_value,
        "base_value_label": _format_frequency(base_value),
        "effective_value": effective_value,
        "effective_value_label": _format_frequency(effective_value),
        "current_time": local_time,
        "active_group": active_group.name,
        "matched_rules": sorted_rules,
    }


def _get_private_reply_details(chat_session: ChatSession) -> Optional[Dict[str, Any]]:
    """私聊只展示暂停开关和覆盖来源，不读取旧频率。"""
    if _get_chat_type(chat_session) != "private":
        return None
    rule = ChatConfigUtils.find_private_reply_pause_rule(chat_session.session_id)
    return {
        "paused": ChatConfigUtils.is_private_reply_paused(chat_session.session_id),
        "global_paused": global_config.chat.reply_timing.private_reply_paused,
        "has_override": rule is not None,
    }


def _get_settings_chat_session(session_id: str) -> ChatSession:
    """在线程池中读取设置目标，始终使用数据库里的真实聊天流。"""
    normalized_session_id = session_id.strip()
    if not normalized_session_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 session_id")
    with get_db_session() as session:
        chat_session = session.exec(
            select(ChatSession).where(col(ChatSession.session_id) == normalized_session_id)
        ).first()
    if chat_session is None:
        raise HTTPException(status_code=404, detail=f"聊天流不存在: {normalized_session_id}")
    return chat_session


def _write_private_reply_pause(chat_session: ChatSession, paused: Optional[bool]) -> None:
    """更新精确私聊覆盖；删除覆盖后由全局开关决定。"""
    if _get_chat_type(chat_session) != "private":
        raise HTTPException(status_code=400, detail="暂停私聊回复只适用于私聊")
    platform = chat_session.platform
    item_id = _get_chat_target_id(chat_session)
    if not platform or not item_id:
        raise HTTPException(status_code=400, detail="私聊缺少平台或用户 ID")
    if not BOT_CONFIG_PATH.exists():
        raise HTTPException(status_code=404, detail="配置文件不存在")
    with BOT_CONFIG_PATH.open("r", encoding="utf-8") as config_file:
        config_data = tomlkit.load(config_file)
    reply_timing = _get_config_table(_get_config_table(config_data, "chat"), "reply_timing")
    rules = [
        rule
        for rule in reply_timing.get("private_reply_pause_rules", [])
        if not (rule["platform"] == platform and rule["item_id"] == item_id)
    ]
    if paused is not None:
        rules.append({"platform": platform, "item_id": item_id, "paused": paused})
    reply_timing["private_reply_pause_rules"] = rules
    save_toml_with_format(config_data, str(BOT_CONFIG_PATH))


def _chat_prompt_item_values(chat_prompt_item: Any) -> Optional[Dict[str, Any]]:
    """解析一条聊天 Prompt 配置，兼容旧字符串格式。"""

    if hasattr(chat_prompt_item, "platform"):
        platform = str(chat_prompt_item.platform or "").strip()
        item_id = str(chat_prompt_item.item_id or "").strip()
        rule_type = str(chat_prompt_item.rule_type or "").strip()
        prompt = str(chat_prompt_item.prompt or "").strip()
    elif isinstance(chat_prompt_item, dict):
        platform = str(chat_prompt_item.get("platform") or "").strip()
        item_id = str(chat_prompt_item.get("item_id") or "").strip()
        rule_type = str(chat_prompt_item.get("rule_type") or chat_prompt_item.get("type") or "").strip()
        prompt = str(chat_prompt_item.get("prompt") or "").strip()
    elif isinstance(chat_prompt_item, str):
        parts = chat_prompt_item.split(":", 3)
        if len(parts) != 4:
            return None
        platform, item_id, rule_type, prompt = [part.strip() for part in parts]
    else:
        return None

    if not platform or not item_id or not prompt or rule_type not in {"group", "private"}:
        return None
    return {
        "platform": platform,
        "item_id": item_id,
        "rule_type": rule_type,
        "prompt": prompt,
    }


def _chat_prompt_to_config_dict(chat_prompt_item: Any) -> Optional[Dict[str, Any]]:
    """把聊天 Prompt 配置转换为可保存的普通字典。"""

    values = _chat_prompt_item_values(chat_prompt_item)
    if values is None:
        return None
    return {
        "platform": values["platform"],
        "item_id": values["item_id"],
        "rule_type": values["rule_type"],
        "prompt": values["prompt"],
    }


def _is_same_prompt_target(prompt_item: Dict[str, Any], chat_session: ChatSession) -> bool:
    """判断 Prompt 配置是否精确作用于当前聊天流。"""

    return (
        str(prompt_item.get("platform") or "").strip() == str(chat_session.platform or "").strip()
        and str(prompt_item.get("item_id") or "").strip() == _get_chat_target_id(chat_session)
        and str(prompt_item.get("rule_type") or "").strip() == _get_chat_type(chat_session)
    )


def _get_chat_prompt_details(chat_session: ChatSession) -> Dict[str, Any]:
    """获取当前聊天流实际使用的基础 Prompt 与额外聊天流 Prompt。"""

    is_group_chat = _get_chat_type(chat_session) == "group"
    reply_style_config = global_config.chat.reply_style
    base_prompt_type = "group" if is_group_chat else "private"
    base_prompt_title = "群聊提示词" if is_group_chat else "私聊提示词"
    base_prompt = reply_style_config.group_chat_prompt if is_group_chat else reply_style_config.private_chat_prompts
    chat_prompts = []
    for index, chat_prompt_item in enumerate(reply_style_config.chat_prompts):
        prompt_config = _chat_prompt_item_values(chat_prompt_item)
        if prompt_config is None:
            continue
        if not _is_same_prompt_target(prompt_config, chat_session):
            continue
        chat_prompts.append(
            {
                "index": index,
                "platform": prompt_config["platform"],
                "item_id": prompt_config["item_id"],
                "rule_type": prompt_config["rule_type"],
                "prompt": prompt_config["prompt"],
            }
        )
    return {
        "base_prompt_type": base_prompt_type,
        "base_prompt_title": base_prompt_title,
        "base_prompt": base_prompt,
        "chat_prompts": chat_prompts,
    }


def _normalize_talk_rule_time(rule_time: Optional[str]) -> str:
    """校验并规范化查看频率规则时间。"""

    normalized_time = str(rule_time or "").strip()
    if normalized_time in {"", "*"}:
        return normalized_time
    if ChatConfigUtils.parse_range(normalized_time) is None:
        raise HTTPException(status_code=400, detail="时间段格式应为 HH:MM-HH:MM、* 或留空")
    return normalized_time


def _is_same_talk_rule_target(rule: TalkRulesItem, chat_session: ChatSession) -> bool:
    """判断规则是否精确作用于当前聊天流。"""

    return (
        rule.platform.strip() == chat_session.platform.strip()
        and rule.item_id.strip() == _get_chat_target_id(chat_session)
        and rule.rule_type == _get_chat_type(chat_session)
    )


def _read_talk_rule_groups(reply_timing: Any, expected_group: Optional[str]) -> TalkRuleGroups:
    groups = TalkRuleGroups.model_validate(reply_timing.unwrap().get("talk_rule_groups", {}))
    if expected_group is not None and expected_group != groups.active_group:
        raise HTTPException(status_code=409, detail="当前查看频率规则组已切换，请刷新后重试")
    return groups


async def _save_chat_talk_frequency_rule(
    chat_session: ChatSession,
    request: TalkFrequencyUpdateRequest,
) -> None:
    """写入当前聊天流的精确查看频率规则，并热重载配置。"""

    await asyncio.to_thread(_write_chat_talk_frequency_rule, chat_session, request)
    if not await run_on_main_loop(config_manager.reload_config(changed_scopes=["bot"], changed_sections=["chat.reply_timing"])):
        raise HTTPException(status_code=500, detail="配置已写入，但热重载失败")


def _write_chat_talk_frequency_rule(chat_session: ChatSession, request: TalkFrequencyUpdateRequest) -> None:
    """在线程池中保存群聊频率，拒绝继续创建已停用的私聊频率规则。"""
    if _get_chat_type(chat_session) != "group":
        raise HTTPException(status_code=400, detail="私聊不再使用查看频率，请使用暂停回复开关")
    config_path = BOT_CONFIG_PATH
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="配置文件不存在")

    normalized_time = _normalize_talk_rule_time(request.time)
    previous_time = (
        _normalize_talk_rule_time(request.previous_time)
        if request.previous_time is not None
        else None
    )
    platform = chat_session.platform.strip()
    item_id = _get_chat_target_id(chat_session)
    if not platform or not item_id:
        raise HTTPException(status_code=400, detail="聊天流缺少平台或目标 ID，无法保存规则")

    with config_path.open("r", encoding="utf-8") as config_file:
        config_data = tomlkit.load(config_file)

    reply_timing_config = _get_config_table(_get_config_table(config_data, "chat"), "reply_timing")
    groups = _read_talk_rule_groups(reply_timing_config, request.active_group)
    rules = get_active_talk_rule_group(groups).rules
    replace_index: Optional[int] = None
    fallback_index: Optional[int] = None
    for index, rule in enumerate(rules):
        if not _is_same_talk_rule_target(rule, chat_session):
            continue
        if rule.time.strip() == normalized_time:
            replace_index = index
            break
        if previous_time is not None and rule.time.strip() == previous_time:
            fallback_index = index

    target_index = replace_index if replace_index is not None else fallback_index
    enabled = request.enabled
    if enabled is None:
        enabled = target_index is None or rules[target_index].enabled
    next_rule = TalkRulesItem(platform=platform, item_id=item_id, time=normalized_time, value=request.value, enabled=enabled)
    if target_index is None:
        rules.append(next_rule)
    else:
        rules[target_index] = next_rule

    reply_timing_config["talk_rule_groups"] = recursive_parse_item_to_table(groups)
    save_toml_with_format(config_data, str(config_path))


async def _delete_chat_talk_frequency_rule(
    chat_session: ChatSession, rule_time: Optional[str], active_group: Optional[str]
) -> None:
    """删除当前聊天流的一条精确查看频率规则，并热重载配置。"""

    await asyncio.to_thread(_remove_chat_talk_frequency_rule, chat_session, rule_time, active_group)
    if not await run_on_main_loop(config_manager.reload_config(changed_scopes=["bot"], changed_sections=["chat.reply_timing"])):
        raise HTTPException(status_code=500, detail="配置已写入，但热重载失败")


def _remove_chat_talk_frequency_rule(
    chat_session: ChatSession, rule_time: Optional[str], active_group: Optional[str]
) -> None:
    """在线程池中删除群聊频率规则。"""
    if _get_chat_type(chat_session) != "group":
        raise HTTPException(status_code=400, detail="私聊不再使用查看频率，请使用暂停回复开关")
    config_path = BOT_CONFIG_PATH
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="配置文件不存在")

    normalized_time = _normalize_talk_rule_time(rule_time)
    with config_path.open("r", encoding="utf-8") as config_file:
        config_data = tomlkit.load(config_file)

    reply_timing_config = _get_config_table(_get_config_table(config_data, "chat"), "reply_timing")
    groups = _read_talk_rule_groups(reply_timing_config, active_group)
    group = get_active_talk_rule_group(groups)
    next_rules = [
        rule
        for rule in group.rules
        if not (_is_same_talk_rule_target(rule, chat_session) and rule.time.strip() == normalized_time)
    ]
    if len(next_rules) == len(group.rules):
        raise HTTPException(status_code=404, detail="未找到可删除的当前聊天流查看频率规则")

    group.rules = next_rules
    reply_timing_config["talk_rule_groups"] = recursive_parse_item_to_table(groups)
    save_toml_with_format(config_data, str(config_path))


def _get_config_table(config_data: Any, section_name: str) -> Any:
    """读取配置节，缺失时给出清晰错误。"""

    config_section = config_data.get(section_name)
    if not isinstance(config_section, dict):
        raise HTTPException(status_code=400, detail=f"配置文件缺少 [{section_name}] 配置节")
    return config_section


def _write_chat_learning_rule(chat_session: ChatSession, kind: str, request: LearningUpdateRequest) -> str:
    """在线程池中写入当前聊天流的精确学习规则，返回需要热重载的配置节名。"""

    learning_config_map = {
        "expression": ("expression", "learning_list"),
        "jargon": ("jargon", "learning_list"),
    }
    config_target = learning_config_map.get(kind)
    if config_target is None:
        raise HTTPException(status_code=400, detail="未知学习类型")

    config_path = BOT_CONFIG_PATH
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="配置文件不存在")

    next_rule = {
        "platform": str(chat_session.platform or "").strip(),
        "item_id": _get_chat_target_id(chat_session),
        "type": _get_chat_type(chat_session),
        "use": bool(request.use),
        "learn": bool(request.learn),
    }
    if not next_rule["platform"] or not next_rule["item_id"]:
        raise HTTPException(status_code=400, detail="聊天流缺少平台或目标 ID，无法保存学习规则")

    with config_path.open("r", encoding="utf-8") as config_file:
        config_data = tomlkit.load(config_file)

    section_name, field_name = config_target
    config_section = _get_config_table(config_data, section_name)
    raw_rules = config_section.get(field_name)
    rules = (
        [_learning_item_to_config_dict(rule) for rule in raw_rules]
        if raw_rules is not None and not isinstance(raw_rules, (str, bytes, dict))
        else []
    )
    replace_index: Optional[int] = None
    for index, rule in enumerate(rules):
        if _is_same_learning_target(rule, chat_session):
            replace_index = index
            break

    if replace_index is None:
        rules.append(next_rule)
    else:
        rules[replace_index] = next_rule

    config_section[field_name] = rules
    save_toml_with_format(config_data, str(config_path))
    return section_name


async def _save_chat_learning_rule(chat_session: ChatSession, kind: str, request: LearningUpdateRequest) -> None:
    """写入当前聊天流的精确学习规则，并热重载配置。"""

    section_name = await asyncio.to_thread(_write_chat_learning_rule, chat_session, kind, request)
    if not await run_on_main_loop(config_manager.reload_config(changed_scopes=["bot"], changed_sections=[section_name])):
        raise HTTPException(status_code=500, detail="配置已写入，但热重载失败")


def _write_chat_prompt_rule(
    chat_session: ChatSession,
    prompt_index: Optional[int],
    request: ChatPromptUpdateRequest,
) -> None:
    """在线程池中新增或更新当前聊天流的一条专属 Prompt。"""

    config_path = BOT_CONFIG_PATH
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="配置文件不存在")

    prompt = request.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt 不能为空")

    next_prompt = {
        "platform": str(chat_session.platform or "").strip(),
        "item_id": _get_chat_target_id(chat_session),
        "rule_type": _get_chat_type(chat_session),
        "prompt": prompt,
    }
    if not next_prompt["platform"] or not next_prompt["item_id"]:
        raise HTTPException(status_code=400, detail="聊天流缺少平台或目标 ID，无法保存 Prompt")

    with config_path.open("r", encoding="utf-8") as config_file:
        config_data = tomlkit.load(config_file)

    chat_config = _get_config_table(config_data, "chat")
    reply_style_config = chat_config.get("reply_style")
    if not isinstance(reply_style_config, dict):
        raise HTTPException(status_code=400, detail="配置文件缺少 [chat.reply_style] 配置节")

    raw_prompts = reply_style_config.get("chat_prompts")
    prompts = (
        [
            prompt_config
            for item in raw_prompts
            if (prompt_config := _chat_prompt_to_config_dict(item)) is not None
        ]
        if raw_prompts is not None and not isinstance(raw_prompts, (str, bytes, dict))
        else []
    )

    if prompt_index is None:
        prompts.append(next_prompt)
    elif 0 <= prompt_index < len(prompts) and _is_same_prompt_target(prompts[prompt_index], chat_session):
        prompts[prompt_index] = next_prompt
    else:
        raise HTTPException(status_code=404, detail="未找到可修改的当前聊天流 Prompt")

    reply_style_config["chat_prompts"] = prompts
    save_toml_with_format(config_data, str(config_path))


async def _save_chat_prompt_rule(
    chat_session: ChatSession,
    prompt_index: Optional[int],
    request: ChatPromptUpdateRequest,
) -> None:
    """新增或更新当前聊天流的一条专属 Prompt，并热重载配置。"""

    await asyncio.to_thread(_write_chat_prompt_rule, chat_session, prompt_index, request)
    if not await run_on_main_loop(config_manager.reload_config(changed_scopes=["bot"], changed_sections=["chat.reply_style"])):
        raise HTTPException(status_code=500, detail="配置已写入，但热重载失败")


def _remove_chat_prompt_rule(chat_session: ChatSession, prompt_index: int) -> None:
    """在线程池中删除当前聊天流的一条专属 Prompt。"""

    config_path = BOT_CONFIG_PATH
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="配置文件不存在")

    with config_path.open("r", encoding="utf-8") as config_file:
        config_data = tomlkit.load(config_file)

    chat_config = _get_config_table(config_data, "chat")
    reply_style_config = chat_config.get("reply_style")
    if not isinstance(reply_style_config, dict):
        raise HTTPException(status_code=400, detail="配置文件缺少 [chat.reply_style] 配置节")

    raw_prompts = reply_style_config.get("chat_prompts")
    prompts = (
        [
            prompt_config
            for item in raw_prompts
            if (prompt_config := _chat_prompt_to_config_dict(item)) is not None
        ]
        if raw_prompts is not None and not isinstance(raw_prompts, (str, bytes, dict))
        else []
    )
    if not (0 <= prompt_index < len(prompts)) or not _is_same_prompt_target(prompts[prompt_index], chat_session):
        raise HTTPException(status_code=404, detail="未找到可删除的当前聊天流 Prompt")

    del prompts[prompt_index]
    reply_style_config["chat_prompts"] = prompts
    save_toml_with_format(config_data, str(config_path))


async def _delete_chat_prompt_rule(chat_session: ChatSession, prompt_index: int) -> None:
    """删除当前聊天流的一条专属 Prompt，并热重载配置。"""

    await asyncio.to_thread(_remove_chat_prompt_rule, chat_session, prompt_index)
    if not await run_on_main_loop(config_manager.reload_config(changed_scopes=["bot"], changed_sections=["chat.reply_style"])):
        raise HTTPException(status_code=500, detail="配置已写入，但热重载失败")


def _chat_session_detail_to_response(chat_session: ChatSession) -> Dict[str, Any]:
    """构建单个聊天流的详情响应。"""

    session_id = chat_session.session_id
    # 确保配置匹配工具能基于真实聊天流元数据判断通配与定向规则。
    core_chat_manager.get_existing_session_by_session_id(session_id)

    expression_use, expression_learn = ExpressionConfigUtils.get_expression_config_for_chat(session_id)
    jargon_use, jargon_learn = JargonConfigUtils.get_jargon_config_for_chat(session_id)
    return {
        "session_id": session_id,
        "display_name": _get_chat_display_name(chat_session, None),
        "chat_type": _get_chat_type(chat_session),
        "platform": chat_session.platform,
        "target_id": _get_chat_target_id(chat_session),
        "group_id": chat_session.group_id,
        "user_id": chat_session.user_id,
        "expression": {
            "use": expression_use,
            "learn": expression_learn,
            "matched_rule": _target_config_to_dict(ExpressionConfigUtils._find_expression_config_item(session_id)),
        },
        "jargon": {
            "use": jargon_use,
            "learn": jargon_learn,
            "matched_rule": _target_config_to_dict(JargonConfigUtils._find_jargon_config_item(session_id)),
        },
        "talk_frequency": _get_talk_rule_details(chat_session),
        "private_reply": _get_private_reply_details(chat_session),
        "prompts": _get_chat_prompt_details(chat_session),
        "adapters": _get_adapter_policy_details(chat_session),
    }


def _get_adapter_policy_details(chat_session: ChatSession) -> List[Dict[str, Any]]:
    """返回当前聊天流在同平台适配器插件中的路由与放行状态。"""

    platform = str(chat_session.platform or "").strip()
    target_id = _get_chat_target_id(chat_session)
    chat_type = _get_chat_type(chat_session)
    if not platform or not target_id:
        return []

    try:
        chat_route_key = RouteKey(
            platform=platform,
            account_id=str(chat_session.account_id or "").strip() or None,
            scope=str(chat_session.scope or "").strip() or None,
        )
    except ValueError:
        return []

    platform_io_manager = get_platform_io_manager()
    policy_manager = get_adapter_policy_manager()
    adapter_details: List[Dict[str, Any]] = []
    for driver in platform_io_manager.driver_registry.list(kind=DriverKind.PLUGIN, platform=chat_route_key.platform):
        descriptor = driver.descriptor
        metadata = descriptor.metadata if isinstance(descriptor.metadata, dict) else {}
        if str(metadata.get("plugin_type") or "").strip().lower() != "adapter":
            continue

        identity = _get_driver_adapter_identity(driver)
        policy_result = policy_manager.evaluate(
            identity,
            chat_type=chat_type,
            target_id=target_id,
        )
        send_bound = platform_io_manager.send_route_table.has_binding_for_driver(chat_route_key, descriptor.driver_id)
        receive_bound = platform_io_manager.receive_route_table.has_binding_for_driver(
            chat_route_key,
            descriptor.driver_id,
        )
        adapter_details.append(
            {
                "adapter_id": descriptor.driver_id,
                "plugin_id": descriptor.plugin_id or "",
                "gateway_name": identity.gateway_name,
                "platform": descriptor.platform,
                "account_id": descriptor.account_id,
                "scope": descriptor.scope,
                "protocol": metadata.get("protocol") or "",
                "route_type": metadata.get("route_type") or "",
                "send_bound": send_bound,
                "receive_bound": receive_bound,
                "routed": send_bound or receive_bound,
                "policy": policy_result.to_dict(),
            }
        )

    return sorted(adapter_details, key=lambda item: (not item["routed"], item["plugin_id"], item["gateway_name"]))


def _summarize_session_adapter_allowance(chat_session: ChatSession) -> Dict[str, Any]:
    """汇总单个聊天流是否被适配器放行，供聊天页侧边栏分组展示。"""

    platform = str(chat_session.platform or "").strip().lower()
    # 只统计同平台适配器，避免其它平台的默认放行结果把阻止结果掩盖掉
    platform_adapters = [
        adapter
        for adapter in _get_adapter_policy_details(chat_session)
        if str(adapter.get("platform") or "").strip().lower() == platform
    ]
    # 正在承载当前聊天流的适配器优先，没有接入记录时退回同平台的全部适配器
    candidates = [adapter for adapter in platform_adapters if adapter.get("routed")] or platform_adapters
    if not candidates:
        # 没有运行中的适配器插件时无法判断放行结果，按主程序默认放行处理
        return {"allowed": True, "reason": "adapter_unavailable"}

    blocking_policy = next(
        (adapter["policy"] for adapter in candidates if not adapter["policy"]["allowed"]),
        None,
    )
    return {
        # 只要还有适配器放行，这个聊天流的消息就仍会被处理
        "allowed": blocking_policy is None,
        "reason": blocking_policy["reason"] if blocking_policy else "",
    }


def _get_driver_adapter_identity(driver: Any) -> AdapterIdentity:
    """根据运行中的插件驱动描述构造适配器策略身份。"""

    descriptor = driver.descriptor
    metadata = descriptor.metadata if isinstance(descriptor.metadata, dict) else {}
    return AdapterIdentity(
        adapter_id=descriptor.driver_id,
        plugin_id=descriptor.plugin_id or "",
        gateway_name=str(metadata.get("gateway_name") or "").strip(),
        platform=descriptor.platform,
        account_id=descriptor.account_id,
        scope=descriptor.scope,
    )


def _get_running_adapter_identity(adapter_id: str) -> AdapterIdentity:
    """按 driver_id 查找运行中的适配器插件。"""

    normalized_adapter_id = str(adapter_id or "").strip()
    if not normalized_adapter_id:
        raise HTTPException(status_code=400, detail="缺少适配器 ID")

    driver = get_platform_io_manager().driver_registry.get(normalized_adapter_id)
    if driver is None:
        raise HTTPException(status_code=404, detail="适配器当前未运行，无法修改策略")

    metadata = driver.descriptor.metadata if isinstance(driver.descriptor.metadata, dict) else {}
    if str(metadata.get("plugin_type") or "").strip().lower() != "adapter":
        raise HTTPException(status_code=400, detail="目标驱动不是适配器插件")
    return _get_driver_adapter_identity(driver)


def _save_adapter_policy_rule(chat_session: ChatSession, request: AdapterPolicyUpdateRequest) -> None:
    """写入当前聊天流在指定适配器上的显式放行策略。"""

    target_id = _get_chat_target_id(chat_session)
    if not target_id:
        raise HTTPException(status_code=400, detail="聊天流缺少目标 ID，无法保存适配器策略")

    identity = _get_running_adapter_identity(request.adapter_id)
    if identity.platform != chat_session.platform.strip().lower():
        raise HTTPException(status_code=400, detail="适配器与聊天流的平台不匹配，无法保存策略")

    try:
        get_adapter_policy_manager().set_chat_override(
            identity,
            chat_type=_get_chat_type(chat_session),
            target_id=target_id,
            action=request.action,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


SESSION_DELETE_TABLES = [
    ("messages", "消息", Messages, "session_id"),
    ("expressions", "表达", Expression, "session_id"),
    ("tool_records", "工具调用记录", ToolRecord, "session_id"),
    ("statistics_message_hourly", "消息统计", StatisticsMessageHourly, "chat_id"),
    ("high_frequency_terms", "高频词", HighFrequencyTerm, "chat_id"),
    ("chat_sessions", "聊天流记录", ChatSession, "session_id"),
]


def _delete_rows_by_text_field(session: Any, model: Any, field_name: str, session_id: str) -> int:
    """删除指定模型中归属于当前聊天流的记录。"""

    field = getattr(model, field_name)
    result = session.exec(delete(model).where(col(field) == session_id))
    return int(result.rowcount or 0)


def _delete_or_unlink_jargons(session: Any, session_id: str) -> Dict[str, int]:
    """删除聊天时清理可确定来源的原始素材，保留其他作用域的释义及推断进度。"""
    evidence = select(col(JargonLearningRecord.id)).where(col(JargonLearningRecord.session_id) == session_id)
    removed_links = session.exec(delete(JargonEvidenceLink).where(col(JargonEvidenceLink.record_id).in_(evidence)))
    detach_snapshots(session.connection(), [session_id])
    removed_records = session.exec(
        delete(JargonLearningRecord).where(col(JargonLearningRecord.session_id) == session_id)
    )
    rows = session.exec(select(Jargon).where(
        Jargon.scope_kind == "chat", Jargon.scope_id == session_id, col(Jargon.archived).is_(False)
    )).all()
    for row in rows:
        row.archived = True
        row.revision += 1
    return {"deleted": len(rows), "unlinked": removed_records.rowcount, "removed_refs": removed_links.rowcount}


def _delete_chat_session_scope(chat_session: ChatSession) -> Dict[str, Any]:
    """删除聊天流及所有直接归属该 session_id 的数据库记录。"""

    session_id = chat_session.session_id
    with core_chat_manager.deleting_session(session_id), get_db_session(auto_commit=False) as session:
        items: List[Dict[str, Any]] = []
        total_deleted = 0

        jargon_result = _delete_or_unlink_jargons(session, session_id)
        if jargon_result["deleted"] or jargon_result["unlinked"]:
            items.append(
                {
                    "key": "jargons",
                    "label": "黑话",
                    "count": jargon_result["deleted"],
                    "unlinked": jargon_result["unlinked"],
                }
            )
        total_deleted += jargon_result["deleted"]

        for key, label, model, field_name in SESSION_DELETE_TABLES:
            deleted_count = _delete_rows_by_text_field(session, model, field_name, session_id)
            if model is ChatSession and deleted_count != 1:
                raise HTTPException(status_code=404, detail=f"聊天流不存在: {session_id}")
            total_deleted += deleted_count
            items.append({"key": key, "label": label, "count": deleted_count})

        # 先执行全部数据库写入，避免 SQL 失败时已删除文件中的策略。
        session.flush()
        with get_adapter_policy_manager().deleting_chat_overrides(
            chat_type=_get_chat_type(chat_session),
            target_id=_get_chat_target_id(chat_session),
            platform=chat_session.platform,
            account_id=chat_session.account_id,
            scope=chat_session.scope,
        ) as removed_adapter_policy_count:
            session.commit()
        if removed_adapter_policy_count:
            items.insert(0, {
                "key": "adapter_policy_overrides",
                "label": "适配器显式放行规则",
                "count": removed_adapter_policy_count,
            })

    logger.warning(
        "已删除聊天流及关联数据: "
        f"session_id={session_id} total_deleted={total_deleted} items={items}"
    )
    return {
        "success": True,
        "session_id": session_id,
        "deleted_total": total_deleted,
        "jargons": jargon_result,
        "items": items,
    }


@router.get("/history")
def get_chat_history(
    limit: int = Query(default=50, ge=1, le=200),
    group_id: Optional[str] = Query(default=None),
) -> Dict[str, object]:
    """获取聊天历史记录。

    优先按 ``group_id`` 加载虚拟群聊历史；未提供时加载内部统一聊天的历史。
    """
    if group_id:
        history = chat_history.get_history(limit, group_id=group_id)
    else:
        history = chat_history.get_history(limit, user_id=INTERNAL_CHAT_USER_ID)
    return {"success": True, "messages": history, "total": len(history)}


@router.get("/platforms")
def get_available_platforms() -> Dict[str, object]:
    """获取可用平台列表。"""
    try:
        with get_db_session() as session:
            statement = (
                select(PersonInfo.platform, func.count().label("count"))
                .group_by(PersonInfo.platform)
                .order_by(func.count().desc())
            )
            platforms = session.exec(statement).all()

        result = [{"platform": platform, "count": count} for platform, count in platforms if platform]
        return {"success": True, "platforms": result}
    except Exception as e:
        logger.error(f"获取平台列表失败: {e}")
        return {"success": False, "error": str(e), "platforms": []}


@router.get("/targets")
def search_config_targets(
    target_type: Literal["group", "user"] = Query(...),
    platform: Optional[str] = Query(default=None),
    search: str = Query(default="", max_length=200),
    limit: int = Query(default=50, ge=1, le=100),
) -> Dict[str, object]:
    """配置目标搜索：用户直接查人物账号，包含未建立私聊的用户。"""
    with get_db_session() as session:
        if target_type == "group":
            statement = select(ChatSession.platform, ChatSession.group_id, func.max(ChatSession.group_name)).where(
                col(ChatSession.group_id).is_not(None), ChatSession.group_id != "",
            )
            if platform:
                statement = statement.where(ChatSession.platform == platform)
            if search:
                statement = statement.where(col(ChatSession.group_name).contains(search) | col(ChatSession.group_id).contains(search))
            statement = statement.group_by(col(ChatSession.platform), col(ChatSession.group_id)).order_by(
                col(ChatSession.platform), col(ChatSession.group_id)
            ).limit(limit)
        else:
            statement = select(PersonInfo.platform, PersonInfo.user_id, func.max(PersonInfo.user_nickname))
            if platform:
                statement = statement.where(PersonInfo.platform == platform)
            if search:
                statement = statement.where(col(PersonInfo.user_nickname).contains(search) | col(PersonInfo.person_name).contains(search) | col(PersonInfo.user_id).contains(search))
            statement = statement.group_by(col(PersonInfo.platform), col(PersonInfo.user_id)).order_by(
                col(PersonInfo.platform), col(PersonInfo.user_id)
            ).limit(limit)
        targets = [{"platform": p, "type": target_type, "id": identity, "name": name or identity}
                   for p, identity, name in session.exec(statement).all()]
    return {"success": True, "targets": targets}


@router.get("/persons")
def get_persons_by_platform(
    platform: str = Query(..., description="平台名称"),
    search: Optional[str] = Query(default=None, description="搜索关键词"),
    limit: int = Query(default=50, ge=1, le=200),
) -> Dict[str, object]:
    """获取指定平台的用户列表。"""
    try:
        statement = select(PersonInfo).join(
            Individual, col(PersonInfo.individual_id) == col(Individual.individual_id)
        ).where(col(PersonInfo.platform) == platform)
        if search:
            statement = statement.where(
                (col(Individual.display_name).contains(search))
                | (col(PersonInfo.user_nickname).contains(search))
                | (col(PersonInfo.user_id).contains(search))
            )

        statement = statement.order_by(
            case((col(PersonInfo.last_known_time).is_(None), 1), else_=0),
            col(PersonInfo.last_known_time).desc(),
        ).limit(limit)

        with get_db_session() as session:
            persons = session.exec(statement).all()
            result = [
                {
                    "person_id": person.person_id,
                    "user_id": person.user_id,
                    "person_name": person.individual.display_name,
                    "nickname": person.user_nickname,
                    "is_known": person.individual.is_known,
                    "platform": person.platform,
                    "display_name": person.individual.display_name or person.user_nickname or person.user_id,
                }
                for person in persons
            ]
        return {"success": True, "persons": result, "total": len(result)}
    except Exception as e:
        logger.error(f"获取用户列表失败: {e}")
        return {"success": False, "error": str(e), "persons": []}


@router.get("/sessions")
def get_chat_sessions(
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, object]:
    """获取已存在的聊天流列表。"""

    with get_db_session() as session:
        statement = (
            select(ChatSession)
            .order_by(
                case((col(ChatSession.last_active_timestamp).is_(None), 1), else_=0),
                col(ChatSession.last_active_timestamp).desc(),
                col(ChatSession.created_timestamp).desc(),
                col(ChatSession.id).desc(),
            )
            .offset(offset)
            .limit(limit)
        )
        chat_sessions = session.exec(statement).all()

    session_ids = [chat_session.session_id for chat_session in chat_sessions if chat_session.session_id]
    display_fallback_session_ids = [
        chat_session.session_id
        for chat_session in chat_sessions
        if chat_session.session_id and _needs_latest_message_for_display_name(chat_session)
    ]
    latest_messages = _get_latest_messages_by_session(display_fallback_session_ids)
    message_counts = _get_message_counts_by_session(session_ids)
    expression_counts = _get_expression_counts_by_session(session_ids)
    jargon_counts = _get_jargon_counts_by_session(session_ids)
    items = [
        _chat_session_to_response(
            chat_session=chat_session,
            latest_message=latest_messages.get(chat_session.session_id),
            message_count=message_counts.get(chat_session.session_id, 0),
            expression_count=expression_counts.get(chat_session.session_id, 0),
            jargon_count=jargon_counts.get(chat_session.session_id, 0),
        )
        for chat_session in chat_sessions
    ]
    return {"success": True, "sessions": items, "total": len(items)}


@router.post("/sessions/adapter-status")
def get_chat_sessions_adapter_status(request: SessionAdapterStatusRequest) -> Dict[str, object]:
    """批量获取聊天流的适配器放行状态。"""

    normalized_session_ids = [
        session_id
        for session_id in dict.fromkeys(str(session_id or "").strip() for session_id in request.session_ids)
        if session_id
    ][:500]
    if not normalized_session_ids:
        return {"success": True, "statuses": {}}

    with get_db_session() as session:
        chat_sessions = session.exec(
            select(ChatSession).where(col(ChatSession.session_id).in_(normalized_session_ids))
        ).all()

    return {
        "success": True,
        "statuses": {
            chat_session.session_id: _summarize_session_adapter_allowance(chat_session)
            for chat_session in chat_sessions
            if chat_session.session_id
        },
    }


@router.get("/resolve-target")
def resolve_chat_target(
    platform: str = Query(..., description="平台名称"),
    item_id: str = Query(..., description="群号或用户 ID"),
    rule_type: str = Query(default="group", description="聊天类型：group/private"),
) -> Dict[str, object]:
    """按配置目标解析真实聊天流，用于配置页即时校验。"""

    result = _resolve_chat_targets(
        [ChatTargetResolveItem(platform=platform, item_id=item_id, rule_type=rule_type)]
    )[0]
    return {"success": True, **result}


@router.post("/resolve-targets")
def resolve_chat_targets(request: ChatTargetResolveBatchRequest) -> Dict[str, object]:
    """批量按配置目标解析真实聊天流，用于配置页即时校验。"""

    return {"success": True, "results": _resolve_chat_targets(request.targets[:200])}


@router.get("/sessions/{session_id}")
def get_chat_session_detail(session_id: str) -> Dict[str, object]:
    """获取单个聊天流详情。"""

    normalized_session_id = str(session_id or "").strip()
    if not normalized_session_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 session_id")

    with get_db_session() as session:
        chat_session = session.exec(
            select(ChatSession).where(col(ChatSession.session_id) == normalized_session_id)
        ).first()

    if chat_session is None:
        raise HTTPException(status_code=404, detail=f"聊天流不存在: {normalized_session_id}")

    return {"success": True, "detail": _chat_session_detail_to_response(chat_session)}


@router.get("/sessions/{session_id}/scheduling")
async def get_chat_scheduling_status(session_id: str) -> Dict[str, object]:
    """获取观察页所选聊天流的调度快照。"""
    return await run_on_main_loop(_read_chat_scheduling_status(session_id))


async def _read_chat_scheduling_status(session_id: str) -> Dict[str, object]:
    session = core_chat_manager.get_session_by_session_id(session_id)
    if session is None:
        session = await asyncio.to_thread(core_chat_manager.get_existing_session_by_session_id, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="聊天流不存在")

    is_group = session.is_group_session
    configured = ChatConfigUtils.get_talk_value(session_id, is_group_chat=is_group)
    runtime = heartflow_manager.heartflow_chat_list.get(session_id)
    mode = "group" if is_group else "private"
    effective = None
    adjustment = None
    group_status = None
    if runtime is not None and runtime._running:
        effective = runtime._get_effective_reply_frequency()
        scheduler = runtime._message_turn_scheduler
        if runtime._focus_group is not None:
            mode = "focus"
        elif isinstance(scheduler, GroupTurnScheduler):
            adjustment = runtime._talk_frequency_adjust
            group_status = scheduler.monitor_status(effective)
    return {
        "mode": mode,
        "configured_frequency": configured,
        "effective_frequency": effective,
        "adjustment": adjustment,
        "paused": chat_pause_state.is_paused(session_id, is_group),
        "group_status": group_status,
    }


@router.delete("/sessions/{session_id}")
async def delete_chat_session(session_id: str) -> Dict[str, object]:
    """删除聊天流及所有与该 session_id 直接关联的数据。"""

    normalized_session_id = str(session_id or "").strip()
    if not normalized_session_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 session_id")

    return await run_on_main_loop(_delete_chat_session_on_main_loop(normalized_session_id))


async def _delete_chat_session_on_main_loop(session_id: str) -> Dict[str, object]:
    """与迁移共用主循环门控，等在途消息退出，停机并提交删除后再放行新消息。"""
    target = {session_id}
    try:
        await chat_migration_gate.pause(target)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="聊天流正在迁移或删除，请稍后重试") from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail="等待聊天流完成在途任务超时") from exc
    try:
        chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
        await heartflow_manager.clear_chat_history_context(session_id)
        return await run_sync_work(_delete_chat_session_scope, chat_session)
    finally:
        chat_migration_gate.resume(target)


@router.put("/sessions/{session_id}/talk-frequency")
async def update_chat_session_talk_frequency(
    session_id: str,
    request: TalkFrequencyUpdateRequest,
) -> Dict[str, object]:
    """为当前聊天流新增或更新一条精确查看频率规则。"""

    chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
    await _save_chat_talk_frequency_rule(chat_session, request)
    return {"success": True, "detail": await asyncio.to_thread(_chat_session_detail_to_response, chat_session)}


@router.delete("/sessions/{session_id}/talk-frequency")
async def delete_chat_session_talk_frequency(
    session_id: str,
    time: Optional[str] = Query(default=None),
    active_group: Optional[str] = Query(default=None),
) -> Dict[str, object]:
    """删除当前聊天流的一条精确查看频率规则。"""

    chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
    await _delete_chat_talk_frequency_rule(chat_session, time, active_group)
    return {"success": True, "detail": await asyncio.to_thread(_chat_session_detail_to_response, chat_session)}


@router.put("/sessions/{session_id}/private-reply-pause")
async def update_private_reply_pause(
    session_id: str,
    request: PrivateReplyPauseUpdateRequest,
) -> Dict[str, object]:
    """切换当前私聊的暂停回复开关，或恢复跟随全局。"""
    chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
    await asyncio.to_thread(_write_private_reply_pause, chat_session, request.paused)
    if not await run_on_main_loop(config_manager.reload_config(changed_scopes=["bot"], changed_sections=["chat.reply_timing"])):
        raise HTTPException(status_code=500, detail="配置已写入，但热重载失败")
    return {"success": True, "detail": await asyncio.to_thread(_chat_session_detail_to_response, chat_session)}


@router.put("/sessions/{session_id}/learning/{kind}")
async def update_chat_session_learning(
    session_id: str,
    kind: str,
    request: LearningUpdateRequest,
) -> Dict[str, object]:
    """为当前聊天流新增或更新一条精确学习配置。"""

    chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
    await _save_chat_learning_rule(chat_session, kind, request)
    return {"success": True, "detail": await asyncio.to_thread(_chat_session_detail_to_response, chat_session)}


@router.put("/sessions/{session_id}/prompts")
async def upsert_chat_session_prompt(
    session_id: str,
    request: ChatPromptUpdateRequest,
    index: Optional[int] = Query(default=None, ge=0),
) -> Dict[str, object]:
    """为当前聊天流新增或更新一条专属 Prompt。"""

    chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
    await _save_chat_prompt_rule(chat_session, index, request)
    return {"success": True, "detail": await asyncio.to_thread(_chat_session_detail_to_response, chat_session)}


@router.put("/sessions/{session_id}/adapters/policy")
def update_chat_session_adapter_policy(
    session_id: str,
    request: AdapterPolicyUpdateRequest,
) -> Dict[str, object]:
    """为当前聊天流新增、更新或移除一条适配器显式放行规则。"""

    normalized_session_id = str(session_id or "").strip()
    if not normalized_session_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 session_id")

    with get_db_session() as session:
        chat_session = session.exec(
            select(ChatSession).where(col(ChatSession.session_id) == normalized_session_id)
        ).first()

    if chat_session is None:
        raise HTTPException(status_code=404, detail=f"聊天流不存在: {normalized_session_id}")

    _save_adapter_policy_rule(chat_session, request)
    return {"success": True, "detail": _chat_session_detail_to_response(chat_session)}


@router.get("/adapters/policy/defaults")
def get_adapter_policy_defaults() -> Dict[str, object]:
    """返回群聊和私聊的适配器全局默认动作。"""

    return {"success": True, "defaults": get_adapter_policy_manager().get_default_actions()}


@router.put("/adapters/policy/defaults")
def update_adapter_policy_defaults(request: AdapterPolicyDefaultsUpdateRequest) -> Dict[str, object]:
    """更新群聊和私聊的适配器全局默认动作。"""

    manager = get_adapter_policy_manager()
    try:
        manager.set_default_action("group", request.group)
        manager.set_default_action("private", request.private)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "defaults": manager.get_default_actions()}


def _get_plugin_adapter_identity(plugin_id: str) -> Optional[AdapterIdentity]:
    """按 plugin_id 查找运行中的适配器驱动并返回完整身份。

    面板读写必须使用与运行时求值一致的完整身份（adapter_id、platform、
    account_id 等），否则会读到/写出与实际生效规则脱靶的条目。
    """

    for driver in get_platform_io_manager().driver_registry.list():
        descriptor = driver.descriptor
        if (descriptor.plugin_id or "") != plugin_id:
            continue
        metadata = descriptor.metadata if isinstance(descriptor.metadata, dict) else {}
        if str(metadata.get("plugin_type") or "").strip().lower() != "adapter":
            continue
        return _get_driver_adapter_identity(driver)
    return None


def _build_adapter_account_status(
    manager: AdapterPolicyManager,
    plugin_id: str,
    identity: AdapterIdentity,
    active_identity: Optional[AdapterIdentity],
) -> Dict[str, object]:
    """返回当前激活身份与规则归属信息，供面板区分专属规则、默认继承与历史账号条目。"""

    return {
        "active_identity": (
            {
                "adapter_id": active_identity.adapter_id,
                "plugin_id": active_identity.plugin_id,
                "gateway_name": active_identity.gateway_name,
                "platform": active_identity.platform,
                "account_id": active_identity.account_id,
                "scope": active_identity.scope,
            }
            if active_identity is not None
            else None
        ),
        "has_entry": manager.has_adapter_policy_entry(identity),
        "account_entries": manager.list_plugin_entries(plugin_id),
    }


@router.get("/adapters/plugins/{plugin_id}/policy")
def get_adapter_plugin_policy(plugin_id: str) -> Dict[str, object]:
    """返回指定适配器插件在主程序侧的群聊与私聊规则。"""

    normalized_plugin_id = str(plugin_id or "").strip()
    if not normalized_plugin_id:
        raise HTTPException(status_code=400, detail="缺少适配器插件 ID")

    # 优先用运行中驱动的完整身份；未运行时退回 plugin_id 单键做只读展示
    running_identity = _get_plugin_adapter_identity(normalized_plugin_id)
    identity = running_identity or AdapterIdentity(plugin_id=normalized_plugin_id)
    manager = get_adapter_policy_manager()
    try:
        policy = manager.get_adapter_policy(identity)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "success": True,
        "plugin_id": normalized_plugin_id,
        "global_defaults": manager.get_default_actions(),
        "policy": policy,
        # 当前激活身份换账号登录后实时变化
        **_build_adapter_account_status(manager, normalized_plugin_id, identity, running_identity),
    }


@router.put("/adapters/plugins/{plugin_id}/policy")
def update_adapter_plugin_policy(
    plugin_id: str,
    request: AdapterHostPolicyUpdateRequest,
) -> Dict[str, object]:
    """更新指定适配器插件在主程序侧的群聊与私聊规则。

    纯同步文件读写，写成 `def` 由 FastAPI 交给线程池执行，避免自动保存
    的写入占用 WebUI 事件循环。
    """

    normalized_plugin_id = str(plugin_id or "").strip()
    if not normalized_plugin_id:
        raise HTTPException(status_code=400, detail="缺少适配器插件 ID")

    # 写入必须能确定规则归属；适配器未运行时拒绝而不是猜一个身份静默写出死规则
    identity = _get_plugin_adapter_identity(normalized_plugin_id)
    if identity is None:
        raise HTTPException(status_code=404, detail="适配器当前未运行，无法确定规则归属，请先启动适配器")

    manager = get_adapter_policy_manager()
    try:
        manager.set_adapter_policy(
            identity,
            request.model_dump(),
            policy_groups=(
                [group.model_dump() for group in request.policy_groups] if request.policy_groups is not None else None
            ),
            active_group=request.active_group,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "success": True,
        "plugin_id": normalized_plugin_id,
        "global_defaults": manager.get_default_actions(),
        "policy": manager.get_adapter_policy(identity),
        **_build_adapter_account_status(manager, normalized_plugin_id, identity, identity),
    }


@router.delete("/sessions/{session_id}/prompts/{index}")
async def delete_chat_session_prompt(session_id: str, index: int) -> Dict[str, object]:
    """删除当前聊天流的一条专属 Prompt。"""

    chat_session = await asyncio.to_thread(_get_settings_chat_session, session_id)
    await _delete_chat_prompt_rule(chat_session, index)
    return {"success": True, "detail": await asyncio.to_thread(_chat_session_detail_to_response, chat_session)}


@router.delete("/history")
async def clear_chat_history(
    group_id: Optional[str] = Query(default=None),
) -> Dict[str, object]:
    """清空聊天历史记录。

    优先按 ``group_id`` 清理虚拟群聊历史；未提供时清理内部统一聊天的历史。
    """
    target = {"group_id": group_id} if group_id else {"user_id": INTERNAL_CHAT_USER_ID}
    session_ids = await asyncio.to_thread(chat_history._resolve_session_ids, **target)
    for session_id in session_ids:
        await run_on_main_loop(heartflow_manager.clear_chat_history_context(session_id))
    deleted = await asyncio.to_thread(chat_history.clear_history, **target)
    return {"success": True, "message": f"已清空 {deleted} 条聊天记录"}


@router.get("/info")
def get_chat_info() -> Dict[str, object]:
    """获取聊天室信息。"""
    return {
        "bot_name": global_config.bot.nickname,
        "bot_qq": get_chat_bot_qq(),
        "platform": INTERNAL_CHAT_PLATFORM,
        "active_sessions": len(chat_manager.active_connections),
    }
