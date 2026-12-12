from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from pydantic import TypeAdapter

from .official_configs import ChatConfig, DEFAULT_TALK_RULE_GROUP_NAME, is_global_talk_rule_target


ConfigUpgradeHookCallable = Callable[[dict[str, Any]], list[str]]


@dataclass(frozen=True)
class ConfigUpgradeHook:
    """配置升级钩子，在跨过指定版本时执行一次。"""

    target_version: str
    config_names: tuple[str, ...]
    migrate: ConfigUpgradeHookCallable


@dataclass
class ConfigUpgradeHookResult:
    data: dict[str, Any]
    migrated: bool
    reason: str = ""


def _parse_version(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _version_in_upgrade_range(old_ver: str, target_ver: str, new_ver: str) -> bool:
    old_parts = _parse_version(old_ver)
    target_parts = _parse_version(target_ver)
    new_parts = _parse_version(new_ver)
    return old_parts < target_parts <= new_parts


def set_nested_config_value(data: dict[str, Any], path: tuple[str, ...], value: Any, force: bool = True) -> bool:
    """设置嵌套配置值，返回是否实际发生变化。"""

    if not path:
        return False

    current: dict[str, Any] = data
    for key in path[:-1]:
        next_value = current.get(key)
        if not isinstance(next_value, dict):
            next_value = {}
            current[key] = next_value
        current = next_value

    leaf_key = path[-1]
    if not force and leaf_key in current:
        return False
    if current.get(leaf_key) == value:
        return False

    current[leaf_key] = value
    return True


def _reset_group_chat_prompt_to_default(data: dict[str, Any]) -> list[str]:
    default_group_chat_prompt = ChatConfig().reply_style.group_chat_prompt
    changed = set_nested_config_value(data, ("chat", "reply_style", "group_chat_prompt"), default_group_chat_prompt)
    return ["chat.reply_style.group_chat_prompt"] if changed else []


def _as_dict(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _as_list(value: Any) -> list[Any] | None:
    return value if isinstance(value, list) else None


def _parse_triplet_target(value: str) -> dict[str, str] | None:
    parts = value.split(":", 2)
    if len(parts) != 3:
        return None

    platform, item_id, rule_type = parts
    if rule_type not in ("group", "private"):
        return None
    return {"platform": platform, "item_id": item_id, "rule_type": rule_type}


def _parse_jargon_group_target(value: str) -> dict[str, str] | None:
    normalized_value = value.strip()
    if normalized_value == "*":
        return {"platform": "*", "item_id": "*", "rule_type": "group"}
    return _parse_triplet_target(normalized_value)


def _migrate_jargon_groups(jargon: dict[str, Any]) -> bool:
    raw_jargon_groups = jargon.get("jargon_groups")
    if isinstance(raw_jargon_groups, str):
        normalized_value = raw_jargon_groups.strip()
        if not normalized_value:
            jargon["jargon_groups"] = []
            return True

        parsed = _parse_jargon_group_target(normalized_value)
        if parsed is None:
            return False

        jargon["jargon_groups"] = [{"jargon_groups": [parsed]}]
        return True

    jargon_groups = _as_list(raw_jargon_groups)
    if jargon_groups is None:
        return False
    if jargon_groups and all(isinstance(item, dict) for item in jargon_groups):
        return False

    migrated_groups: list[dict[str, Any]] = []
    for group in jargon_groups:
        group_items = _as_list(group)
        if group_items is None:
            return False

        targets: list[dict[str, str]] = []
        for item in group_items:
            parsed = _parse_jargon_group_target(str(item))
            if parsed is None:
                return False
            targets.append(parsed)

        migrated_groups.append({"jargon_groups": targets})

    jargon["jargon_groups"] = migrated_groups
    return True


def _split_jargon_config_from_expression(data: dict[str, Any]) -> list[str]:
    """
    8.10.18: 将黑话学习配置从 expression 拆到独立的 jargon 配置段。
    """
    expr = _as_dict(data.get("expression"))
    if expr is None:
        return []

    jargon = _as_dict(data.get("jargon"))
    if jargon is None:
        jargon = {}
        data["jargon"] = jargon

    reasons: list[str] = []
    if "learning_list" not in jargon:
        learning_list = _as_list(expr.get("learning_list")) or []
        jargon_learning_list: list[dict[str, Any]] = []
        for item in learning_list:
            item_dict = _as_dict(item)
            if item_dict is None or "enable_jargon_learning" not in item_dict:
                continue
            jargon_learning_list.append(
                {
                    "platform": item_dict.get("platform", ""),
                    "item_id": item_dict.get("item_id", ""),
                    "rule_type": item_dict.get("type", item_dict.get("rule_type", "group")),
                    "enable_learning": bool(item_dict.get("enable_jargon_learning")),
                }
            )

        if jargon_learning_list:
            jargon["learning_list"] = jargon_learning_list
            reasons.append("jargon.learning_list")

    learning_list = _as_list(expr.get("learning_list")) or []
    removed_jargon_flag = False
    for item in learning_list:
        item_dict = _as_dict(item)
        if item_dict is not None and "enable_jargon_learning" in item_dict:
            item_dict.pop("enable_jargon_learning", None)
            removed_jargon_flag = True
    if removed_jargon_flag:
        reasons.append("expression.learning_list.enable_jargon_learning")

    if expr.get("all_global_jargon") is True and "jargon_groups" not in jargon:
        jargon["jargon_groups"] = [{"jargon_groups": [{"platform": "*", "item_id": "*", "rule_type": "group"}]}]
        reasons.append("jargon.jargon_groups")

    if "all_global_jargon" in expr:
        expr.pop("all_global_jargon", None)
        reasons.append("expression.all_global_jargon")

    if _migrate_jargon_groups(jargon):
        reasons.append("jargon.jargon_groups")

    return reasons


def _normalize_learning_item_fields(data: dict[str, Any]) -> list[str]:
    """
    8.10.19: 统一 expression/jargon learning_list 字段为 platform/item_id/type/use/learn。
    """
    reasons: list[str] = []

    expression = _as_dict(data.get("expression"))
    if expression is not None and _normalize_learning_list_fields(
        expression,
        use_source_keys=("use_expression", "use"),
        learn_source_keys=("enable_learning", "learn"),
        default_use=True,
        default_learn=True,
    ):
        reasons.append("expression.learning_list")

    jargon = _as_dict(data.get("jargon"))
    if jargon is not None and _normalize_learning_list_fields(
        jargon,
        use_source_keys=("use",),
        learn_source_keys=("enable_learning", "learn"),
        default_use=True,
        default_learn=True,
    ):
        reasons.append("jargon.learning_list")

    return reasons


def _normalize_group_item_fields(data: dict[str, Any]) -> list[str]:
    """
    8.10.20: 统一 expression/jargon 共享组组内字段为 targets。
    """
    reasons: list[str] = []

    expression = _as_dict(data.get("expression"))
    if expression is not None and _normalize_group_list_fields(expression, "expression_groups", "expression_groups"):
        reasons.append("expression.expression_groups")

    jargon = _as_dict(data.get("jargon"))
    if jargon is not None and _normalize_group_list_fields(jargon, "jargon_groups", "jargon_groups"):
        reasons.append("jargon.jargon_groups")

    return reasons


def _upgrade_expression_learning_defaults(data: dict[str, Any]) -> list[str]:
    """
    8.12.1: 表达学习并发默认值调整为 3，并补齐默认开启的学习优化开关。
    """
    expression = _as_dict(data.get("expression"))
    if expression is None:
        expression = {}
        data["expression"] = expression

    reasons: list[str] = []
    if expression.get("max_expression_learner") in (None, 2):
        expression["max_expression_learner"] = 3
        reasons.append("expression.max_expression_learner")
    if "expression_self_reflect" not in expression:
        expression["expression_self_reflect"] = True
        reasons.append("expression.expression_self_reflect")

    return reasons


def _move_chat_config_key(chat: dict[str, Any], section_name: str, key: str) -> bool:
    if key not in chat:
        return False

    section = _as_dict(chat.get(section_name))
    if section is None:
        section = {}
        chat[section_name] = section

    if key not in section:
        section[key] = chat[key]
    chat.pop(key, None)
    return True


def _split_chat_config_sections(data: dict[str, Any]) -> list[str]:
    """
    8.14.19: 将 chat 中的回复时机/频率与回复方式拆到独立子配置段。
    """

    chat = _as_dict(data.get("chat"))
    if chat is None:
        return []

    moved_paths: list[str] = []
    timing_keys = (
        "talk_value",
        "mentioned_bot_reply",
        "inevitable_at_reply",
        "max_consecutive_wait_count",
        "no_action_backoff_base_seconds",
        "no_action_backoff_cap_seconds",
        "no_action_backoff_start_count",
        "no_action_backoff_bypass_pending_count",
        "enable_talk_value_rules",
        "talk_value_rules",
    )
    style_keys = (
        "enable_reply_quote",
        "group_chat_prompt",
        "private_chat_prompts",
        "chat_prompts",
    )

    for key in timing_keys:
        if _move_chat_config_key(chat, "reply_timing", key):
            moved_paths.append(f"chat.reply_timing.{key}")
    for key in style_keys:
        if _move_chat_config_key(chat, "reply_style", key):
            moved_paths.append(f"chat.reply_style.{key}")

    return moved_paths


def _normalize_group_list_fields(section: dict[str, Any], list_key: str, old_inner_key: str) -> bool:
    group_list = _as_list(section.get(list_key))
    if group_list is None:
        return False

    migrated = False
    for group in group_list:
        group_dict = _as_dict(group)
        if group_dict is None:
            continue

        if "targets" not in group_dict and old_inner_key in group_dict:
            group_dict["targets"] = group_dict.get(old_inner_key)
            migrated = True

        if old_inner_key in group_dict:
            group_dict.pop(old_inner_key, None)
            migrated = True

    return migrated


def _normalize_learning_list_fields(
    section: dict[str, Any],
    *,
    use_source_keys: tuple[str, ...],
    learn_source_keys: tuple[str, ...],
    default_use: bool,
    default_learn: bool,
) -> bool:
    learning_list = _as_list(section.get("learning_list"))
    if learning_list is None:
        return False

    migrated = False
    for item in learning_list:
        item_dict = _as_dict(item)
        if item_dict is None:
            continue

        normalized_type = item_dict.get("type", item_dict.get("rule_type", "group"))
        normalized_use = _first_existing_bool(item_dict, use_source_keys, default_use)
        normalized_learn = _first_existing_bool(item_dict, learn_source_keys, default_learn)

        for key in ("rule_type", "use_expression", "enable_learning"):
            if key in item_dict:
                item_dict.pop(key, None)
                migrated = True

        if item_dict.get("type") != normalized_type:
            item_dict["type"] = normalized_type
            migrated = True
        if item_dict.get("use") != normalized_use:
            item_dict["use"] = normalized_use
            migrated = True
        if item_dict.get("learn") != normalized_learn:
            item_dict["learn"] = normalized_learn
            migrated = True

    return migrated


def _first_existing_bool(item: dict[str, Any], keys: tuple[str, ...], default: bool) -> bool:
    for key in keys:
        if key in item:
            return bool(item.get(key))
    return default


def _copy_personality_to_behavior_style(data: dict[str, Any]) -> list[str]:
    """8.14.29: 首次拆分 Planner 行为风格时，沿用用户原有的人格配置。"""

    personality = _as_dict(data.get("personality"))
    if personality is None or "behavior_style" in personality:
        return []

    original_personality = personality.get("personality")
    if not isinstance(original_personality, str):
        return []

    personality["behavior_style"] = original_personality
    return ["personality.behavior_style"]


def _migrate_removed_expression_selection_mode(data: dict[str, Any]) -> list[str]:
    """8.14.40: 将已移除的 vector 表达选取模式迁移为 vector_intent。"""

    expression = _as_dict(data.get("expression"))
    if expression is None or expression.get("expression_selection_mode") != "vector":
        return []

    expression["expression_selection_mode"] = "vector_intent"
    return ["expression.expression_selection_mode"]


def _reset_expression_defaults(data: Dict[str, Any]) -> List[str]:
    """8.14.58: 重置精选限制并移除旧表达模式；缺少档位时沿用当前默认的快速档。"""

    reasons: List[str] = []
    if set_nested_config_value(data, ("expression", "expression_checked_only"), False):
        reasons.append("expression.expression_checked_only")
    if set_nested_config_value(data, ("expression", "use_vector_expression"), False, force=False):
        reasons.append("expression.use_vector_expression")
    expression = data["expression"]
    if "expression_selection_mode" in expression:
        del expression["expression_selection_mode"]
        reasons.append("expression.expression_selection_mode")
    return reasons


def _move_planner_message_steering_to_reply_timing(data: dict[str, Any]) -> list[str]:
    """8.15.37: 快速反应模式从实验性功能移到聊天回复时机，沿用原开关值。"""

    experimental = _as_dict(data.get("experimental"))
    if experimental is None or "planner_message_steering" not in experimental:
        return []

    enabled = experimental.pop("planner_message_steering")
    set_nested_config_value(data, ("chat", "reply_timing", "planner_message_steering"), enabled)
    return ["chat.reply_timing.planner_message_steering"]


def _learning_default_item(source: Optional[Dict[str, Any]], rule_type: str) -> Dict[str, Any]:
    """生成指定聊天类型的全局默认规则；没有来源规则时沿用「未命中即开启」的旧行为。"""

    item: Dict[str, Any] = dict(source) if source is not None else {"use": True, "learn": True}
    item["platform"] = ""
    item["item_id"] = ""
    item["type"] = rule_type
    return item


def _merge_wildcard_learning_rules(section: Dict[str, Any], list_key: str) -> bool:
    learning_list = _as_list(section.get(list_key))
    if learning_list is None:
        return False

    items: List[Dict[str, Any]] = []
    for raw_item in learning_list:
        item = _as_dict(raw_item)
        if item is None:
            return False
        items.append(item)

    # 每条规则归一化后的 (platform, item_id, type)，以及它原本是否是会生效的通配规则
    targets: List[tuple[str, str, str]] = []
    was_wildcard: List[bool] = []
    was_dead: List[bool] = []
    for item in items:
        raw_platform = str(item.get("platform") or "").strip()
        raw_item_id = str(item.get("item_id") or "").strip()
        platform = "" if raw_platform == "*" else raw_platform
        item_id = "" if raw_item_id == "*" else raw_item_id
        targets.append((platform, item_id, str(item.get("type") or "group").strip()))
        # 旧逻辑里通配要求 platform 和 item_id 都非空，半边留空的通配从不命中
        was_wildcard.append(bool(raw_platform and raw_item_id) and "*" in (raw_platform, raw_item_id))
        was_dead.append((raw_platform == "*") != (raw_item_id == "*") and not platform and not item_id)

    # 非全局层：同目标同类型只留原本生效的那条（通配优先，其次靠前）
    winners: Dict[tuple[str, str, str], int] = {}
    for index, target in enumerate(targets):
        if not target[0] and not target[1]:
            continue
        current = winners.get(target)
        if current is None or (was_wildcard[index] and not was_wildcard[current]):
            winners[target] = index

    # 全局层：旧逻辑是 *:* 按聊天类型命中，留空默认不分类型兜底且只有第一条生效
    global_indexes = [
        index for index, target in enumerate(targets) if not target[0] and not target[1] and not was_dead[index]
    ]
    wildcard_by_type: Dict[str, Dict[str, Any]] = {}
    first_default: Optional[Dict[str, Any]] = None
    for index in global_indexes:
        if was_wildcard[index]:
            wildcard_by_type.setdefault(targets[index][2], items[index])
        elif first_default is None:
            first_default = items[index]

    if wildcard_by_type:
        global_items = [
            _learning_default_item(wildcard_by_type.get(rule_type, first_default), rule_type)
            for rule_type in ("group", "private")
        ]
    elif first_default is not None:
        global_items = [_learning_default_item(first_default, str(first_default.get("type") or "group").strip())]
    else:
        global_items = []

    merged: List[Dict[str, Any]] = []
    global_inserted = False
    for index, target in enumerate(targets):
        if not target[0] and not target[1]:
            if not global_inserted and index in global_indexes:
                merged.extend(global_items)
                global_inserted = True
            continue
        if winners[target] != index:
            continue
        item = dict(items[index])
        item["platform"], item["item_id"] = target[0], target[1]
        merged.append(item)

    if merged == learning_list:
        return False

    section[list_key] = merged
    return True


def _merge_wildcard_learning_rules_into_defaults(data: Dict[str, Any]) -> List[str]:
    """8.14.60: learning_list 的 * 与留空等价，把通配规则合并为对应层级的默认规则并去重。"""

    reasons: List[str] = []
    for section_name, list_key in (
        ("expression", "learning_list"),
        ("jargon", "learning_list"),
    ):
        section = _as_dict(data.get(section_name))
        if section is not None and _merge_wildcard_learning_rules(section, list_key):
            reasons.append(f"{section_name}.{list_key}")

    return reasons


def _migrate_webui_http_bindings(data: Dict[str, Any]) -> List[str]:
    """8.15.62: 一次性迁移旧 WebUI 监听配置，已存在的 HTTP 字段优先。"""
    webui = data.get("webui")
    if not isinstance(webui, dict) or not any(key in webui for key in ("host", "port")):
        return []

    http = data.setdefault("http", {})
    if not isinstance(http, dict):
        raise ValueError("http 配置必须为 TOML 配置节")

    reasons: List[str] = []
    for key in ("host", "port"):
        if key not in webui:
            continue
        value = webui.pop(key)
        # 按字段补齐，显式的新值（包括默认值或非法值）均保留，由配置校验处理。
        if key not in http:
            if key == "host" and isinstance(value, str):
                value = [value]
            http[key] = value
        reasons.append(f"webui.{key}->http.{key}")
    return reasons


def _remove_global_talk_value_rules(data: Dict[str, Any]) -> List[str]:
    chat = _as_dict(data.get("chat"))
    reply_timing = _as_dict(chat.get("reply_timing")) if chat is not None else None
    if reply_timing is None:
        return []

    rules = _as_list(reply_timing.get("talk_value_rules"))
    if rules is None:
        return []

    scoped_rules = []
    for rule in rules:
        if isinstance(rule, dict) and rule.get("rule_type", "group") == "group":
            platform = rule.get("platform", "")
            item_id = rule.get("item_id", "")
            if isinstance(platform, str) and isinstance(item_id, str) and is_global_talk_rule_target(platform, item_id):
                continue
        scoped_rules.append(rule)

    if len(scoped_rules) == len(rules):
        return []
    reply_timing["talk_value_rules"] = scoped_rules
    return ["chat.reply_timing.talk_value_rules"]


def _remove_talk_value_rules_switch(data: Dict[str, Any]) -> List[str]:
    chat = _as_dict(data.get("chat"))
    reply_timing = _as_dict(chat.get("reply_timing")) if chat is not None else None
    if reply_timing is None:
        return []

    switch_key = "enable_talk_value_rules"
    enabled = TypeAdapter(bool).validate_python(reply_timing.get(switch_key, False))
    reasons = []
    if switch_key in reply_timing:
        del reply_timing[switch_key]
        reasons.append(f"chat.reply_timing.{switch_key}")
    rules = _as_list(reply_timing.get("talk_value_rules"))
    if not enabled and rules:
        # 保留关闭状态下存着的旧规则，迁入规则组后仍可逐条开启。
        for rule in rules:
            rule["enabled"] = False
        reasons.append("chat.reply_timing.talk_value_rules")
    return reasons


def _group_talk_value_rules(data: Dict[str, Any]) -> List[str]:
    chat = _as_dict(data.get("chat"))
    reply_timing = _as_dict(chat.get("reply_timing")) if chat is not None else None
    if reply_timing is None or "talk_value_rules" not in reply_timing:
        return []
    if "talk_rule_groups" in reply_timing:
        raise ValueError("动态发言配置同时包含旧规则和规则组，请合并后移除 talk_value_rules")

    reply_timing["talk_rule_groups"] = {
        "active_group": DEFAULT_TALK_RULE_GROUP_NAME,
        "groups": [{"name": DEFAULT_TALK_RULE_GROUP_NAME, "rules": reply_timing.pop("talk_value_rules")}],
    }
    return ["chat.reply_timing.talk_rule_groups"]


def _is_positive_infinity_timeout(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isinf(value) and value > 0
    if isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return False
        return math.isinf(parsed) and parsed > 0
    return False


def _migrate_nonfinite_agent_acp_timeout(data: Dict[str, Any]) -> List[str]:
    """将旧配置中允许的 agent.acp_timeout 正无穷（含裸 inf 与引号字符串）迁移为有限默认值，保留新配置的有限值校验。"""
    agent_table = data.get("agent")
    if not isinstance(agent_table, dict):
        return []
    raw_timeout = agent_table.get("acp_timeout")
    if _is_positive_infinity_timeout(raw_timeout):
        agent_table["acp_timeout"] = 60.0
        return ["agent.acp_timeout"]
    return []


BOT_CONFIG_UPGRADE_HOOKS: tuple[ConfigUpgradeHook, ...] = (
    ConfigUpgradeHook(
        target_version="8.10.11",
        config_names=("bot_config.toml",),
        migrate=_reset_group_chat_prompt_to_default,
    ),
    ConfigUpgradeHook(
        target_version="8.10.18",
        config_names=("bot_config.toml",),
        migrate=_split_jargon_config_from_expression,
    ),
    ConfigUpgradeHook(
        target_version="8.10.19",
        config_names=("bot_config.toml",),
        migrate=_normalize_learning_item_fields,
    ),
    ConfigUpgradeHook(
        target_version="8.10.20",
        config_names=("bot_config.toml",),
        migrate=_normalize_group_item_fields,
    ),
    ConfigUpgradeHook(
        target_version="8.12.1",
        config_names=("bot_config.toml",),
        migrate=_upgrade_expression_learning_defaults,
    ),
    ConfigUpgradeHook(
        target_version="8.14.19",
        config_names=("bot_config.toml",),
        migrate=_split_chat_config_sections,
    ),
    ConfigUpgradeHook(
        target_version="8.14.29",
        config_names=("bot_config.toml",),
        migrate=_copy_personality_to_behavior_style,
    ),
    ConfigUpgradeHook(
        target_version="8.14.40",
        config_names=("bot_config.toml",),
        migrate=_migrate_removed_expression_selection_mode,
    ),
    ConfigUpgradeHook(
        target_version="8.14.58",
        config_names=("bot_config.toml",),
        migrate=_reset_expression_defaults,
    ),
    ConfigUpgradeHook(
        target_version="8.14.60",
        config_names=("bot_config.toml",),
        migrate=_merge_wildcard_learning_rules_into_defaults,
    ),
    ConfigUpgradeHook(
        target_version="8.15.37",
        config_names=("bot_config.toml",),
        migrate=_move_planner_message_steering_to_reply_timing,
    ),
    ConfigUpgradeHook(
        target_version="8.15.62",
        config_names=("bot_config.toml",),
        migrate=_migrate_webui_http_bindings,
    ),
    ConfigUpgradeHook(
        target_version="8.16.9",
        config_names=("bot_config.toml",),
        migrate=_remove_global_talk_value_rules,
    ),
    ConfigUpgradeHook(
        target_version="8.16.11",
        config_names=("bot_config.toml",),
        migrate=_remove_talk_value_rules_switch,
    ),
    ConfigUpgradeHook(
        target_version="8.16.46",
        config_names=("bot_config.toml",),
        migrate=_migrate_nonfinite_agent_acp_timeout,
    ),
)


def _label_legacy_model_types(data: Dict[str, Any]) -> List[str]:
    """仅升级时沿用旧模型测试的名称与任务规则，为缺少类型的模型打标签。"""
    tasks = data.get("model_task_config", {})
    text_models = set(tasks.get("embedding", {}).get("model_list", []))
    image_models = set(tasks.get("image_embedding", {}).get("model_list", []))
    reasons: List[str] = []
    for index, model in enumerate(data["models"]):
        # 已显式选择的类型不被旧推断规则覆盖，包括非法值，交由配置校验报错。
        if "model_type" in model:
            continue
        name = model["name"]
        identifiers = (name.lower(), model["model_identifier"].lower())
        is_embedding = name in text_models or name in image_models or any("embed" in value for value in identifiers)
        if is_embedding:
            is_image = name in image_models or any(
                "vision" in value or "vl-embedding" in value for value in identifiers
            )
            model["model_type"] = "image_embedding" if is_image else "embedding"
        else:
            model["model_type"] = "llm"
        reasons.append(f"models[{index}].model_type")
    return reasons


MODEL_CONFIG_UPGRADE_HOOKS: tuple[ConfigUpgradeHook, ...] = (
    ConfigUpgradeHook(
        target_version="1.17.17",
        config_names=("model_config.toml",),
        migrate=_label_legacy_model_types,
    ),
)


def apply_config_upgrade_hooks(
    data: dict[str, Any],
    config_name: str,
    old_ver: str,
    new_ver: str,
) -> ConfigUpgradeHookResult:
    migrated_reasons: list[str] = []
    hooks = BOT_CONFIG_UPGRADE_HOOKS + MODEL_CONFIG_UPGRADE_HOOKS

    for hook in hooks:
        if config_name not in hook.config_names:
            continue
        if not _version_in_upgrade_range(old_ver, hook.target_version, new_ver):
            continue

        hook_reasons = hook.migrate(data)
        for reason in hook_reasons:
            migrated_reasons.append(f"{hook.target_version}:{reason}")

    if config_name == "bot_config.toml" and _version_in_upgrade_range(old_ver, "8.16.18", new_ver):
        migrated_reasons.extend(f"8.16.18:{reason}" for reason in _group_talk_value_rules(data))

    reason = ",".join(migrated_reasons)
    return ConfigUpgradeHookResult(data=data, migrated=bool(migrated_reasons), reason=reason)
