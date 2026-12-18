"""私聊场景行为、提示词、提及识别、引用概率、人物画像候选与调度。"""

from typing import TYPE_CHECKING, List, Optional, Sequence, Tuple
import math
import time

from src.chat.message_receive.message import SessionMessage
from src.common.prompt_i18n import load_prompt
from src.common.utils.utils_config import ChatConfigUtils
from src.config.config import global_config
from src.config.official_configs import AttentionDriftConfig
from src.maisaka.memory.person_profile import PersonProfileCandidate, build_sender_candidate
from src.maisaka.turn_trigger.gates import TurnGateResult
from src.maisaka.turn_trigger.messages import filter_external_messages
from src.maisaka.turn_trigger.scheduler import MessageTurnScheduler

from .base import (
    ChatPromptProfile,
    ChatScene,
    DebounceMode,
    QuoteFrequency,
    detect_text_mention,
    mention_context,
)

if TYPE_CHECKING:
    from src.maisaka.quote.counter import ReplyQuoteContext
    from src.maisaka.runtime import MaisakaHeartFlowChatting


class PrivatePromptProfile(ChatPromptProfile):
    def attention_text(self) -> str:
        return global_config.chat.reply_style.private_chat_prompts

    def attention_drift_config(self) -> AttentionDriftConfig:
        return global_config.experimental.private_attention_drift

    def query_memory_rule(self) -> str:
        return load_prompt("planner_memory_private").strip()

    def select_planner_template(self, *, passive_replyer: bool) -> str:
        return "planner_passive_private" if passive_replyer else "planner_default_private"

    def select_chat_reply_template(self, *, self_reply: bool, mai_replier: bool) -> str:
        if mai_replier:
            return "reply_private_followup_mai_replier" if self_reply else "reply_private_mai_replier"
        return "reply_private_followup" if self_reply else "reply_private"


def private_quote_probability(
    *,
    text_length: int,
    previous_sender_self: bool,
    previous_seconds: float,
    previous_burst: int,
    target_distance: int,
    frequency: QuoteFrequency,
) -> float:
    """私聊固定公式，距离参数为中间隔的消息数。

    群聊上下文共用零基距离；转成公式中的往前第几条后，最多按第32条计算，
    避免超出拟合窗口继续外推。系数来自离线AI弱标签试验，不在线更新。
    """
    if target_distance < 0:
        raise ValueError("引用目标距离不能为负数")
    if frequency == "never":
        return 0.0
    if frequency not in ("occasionally", "often"):
        raise ValueError(f"未知的私聊引用频率：{frequency}")
    z = -4.176576611204103
    if previous_sender_self:
        z += -2.0390866101745555 if previous_seconds <= 3 else 0.407259409803155
    else:
        z += 0.6811570734750046 * math.log2(max(1, min(previous_burst, 16)))
    if text_length == 0:
        z -= 3.4527659205203576
    z += 0.521800209819322 * math.log2(min(target_distance + 1, 32))
    probability = 1 / (1 + math.exp(-z))
    return min(1.0, probability * (2 if frequency == "often" else 1))


def collect_person_profiles(
    anchor_message: SessionMessage,
    pending_messages: Optional[Sequence[SessionMessage]],
    *,
    max_profiles: int,
) -> List[PersonProfileCandidate]:
    """私聊人物画像只取当前对话用户。"""
    candidate = build_sender_candidate(anchor_message, "private_current_user")
    return [candidate] if candidate is not None else []


def detect_mentions(message: SessionMessage) -> Tuple[bool, bool, float]:
    """私聊只识别对话中的提及，不读取群聊 @ 与概率开关。"""
    # 适配器的显式提及和数值提升继续兼容，但 at_bot 不代表私聊 @。
    add_cfg = message.message_info.additional_config or {}
    mentioned = bool(message.is_mentioned)
    probability = 0.0
    if isinstance(add_cfg, dict) and add_cfg.get("is_mentioned"):
        mentioned = True
        raw_boost = add_cfg["is_mentioned"]
        # 数值型标记是概率提升；布尔标记只表示命中。
        if not isinstance(raw_boost, bool):
            probability = float(raw_boost)
    mentioned = detect_text_mention(mention_context(message), mentioned)
    return mentioned, False, probability


class PrivateTurnScheduler(MessageTurnScheduler):
    """私聊调度：消息唤醒与直接放行，不维护群聊频率额度及退避。"""

    def _evaluate_scene(self, pending_count: int, frequency: float) -> TurnGateResult:
        runtime = self._runtime
        if runtime._has_forced_turn_trigger():
            return TurnGateResult(decision="trigger", detail=f"调度=强制触发 频率={frequency:.3f}")
        messages = filter_external_messages(
            runtime.message_cache[runtime._last_processed_index :],
            log_prefix=runtime.log_prefix,
        )
        if not messages:
            runtime._fixed_message_debouncer.consume()
            return TurnGateResult(decision="wait", detail="没有新的外部消息 判定=等待更多消息")
        # 私聊里每条消息都是对麦麦说的，不设概率门控。
        return TurnGateResult(decision="trigger", detail="私聊不设动态门控 判定=进入Planner")


class PrivateChatScene(ChatScene):
    is_group = False
    silent_reason = "私聊回复已暂停"
    prompts = PrivatePromptProfile()

    def create_scheduler(self, runtime: "MaisakaHeartFlowChatting") -> MessageTurnScheduler:
        return PrivateTurnScheduler(runtime)

    @property
    def max_context_size(self) -> int:
        return max(1, int(global_config.chat.max_private_context_size))

    @property
    def debounce_mode(self) -> DebounceMode:
        return global_config.chat.reply_timing.private_message_debounce_mode

    @property
    def quote_frequency(self) -> QuoteFrequency:
        return global_config.chat.reply_style.private_quote_frequency

    @property
    def allow_reply_at(self) -> bool:
        return False

    def effective_reply_frequency(self, runtime: "MaisakaHeartFlowChatting") -> float:
        # 私聊只使用暂停开关，忽略旧频率、动态频率规则与插件频率倍率。
        return 0.0 if ChatConfigUtils.is_private_reply_paused(runtime.session_id) else 1.0

    def update_message_trigger(self, runtime: "MaisakaHeartFlowChatting", message: SessionMessage) -> None:
        mentioned, _, _ = self.detect_mentions(message)
        # 私聊没有 @ 触发；提及独立于群聊开关，用于立即结束等待。
        message.is_at = False
        message.is_mentioned = mentioned
        if mentioned and runtime._focus_group is None:
            runtime._arm_forced_turn(message, is_at=False, is_mentioned=True)

    def finish_debounce(self, runtime: "MaisakaHeartFlowChatting", message: SessionMessage, reason: str) -> str:
        if message.is_mentioned:
            runtime._fixed_message_debouncer.finish(now=time.monotonic())
            return "私聊提及，立即结束防抖等待"
        return reason

    def allows_focus(self, session_id: str) -> bool:
        return (
            global_config.experimental.focus_on_private
            and not ChatConfigUtils.is_private_reply_paused(session_id)
        )

    def allows_memory_from(self, source_is_group: bool) -> bool:
        return not source_is_group or global_config.a_memorix.integration.heuristic_memory_group_to_private_enabled

    def quote_probability(
        self, context: "ReplyQuoteContext", bot_user_id: str, text: str, frequency: QuoteFrequency
    ) -> float:
        target_distance = context.target_distance
        if target_distance is None:
            raise ValueError("引用目标距离缺失")
        return private_quote_probability(
            text_length=len(text.strip()),
            previous_sender_self=context.previous_sender_id == bot_user_id,
            previous_seconds=context.previous_seconds,
            target_distance=target_distance,
            frequency=frequency,
            previous_burst=context.previous_burst,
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
