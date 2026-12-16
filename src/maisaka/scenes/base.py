"""聊天场景的行为边界、通用提示词配置与文本提及识别；共享引擎只依赖此接口。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Dict, List, Literal, Optional, Sequence, Tuple
import re

from src.chat.message_receive.message import SessionMessage
from src.common.i18n import get_locale
from src.common.prompt_i18n import load_prompt
from src.config.config import global_config
from src.config.official_configs import AttentionDriftConfig
from src.maisaka.attention_drift import render_attention_drift_prompt
from src.services.bot_account_service import get_bot_accounts

if TYPE_CHECKING:
    from src.maisaka.memory.person_profile import PersonProfileCandidate
    from src.maisaka.quote.counter import ReplyQuoteContext
    from src.maisaka.runtime import MaisakaHeartFlowChatting
    from src.maisaka.turn_trigger.scheduler import MessageTurnScheduler

DebounceMode = Literal["off", "fast", "natural", "steady"]
QuoteFrequency = Literal["never", "occasionally", "often"]


def localized_text(texts: Dict[str, str]) -> str:
    return texts.get(get_locale(), texts["zh-CN"])


class ChatPromptProfile:
    """共享渲染格式，不决定群聊或私聊配置。"""

    def attention_text(self) -> str:
        return ""

    def attention_drift_config(self) -> Optional[AttentionDriftConfig]:
        return None

    def attention_drift_block(self) -> str:
        config = self.attention_drift_config()
        return "" if config is None else render_attention_drift_prompt(config)

    def planner_attention_block(self) -> str:
        text = self.attention_text().strip()
        return text + "\n" if text else ""

    def replyer_attention_block(self, extra_prompt: str) -> str:
        lines = []
        if text := self.attention_text().strip():
            lines.append(text)
        if extra_prompt := extra_prompt.strip():
            lines.append(extra_prompt)
        prefix = localized_text(
            {
                "zh-CN": "在该聊天中的部分背景信息如下，",
                "en-US": "Some background information for this chat follows: ",
                "ja-JP": "このチャットの背景情報は以下のとおりです。",
            }
        )
        return prefix + "\n".join(lines) + "\n" if lines else ""

    def select_planner_template(self, *, passive_replyer: bool) -> str:
        return "planner_passive_group" if passive_replyer else "planner_default_group"

    def select_chat_reply_template(self, *, self_reply: bool, mai_replier: bool) -> str:
        raise ValueError("回复模板选择需要已绑定的聊天场景")

    def query_memory_rule(self) -> str:
        return ""

    def update_group_cardname(self, current: str, incoming: str) -> str:
        return ""

    def group_cardname_notice(self, cardname: str, bot_name: str, skip_same: bool) -> str:
        return ""


class UnscopedPromptProfile(ChatPromptProfile):
    """CLI/未绑定会话不注入群聊或私聊设置；保留通用记忆检索提示。"""

    def query_memory_rule(self) -> str:
        return load_prompt("planner_memory_private").strip()


@dataclass(frozen=True)
class MentionContext:
    text: str
    platform: str
    current_accounts: List[str]
    keywords: List[str]


def mention_context(message: SessionMessage) -> MentionContext:
    platform = message.platform.strip().lower()
    return MentionContext(
        text=message.processed_plain_text or "",
        platform=platform,
        current_accounts=list(get_bot_accounts(platform)),
        keywords=[global_config.bot.nickname] + global_config.bot.alias_names,
    )


_REPLY_SELF_HALFWIDTH_RE = re.compile(r"\[回复 [^\[\]\n]+\(你\)：")
_REPLY_SELF_FULLWIDTH_RE = re.compile(r"\[回复 [^\[\]\n]+（你）：")
_AT_FULLWIDTH_RE = re.compile(r"@([^@\n（）]+)（\d+）")
_AT_ANGLE_RE = re.compile(r"@<([^<>\n:]+):\d+>")
_REPLY_STRIP_PAREN_RE = re.compile(r"\[回复 ([^\[\]\(\)\n]+)\((?:\d+|未知id|你)\)：([^\]\n]+)\]，说：")
_REPLY_STRIP_ANGLE_RE = re.compile(r"\[回复<([^<>\n:]+):\d+>：([^\]\n]+)\]，说：")


@lru_cache(maxsize=64)
def _compile_account_reply_patterns(account: str) -> Tuple[re.Pattern[str], re.Pattern[str]]:
    escaped = re.escape(account)
    return (
        re.compile(rf"\[回复 ([^\[\]\(\)\n]+)\({escaped}\)：([^\]\n]+)\]，说："),
        re.compile(rf"\[回复<([^<>\n:]+):{escaped}>：([^\]\n]+)\]，说："),
    )


def detect_text_mention(context: MentionContext, is_mentioned: bool) -> bool:
    text, current_accounts, keywords = context.text, context.current_accounts, context.keywords
    has_reply_prefix = "[回复" in text
    has_reply_suffix = "]，说：" in text
    # 统一的回复检测逻辑
    if not is_mentioned and has_reply_prefix:
        # 通用回复格式：包含 "(你)" 或 "（你）"
        if (
            ("(你)：" in text and _REPLY_SELF_HALFWIDTH_RE.search(text))
            or ("（你）：" in text and _REPLY_SELF_FULLWIDTH_RE.search(text))
        ):
            is_mentioned = True
        # ID 形式的回复检测
        elif current_accounts and has_reply_suffix:
            for current_account in current_accounts:
                if not current_account or current_account not in text:
                    continue
                paren_pattern, angle_pattern = _compile_account_reply_patterns(current_account)
                if paren_pattern.search(text) or angle_pattern.search(text):
                    is_mentioned = True
                    break

    # 名称/别名 提及（去除 @/回复标记后再匹配）
    if not is_mentioned and keywords:
        msg_content = text
        # 去除各种 @ 与 回复标记，避免误判
        if "@" in msg_content and "（" in msg_content:
            msg_content = _AT_FULLWIDTH_RE.sub("", msg_content)
        if "@<" in msg_content:
            msg_content = _AT_ANGLE_RE.sub("", msg_content)
        if "[回复 " in msg_content and "]，说：" in msg_content:
            msg_content = _REPLY_STRIP_PAREN_RE.sub("", msg_content)
        if "[回复<" in msg_content and "]，说：" in msg_content:
            msg_content = _REPLY_STRIP_ANGLE_RE.sub("", msg_content)
        for kw in keywords:
            if kw and kw in msg_content:
                is_mentioned = True
                break

    return is_mentioned


class ChatScene(ABC):
    is_group: bool
    silent_reason: str
    prompts: ChatPromptProfile

    @abstractmethod
    def create_scheduler(self, runtime: "MaisakaHeartFlowChatting") -> "MessageTurnScheduler": ...

    @property
    @abstractmethod
    def max_context_size(self) -> int: ...

    @property
    @abstractmethod
    def debounce_mode(self) -> DebounceMode: ...

    @property
    @abstractmethod
    def quote_frequency(self) -> QuoteFrequency: ...

    @property
    @abstractmethod
    def allow_reply_at(self) -> bool: ...

    @abstractmethod
    def effective_reply_frequency(self, runtime: "MaisakaHeartFlowChatting") -> float: ...

    @abstractmethod
    def update_message_trigger(self, runtime: "MaisakaHeartFlowChatting", message: SessionMessage) -> None: ...

    @abstractmethod
    def finish_debounce(self, runtime: "MaisakaHeartFlowChatting", message: SessionMessage, reason: str) -> str: ...

    @abstractmethod
    def allows_focus(self, session_id: str) -> bool: ...

    @abstractmethod
    def allows_memory_from(self, source_is_group: bool) -> bool: ...

    @abstractmethod
    def quote_probability(
        self, context: "ReplyQuoteContext", bot_user_id: str, text: str, frequency: QuoteFrequency
    ) -> float: ...

    @abstractmethod
    def collect_person_profiles(
        self,
        anchor_message: SessionMessage,
        pending_messages: Optional[Sequence[SessionMessage]],
        *,
        max_profiles: int,
    ) -> List["PersonProfileCandidate"]: ...

    @abstractmethod
    def detect_mentions(self, message: SessionMessage) -> Tuple[bool, bool, float]: ...
