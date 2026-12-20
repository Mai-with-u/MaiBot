"""群聊场景行为、提示词、提及识别、引用概率与人物画像候选。所有配置在使用时读取，保持热重载。"""

from typing import TYPE_CHECKING, List, Optional, Sequence, Set, Tuple
import re

from src.chat.message_receive.message import SessionMessage
from src.chat.utils.utils import _has_at_component_targeting_bot
from src.common.data_models.message_component_data_model import AtComponent, ReplyComponent
from src.common.logger import get_logger
from src.common.prompt_i18n import load_prompt
from src.common.utils.utils_config import ChatConfigUtils
from src.config.config import global_config
from src.config.official_configs import AttentionDriftConfig
from src.maisaka.memory.person_profile import (
    PersonProfileCandidate,
    build_at_candidate,
    build_reply_candidate,
    build_sender_candidate,
    messages_current_first,
)
from src.maisaka.turn_trigger.scheduler import MessageTurnScheduler

from .base import (
    ChatPromptProfile,
    ChatScene,
    DebounceMode,
    QuoteFrequency,
    detect_text_mention,
    localized_text,
    mention_context,
)
from .group_scheduling import GroupTurnScheduler

if TYPE_CHECKING:
    from src.maisaka.quote.counter import ReplyQuoteContext
    from src.maisaka.runtime import MaisakaHeartFlowChatting

logger = get_logger("chat_utils")


class GroupPromptProfile(ChatPromptProfile):
    def attention_text(self) -> str:
        return global_config.chat.reply_style.group_chat_prompt

    def attention_drift_config(self) -> AttentionDriftConfig:
        return global_config.experimental.group_attention_drift

    def query_memory_rule(self) -> str:
        return load_prompt("planner_memory_group").strip()

    def update_group_cardname(self, current: str, incoming: str) -> str:
        return incoming or current

    def group_cardname_notice(self, cardname: str, bot_name: str, skip_same: bool) -> str:
        if not cardname or (skip_same and cardname == bot_name):
            return ""
        return localized_text(
            {
                "zh-CN": f"你在本群的昵称是“{cardname}”。",
                "en-US": f'Your nickname in this group is "{cardname}".',
                "ja-JP": f"このグループでのあなたのニックネームは「{cardname}」です。",
            }
        )

    def select_chat_reply_template(self, *, self_reply: bool, mai_replier: bool) -> str:
        # 专用模板沿用 Mai Replier 的训练文案。
        return "reply_group_mai_replier" if mai_replier else "reply_group"


def quote_probability(
    *,
    text_length: int,
    previous_sender_self: bool,
    previous_seconds: float,
    frequency: QuoteFrequency,
    target_distance: int,
) -> float:
    """八类基础概率乘以频率档位和目标距离系数。"""
    if target_distance < 0:
        raise ValueError("引用目标距离不能为负数")
    if frequency == "never":
        return 0.0
    if frequency not in ("occasionally", "often"):
        raise ValueError(f"未知的群聊引用频率：{frequency}")
    if text_length == 0:
        if previous_sender_self:
            probability = 0.005913471588878362 if previous_seconds <= 3 else 0.013812173277286514
        else:
            # 前一分钟是否有人发言，等价于上一条发言距今是否不超过60秒。
            probability = 0.025472825783009516 if previous_seconds <= 60 else 0.0108627046866078
    elif previous_sender_self:
        probability = 0.011765162067321502 if previous_seconds <= 3 else 0.07760369512696548
    else:
        probability = 0.20934408508581265 if text_length <= 50 else 0.08614950202149084
    if target_distance == 0:
        distance_multiplier = 0.5
    elif target_distance <= 2:
        distance_multiplier = 1.0
    elif target_distance <= 5:
        distance_multiplier = 1.1
    else:
        distance_multiplier = 1.5
    return min(1.0, probability * (2 if frequency == "often" else 1) * distance_multiplier)


def collect_person_profiles(
    anchor_message: SessionMessage,
    pending_messages: Optional[Sequence[SessionMessage]],
    *,
    max_profiles: int,
) -> List[PersonProfileCandidate]:
    """群聊人物画像候选：最近发言者、@ 对象与回复对象。"""
    limit = max(1, int(max_profiles or 1))
    candidates: List[PersonProfileCandidate] = []
    seen_person_ids: Set[str] = set()

    def add(candidate: Optional[PersonProfileCandidate]) -> bool:
        if candidate is None or candidate.person_id in seen_person_ids:
            return len(candidates) >= limit
        seen_person_ids.add(candidate.person_id)
        candidates.append(candidate)
        return len(candidates) >= limit

    for message in messages_current_first(anchor_message, pending_messages):
        if add(build_sender_candidate(message, "recent_speaker")):
            break
        for component in message.raw_message.components:
            if isinstance(component, AtComponent):
                if add(build_at_candidate(message, component)):
                    break
            elif isinstance(component, ReplyComponent) and component.target_message_sender_id:
                if add(build_reply_candidate(message, component)):
                    break
        if len(candidates) >= limit:
            break

    return candidates[:limit]


def detect_mentions(message: SessionMessage) -> Tuple[bool, bool, float]:
    """群聊提及识别：适配器标记、结构化 @、文本 @ 与群聊触发开关。"""
    context = mention_context(message)
    text, platform, current_accounts = context.text, context.platform, context.current_accounts
    reply_probability = 0.0
    is_at = False
    is_mentioned = False

    # 1) 直接的 additional_config 标记
    add_cfg = message.message_info.additional_config or {}
    if isinstance(add_cfg, dict):
        if add_cfg.get("at_bot") or add_cfg.get("is_mentioned"):
            is_mentioned = True
            if add_cfg.get("at_bot"):
                is_at = True
            # 当提供数值型 is_mentioned 时，当作概率提升；布尔提及标记只负责标记命中。
            raw_mention_boost = add_cfg.get("is_mentioned")
            if raw_mention_boost not in (None, "") and not isinstance(raw_mention_boost, bool):
                reply_probability = float(raw_mention_boost)

    # 2) 已经在上游设置过的 message.is_at / message.is_mentioned
    if message.is_at:
        is_at = True
        is_mentioned = True
    if message.is_mentioned:
        is_mentioned = True

    # 3) 结构化 @ 组件检测。处理后的文本可能只剩群名片，不能依赖文本里的显示名判断。
    if not is_at and _has_at_component_targeting_bot(message, platform):
        is_at = True
        is_mentioned = True

    # 4) 统一的 @ 检测逻辑
    if current_accounts and not is_at and not is_mentioned:
        for current_account in current_accounts:
            pattern = (
                rf"@<(.+?):{re.escape(current_account)}>"
                if platform == "qq"
                else rf"@{re.escape(current_account)}(\b|$)"
            )
            if re.search(pattern, text, flags=re.IGNORECASE):
                is_at = True
                is_mentioned = True
                break

    is_mentioned = detect_text_mention(context, is_mentioned)

    # 5) 概率设置
    reply_timing_config = global_config.chat.reply_timing
    if is_at and reply_timing_config.inevitable_at_reply:
        reply_probability = 1.0
        logger.debug("被@，回复概率设置为100%")
    elif is_mentioned and reply_timing_config.mentioned_bot_reply:
        reply_probability = max(reply_probability, 1.0)
        logger.debug("被提及，回复概率设置为100%")

    return is_mentioned, is_at, reply_probability


class GroupChatScene(ChatScene):
    is_group = True
    silent_reason = "查看频率为 0"
    prompts = GroupPromptProfile()

    def create_scheduler(self, runtime: "MaisakaHeartFlowChatting") -> MessageTurnScheduler:
        return GroupTurnScheduler(runtime)

    @property
    def max_context_size(self) -> int:
        return max(1, int(global_config.chat.max_context_size))

    @property
    def debounce_mode(self) -> DebounceMode:
        return global_config.chat.reply_timing.message_debounce_mode

    @property
    def quote_frequency(self) -> QuoteFrequency:
        return global_config.chat.reply_style.group_quote_frequency

    @property
    def allow_reply_at(self) -> bool:
        return global_config.chat.enable_reply_at

    def effective_reply_frequency(self, runtime: "MaisakaHeartFlowChatting") -> float:
        if runtime._is_focus_mode_active_for_current_chat():
            return 1.0
        if runtime._talk_frequency_adjust <= 0:
            return 0.0
        talk_value = ChatConfigUtils.get_talk_value(
            runtime.session_id, is_group_chat=True, chat_stream=runtime.chat_stream
        )
        if talk_value <= 0:
            return 0.0
        return max(0.0, talk_value * runtime._talk_frequency_adjust)

    def update_message_trigger(self, runtime: "MaisakaHeartFlowChatting", message: SessionMessage) -> None:
        detected_mentioned, detected_at, boost = self.detect_mentions(message)
        if detected_at:
            message.is_at = True
        if detected_mentioned:
            message.is_mentioned = True
        if runtime._focus_group is not None:
            return
        timing = global_config.chat.reply_timing
        should_force = (
            boost >= 1.0
            or (message.is_at and timing.inevitable_at_reply)
            or (message.is_mentioned and timing.mentioned_bot_reply)
        )
        if should_force and (message.is_at or message.is_mentioned):
            runtime._arm_forced_turn(message, is_at=message.is_at, is_mentioned=message.is_mentioned)

    def finish_debounce(self, runtime: "MaisakaHeartFlowChatting", message: SessionMessage, reason: str) -> str:
        return reason

    def allows_focus(self, session_id: str) -> bool:
        return True

    def allows_memory_from(self, source_is_group: bool) -> bool:
        return source_is_group or global_config.a_memorix.integration.heuristic_memory_private_to_group_enabled

    def quote_probability(
        self, context: "ReplyQuoteContext", bot_user_id: str, text: str, frequency: QuoteFrequency
    ) -> float:
        target_distance = context.target_distance
        if target_distance is None:
            raise ValueError("引用目标距离缺失")
        return quote_probability(
            text_length=len(text.strip()),
            previous_sender_self=context.previous_sender_id == bot_user_id,
            previous_seconds=context.previous_seconds,
            target_distance=target_distance,
            frequency=frequency,
        )

    def collect_person_profiles(
        self,
        anchor_message: SessionMessage,
        pending_messages: Optional[Sequence[SessionMessage]],
        *,
        max_profiles: int,
    ) -> List[PersonProfileCandidate]:
        return collect_person_profiles(anchor_message, pending_messages, max_profiles=max_profiles)

    def detect_mentions(self, message: SessionMessage) -> Tuple[bool, bool, float]:
        return detect_mentions(message)
