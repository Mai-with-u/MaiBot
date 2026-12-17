"""聊天场景的行为边界、通用提示词配置与文本提及识别；共享引擎只依赖此接口。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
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


_AT_FULLWIDTH_RE = re.compile(r"@([^@\n（）]+)（\d+）")
_AT_ANGLE_RE = re.compile(r"@<([^<>\n:]+):\d+>")


def _has_self_reply(text: str) -> bool:
    """线性检测 `[回复 ...(你)：` 与 `[回复 ...（你）：`，允许昵称含方括号/括号。"""
    if "[回复 " not in text:
        return False
    if "(你)：" not in text and "（你）：" not in text:
        return False
    for line in text.splitlines():
        pos = 0
        line_len = len(line)
        while pos < line_len:
            start = line.find("[回复 ", pos)
            if start == -1:
                break
            content_start = start + 4
            reply_end = line.find("]，说：", content_start)
            search_end = reply_end if reply_end != -1 else line_len
            first_colon = line.find("：", content_start, search_end)
            if first_colon != -1:
                header_prefix = line[content_start : first_colon + 1]
                if header_prefix.endswith("(你)：") or header_prefix.endswith("（你）："):
                    return True
            if reply_end != -1:
                pos = reply_end + 4
            elif first_colon != -1:
                pos = first_colon + 1
            else:
                break
    return False


def _parse_reply_header(
    text: str,
    start: int,
    reply_end: int,
) -> Tuple[Optional[Tuple[str, str]], int]:
    """解析回复块头部，返回 `((kind, account) | None, next_search_pos)`。"""
    if text.startswith("[回复 ", start):
        header_start = start + 4
        half_sep = text.find(")：", header_start, reply_end)
        full_sep = text.find("）：", header_start, reply_end)
        if half_sep == -1 and full_sep == -1:
            return None, reply_end + 4
        if half_sep != -1 and (full_sep == -1 or half_sep < full_sep):
            sep_pos = half_sep
            open_char = "("
            only_self = False
        else:
            sep_pos = full_sep
            open_char = "（"
            only_self = True
        if sep_pos + 2 >= reply_end:
            return None, reply_end + 4
        open_pos = text.rfind(open_char, header_start, sep_pos)
        if open_pos == -1:
            return None, sep_pos + 2
        if open_pos == header_start:
            return None, open_pos + 1
        account = text[open_pos + 1 : sep_pos]
        if account and (not only_self or account == "你") and "(" not in account and ")" not in account:
            return ("paren", account), reply_end + 4
        return None, sep_pos + 2

    if text.startswith("[回复<", start):
        header_start = start + 4
        close_angle = text.find(">：", header_start, reply_end)
        if close_angle == -1 or close_angle + 2 >= reply_end:
            return None, reply_end + 4
        header = text[header_start:close_angle]
        if "<" in header or ">" in header:
            inner_reply = text.rfind("[回复<", header_start, close_angle)
            return None, inner_reply if inner_reply != -1 else close_angle + 2
        sep = header.rfind(":")
        if sep <= 0 or sep >= len(header) - 1:
            return None, close_angle + 2
        account = header[sep + 1 :]
        if account:
            return ("angle", account), reply_end + 4
        return None, close_angle + 2

    return None, start + 4


def _iter_reply_spans(text: str) -> List[Tuple[int, int, str, str]]:
    """线性扫描单行 `[回复 ...]，说：` 片段，保留嵌套 `[图片：...]` 与昵称括号支持。"""
    if "[回复" not in text or "]，说：" not in text:
        return []
    spans: List[Tuple[int, int, str, str]] = []
    line_start = 0
    text_len = len(text)
    while line_start < text_len:
        line_end = text.find("\n", line_start)
        if line_end == -1:
            line_end = text_len
        pos = line_start
        reply_end = -1
        while pos < line_end:
            paren_start = text.find("[回复 ", pos, line_end)
            angle_start = text.find("[回复<", pos, line_end)
            if paren_start == -1 and angle_start == -1:
                break
            if paren_start != -1 and (angle_start == -1 or paren_start < angle_start):
                start = paren_start
            else:
                start = angle_start
            if reply_end < start + 4:
                reply_end = text.find("]，说：", start + 4, line_end)
                if reply_end == -1:
                    break
            parsed, next_pos = _parse_reply_header(text, start, reply_end)
            if parsed is not None:
                kind, account = parsed
                spans.append((start, reply_end + 4, kind, account))
            pos = max(next_pos, start + 1)
        line_start = line_end + 1
    return spans


def _strip_reply_spans(text: str, spans: List[Tuple[int, int, str, str]]) -> str:
    if not spans:
        return text
    parts: List[str] = []
    cursor = 0
    for start, end, kind, account in spans:
        should_strip = (
            (kind == "paren" and (account.isdigit() or account in {"未知id", "你"}))
            or (kind == "angle" and account.isdigit())
        )
        if not should_strip:
            continue
        if start > cursor:
            parts.append(text[cursor:start])
        cursor = end
    if cursor == 0:
        return text
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def detect_text_mention(context: MentionContext, is_mentioned: bool) -> bool:
    text, current_accounts, keywords = context.text, context.current_accounts, context.keywords
    reply_spans: Optional[List[Tuple[int, int, str, str]]] = None

    # 统一的回复检测逻辑
    if not is_mentioned and "[回复" in text:
        # 通用回复格式：包含 "(你)" 或 "（你）"
        if _has_self_reply(text):
            is_mentioned = True
        # ID 形式的回复检测
        elif current_accounts and "]，说：" in text:
            account_set = {account for account in current_accounts if account}
            if account_set:
                reply_spans = _iter_reply_spans(text)
                if any(account in account_set for _, _, _, account in reply_spans):
                    is_mentioned = True

    # 名称/别名 提及（去除回复标记与 @ 标记后再匹配）
    if not is_mentioned and keywords:
        msg_content = text
        if "[回复" in msg_content and "]，说：" in msg_content:
            if reply_spans is None:
                reply_spans = _iter_reply_spans(msg_content)
            msg_content = _strip_reply_spans(msg_content, reply_spans)
        if "@" in msg_content and "（" in msg_content:
            msg_content = _AT_FULLWIDTH_RE.sub("", msg_content)
        if "@<" in msg_content:
            msg_content = _AT_ANGLE_RE.sub("", msg_content)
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
