from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

import time

from src.common.logger import get_logger
from src.config.config import global_config
from src.config.official_configs import (
    LearningItem,
    PrivateReplyPauseRule,
    TalkRulesItem,
    TargetItem,
    get_active_talk_rule_group,
)

if TYPE_CHECKING:
    from src.chat.message_receive.chat_manager import BotChatSession
    from src.common.database.database_model import ChatSession

logger = get_logger("config_utils")


class ExpressionConfigUtils:
    @staticmethod
    def _find_expression_config_item(session_id: Optional[str] = None):
        return ChatConfigUtils.find_learning_config_item(global_config.expression.learning_list, session_id)

    @staticmethod
    def get_expression_config_for_chat(session_id: Optional[str] = None) -> tuple[bool, bool]:
        # sourcery skip: use-next
        """
        根据聊天会话 ID 获取表达配置。

        Args:
            session_id: 聊天会话 ID，格式为哈希值

        Returns:
            tuple: (是否使用表达, 是否学习表达)
        """
        config_item = ExpressionConfigUtils._find_expression_config_item(session_id)
        if config_item is None:
            return True, True

        return (
            config_item.use,
            config_item.learn,
        )


class JargonConfigUtils:
    @staticmethod
    def get_target_session_ids_with_wildcards(target_item) -> set[str]:
        """获取黑话配置目标对应的已知真实聊天流 ID，允许 platform/item_id 使用 * 通配。"""
        return ChatConfigUtils.get_target_session_ids_with_wildcards(target_item)

    @staticmethod
    def _find_jargon_config_item(session_id: Optional[str] = None):
        return ChatConfigUtils.find_learning_config_item(global_config.jargon.learning_list, session_id)

    @staticmethod
    def get_jargon_config_for_chat(session_id: Optional[str] = None) -> tuple[bool, bool]:
        """根据聊天会话 ID 获取黑话使用与学习开关。"""
        config_item = JargonConfigUtils._find_jargon_config_item(session_id)
        if config_item is None:
            return True, True
        return config_item.use, config_item.learn

    @staticmethod
    def resolve_jargon_group_scope(session_id: Optional[str]) -> tuple[set[str], bool]:
        """解析当前会话可共享黑话的会话范围，以及是否命中全平台全目标通配。"""
        from src.services.sharing_group_service import resolve_scope

        return resolve_scope(session_id, "jargon")


class ChatConfigUtils:
    @staticmethod
    def get_chat_prompt_for_chat(session_id: str, is_group_chat: Optional[bool]) -> str:
        """根据聊天流 ID 获取匹配的额外 Prompt，允许同一聊天流配置多条。"""
        prompt_contents = ChatConfigUtils.get_chat_prompts_for_chat(session_id, is_group_chat)
        if not prompt_contents:
            return ""

        logger.debug(f"匹配到 {len(prompt_contents)} 条聊天额外 Prompt: session_id={session_id}")
        return "\n".join(prompt_contents)

    @staticmethod
    def get_chat_prompts_for_chat(session_id: str, is_group_chat: Optional[bool]) -> List[str]:
        """根据聊天流 ID 获取匹配的额外 Prompt 列表，允许同一聊天流配置多条。"""
        if not session_id or not global_config.chat.reply_style.chat_prompts:
            return []

        chat = ChatConfigUtils._get_existing_chat_stream(session_id)
        if chat is None or (is_group_chat is not None and chat.is_group_session != is_group_chat):
            return []
        return ChatConfigUtils.get_chat_prompts_for_stream(chat)

    @staticmethod
    def get_chat_prompts_for_stream(chat: "BotChatSession") -> List[str]:
        """用已解析的聊天流匹配当前配置，按原顺序返回额外 Prompt。"""
        prompts = global_config.chat.reply_style.chat_prompts
        if not prompts:
            return []
        platform = chat.platform.strip()
        target_id = chat.group_id if chat.is_group_session else chat.user_id
        if not target_id:
            return []
        target_id = target_id.strip()
        chat_type = "group" if chat.is_group_session else "private"
        return [
            content
            for item in prompts
            if item.rule_type == chat_type
            and item.platform.strip() == platform
            and item.item_id.strip() == target_id
            and (content := item.prompt.strip())
        ]

    @staticmethod
    def _target_values(
        target_item: Union[LearningItem, TargetItem, TalkRulesItem, Dict[str, Any]],
    ) -> Tuple[str, str, str]:
        if isinstance(target_item, dict):
            platform = str(target_item.get("platform") or "").strip()
            item_id = str(target_item.get("item_id") or "").strip()
            rule_type = str(target_item.get("type") or target_item.get("rule_type") or "").strip()
            return platform, item_id, rule_type

        rule_type = target_item.type if isinstance(target_item, LearningItem) else target_item.rule_type
        return target_item.platform.strip(), target_item.item_id.strip(), rule_type

    @staticmethod
    def _learning_target_values(target_item) -> tuple[str, str, str]:
        """读取 learning_list 规则目标；platform/item_id 的 * 与留空等价，都表示该层级的默认值。"""
        platform, item_id, rule_type = ChatConfigUtils._target_values(target_item)
        return (
            "" if platform == "*" else platform,
            "" if item_id == "*" else item_id,
            rule_type,
        )

    @staticmethod
    def is_default_target(target_item) -> bool:
        """判断配置目标是否是 learning_list 的全局默认项。"""
        platform, item_id, _ = ChatConfigUtils._learning_target_values(target_item)
        return not platform and not item_id

    @staticmethod
    def is_platform_default_target(target_item) -> bool:
        """判断配置目标是否是 learning_list 的平台默认项。"""
        platform, item_id, _ = ChatConfigUtils._learning_target_values(target_item)
        return bool(platform and not item_id)

    @staticmethod
    def find_learning_config_item(learning_list, session_id: Optional[str] = None):
        """
        在 learning_list 中查找当前聊天流命中的规则，越具体越优先：
        指定聊天流 > 平台默认 > 全局默认。
        """
        if not learning_list:
            return None

        chat_type = ""
        chat_stream = ChatConfigUtils._get_existing_chat_stream(session_id) if session_id else None
        if chat_stream is not None:
            is_group_chat = chat_stream.is_group_session
            chat_type = "group" if is_group_chat else "private"
            chat_platform = chat_stream.platform.strip()
            chat_target_id = ((chat_stream.group_id if is_group_chat else chat_stream.user_id) or "").strip()

            any_platform_item = None
            platform_default_item = None
            for config_item in learning_list:
                platform, item_id, rule_type = ChatConfigUtils._learning_target_values(config_item)
                if rule_type != chat_type:
                    continue
                if item_id:
                    if item_id != chat_target_id:
                        continue
                    # 平台与聊天流 ID 都精确命中时最具体，直接返回
                    if platform == chat_platform:
                        return config_item
                    if not platform and any_platform_item is None:
                        any_platform_item = config_item
                elif platform and platform == chat_platform and platform_default_item is None:
                    platform_default_item = config_item

            if any_platform_item is not None:
                return any_platform_item
            if platform_default_item is not None:
                return platform_default_item

        # 全局默认：优先取聊天类型一致的一条，否则取第一条
        default_item = None
        for config_item in learning_list:
            platform, item_id, rule_type = ChatConfigUtils._learning_target_values(config_item)
            if platform or item_id:
                continue
            if chat_type and rule_type == chat_type:
                return config_item
            if default_item is None:
                default_item = config_item

        return default_item

    @staticmethod
    def is_wildcard_target(target_item) -> bool:
        """判断配置目标是否包含 platform/item_id 通配符。"""
        platform, item_id, _ = ChatConfigUtils._target_values(target_item)
        return platform == "*" or item_id == "*"

    @staticmethod
    def _get_chat_stream(session_id: str) -> Optional["BotChatSession"]:
        from src.chat.message_receive.chat_manager import chat_manager

        return chat_manager.get_session_by_session_id(session_id)

    @staticmethod
    def _get_existing_chat_stream(session_id: str) -> Optional["BotChatSession"]:
        from src.chat.message_receive.chat_manager import chat_manager

        return chat_manager.get_existing_session_by_session_id(session_id)

    @staticmethod
    def resolve_existing_session_ids(platform: str, item_id: str, rule_type: str) -> set[str]:
        """按配置目标解析系统已知的真实聊天流 ID。"""

        from src.chat.message_receive.chat_manager import chat_manager

        return chat_manager.resolve_session_ids_by_target(
            platform=platform,
            target_id=item_id,
            chat_type=rule_type,
        )

    @staticmethod
    def get_target_session_ids_with_wildcards(target_item) -> set[str]:
        """获取配置目标对应的已知真实聊天流 ID，允许 platform/item_id 使用 * 通配。"""
        from src.chat.message_receive.chat_manager import chat_manager

        platform, item_id, rule_type = ChatConfigUtils._target_values(target_item)
        return chat_manager.resolve_session_ids_by_rule(platform=platform, target_id=item_id, chat_type=rule_type)

    @staticmethod
    def target_matches_session(
        target_item: TargetItem, session_id: str, is_group_chat: Optional[bool] = None, *, allow_wildcards: bool = False
    ) -> bool:
        """判断配置目标是否命中当前聊天流，通配规则只匹配已加载的会话。"""
        platform, item_id, rule_type = ChatConfigUtils._target_values(target_item)
        if not session_id or not platform or not item_id or rule_type not in {"group", "private"}:
            return False

        is_group = rule_type == "group"
        if is_group_chat is not None and is_group_chat != is_group:
            return False

        wildcard = allow_wildcards and (platform == "*" or item_id == "*")
        chat = (
            ChatConfigUtils._get_chat_stream(session_id)
            if wildcard
            else ChatConfigUtils._get_existing_chat_stream(session_id)
        )
        if chat is None or chat.is_group_session != is_group:
            return False

        target_id = chat.group_id if is_group else chat.user_id
        if not target_id:
            return False
        return (platform == chat.platform.strip() or (allow_wildcards and platform == "*")) and (
            item_id == target_id.strip() or (allow_wildcards and item_id == "*")
        )

    @staticmethod
    def target_matches_session_with_wildcards(
        target_item: TargetItem, session_id: str, is_group_chat: Optional[bool] = None
    ) -> bool:
        """判断配置目标是否命中当前聊天流，允许 platform/item_id 使用 * 通配。"""
        return ChatConfigUtils.target_matches_session(target_item, session_id, is_group_chat, allow_wildcards=True)

    @staticmethod
    def get_target_session_ids(target_item) -> set[str]:
        """获取配置目标对应的已知真实聊天流 ID。"""
        platform, item_id, rule_type = ChatConfigUtils._target_values(target_item)
        if not platform or not item_id:
            return set()

        return ChatConfigUtils.resolve_existing_session_ids(platform, item_id, rule_type)

    @staticmethod
    def find_private_reply_pause_rule(session_id: Optional[str]) -> Optional[PrivateReplyPauseRule]:
        """只匹配已存在私聊的具体平台和用户，不使用旧频率规则。"""
        if not session_id:
            return None
        chat_stream = ChatConfigUtils._get_chat_stream(session_id)
        if chat_stream is None or chat_stream.is_group_session:
            return None
        return next(
            (
                rule
                for rule in global_config.chat.reply_timing.private_reply_pause_rules
                if rule.platform == chat_stream.platform and rule.item_id == chat_stream.user_id
            ),
            None,
        )

    @staticmethod
    def is_private_reply_paused(session_id: Optional[str]) -> bool:
        """返回单个私聊覆盖后的暂停状态；没有覆盖时跟随全局开关。"""
        rule = ChatConfigUtils.find_private_reply_pause_rule(session_id)
        return rule.paused if rule is not None else global_config.chat.reply_timing.private_reply_paused

    @staticmethod
    def get_talk_value(
        session_id: Optional[str], is_group_chat: Optional[bool] = None, *, chat_stream: Optional["BotChatSession"] = None
    ) -> float:
        """已持有聊天流的运行时直接匹配规则。仅按 ID 查询时可能访问数据库。"""
        reply_timing = global_config.chat.reply_timing
        result = reply_timing.talk_value
        rules = get_active_talk_rule_group(reply_timing.talk_rule_groups).rules
        if is_group_chat and not rules:
            return result

        if chat_stream is None and session_id:
            chat_stream = ChatConfigUtils._get_existing_chat_stream(session_id)
        if is_group_chat is False or (is_group_chat is None and chat_stream is not None and not chat_stream.is_group_session):
            return 0.0 if ChatConfigUtils.is_private_reply_paused(session_id) else 1.0
        local_time = time.localtime()
        now_min = local_time.tm_hour * 60 + local_time.tm_min

        matched_rules = []
        for rule in rules:
            if not rule.enabled:
                continue
            target_priority = ChatConfigUtils._talk_rule_target_priority(rule, session_id, chat_stream)
            if target_priority is None:
                continue
            matched_rules.append((rule, target_priority))

        matched_value = ChatConfigUtils._select_talk_rule_value(matched_rules, now_min)
        if matched_value is not None:
            return matched_value
        return result  # 如果没有任何规则生效，返回默认值

    @staticmethod
    def _talk_rule_target_priority(
        rule: TalkRulesItem, session_id: Optional[str], chat: Optional[Union["BotChatSession", "ChatSession"]]
    ) -> Optional[int]:
        if rule.rule_type != "group":
            return None
        platform = rule.platform.strip()
        item_id = rule.item_id.strip()
        if not platform and not item_id:
            return 1

        has_wildcard = platform == "*" or item_id == "*"
        if not session_id:
            if has_wildcard and platform in {"", "*"} and item_id in {"", "*"}:
                return 4
            return None
        if chat is None or not chat.group_id:
            return None

        chat_stream_platform = chat.platform.strip()
        chat_stream_target_id = chat.group_id.strip()
        platform_matches = not platform or platform == "*" or chat_stream_platform == platform
        item_matches = not item_id or item_id == "*" or chat_stream_target_id == item_id
        if not platform_matches or not item_matches:
            return None

        if platform and item_id and not has_wildcard:
            return 5
        if has_wildcard:
            return 4
        return 3

    @staticmethod
    def _talk_rule_time_priority(rule_time: str, now_min: int) -> Optional[int]:
        if not rule_time:
            return 1
        if rule_time == "*":
            return 3

        parsed_range = ChatConfigUtils.parse_range(rule_time)
        if not parsed_range:
            return None
        start_min, end_min = parsed_range
        if start_min <= end_min:
            return 2 if start_min <= now_min <= end_min else None
        return 2 if now_min >= start_min or now_min <= end_min else None

    @staticmethod
    def _select_talk_rule_value(rules: List[Tuple[TalkRulesItem, int]], now_min: int) -> Optional[float]:
        selected_priority = (0, 0)
        selected_value: Optional[float] = None

        for rule, target_priority in rules:
            time_priority = ChatConfigUtils._talk_rule_time_priority(rule.time.strip(), now_min)
            if time_priority is None:
                continue
            priority = (target_priority, time_priority)
            if priority <= selected_priority:
                continue
            selected_priority = priority
            selected_value = rule.value

        return selected_value

    @staticmethod
    def parse_range(range_str: str) -> Optional[tuple[int, int]]:
        """解析 "HH:MM-HH:MM" 到 (start_min, end_min)。"""
        try:
            start_str, end_str = [s.strip() for s in range_str.split("-")]
            sh, sm = [int(x) for x in start_str.split(":")]
            eh, em = [int(x) for x in end_str.split(":")]
            return sh * 60 + sm, eh * 60 + em
        except ValueError:
            return None


class AMemorixConfigUtils:
    @staticmethod
    def get_shared_memory_session_ids(session_id: Optional[str]) -> set[str]:
        """获取与当前聊天流共享长期记忆检索范围的真实聊天流 ID。"""
        from src.services.sharing_group_service import resolve_scope

        return resolve_scope(session_id, "memory")[0]
