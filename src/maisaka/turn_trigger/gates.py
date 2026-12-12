"""Maisaka 消息触发门控的判定结果。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Optional, Union

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage

TurnGateDecision = Literal["trigger", "wait", "delay"]


@dataclass(frozen=True)
class WaitTimeoutTrigger:
    tool_call_id: str


@dataclass(frozen=True)
class MessageTurnTrigger:
    """消息或静默查看的入队信号，保存消息门控放行时选中的来源。"""

    caller_message: Optional["SessionMessage"] = None


TurnTrigger = Union[Literal["proactive", "desktop_pet_screen"], MessageTurnTrigger, WaitTimeoutTrigger]


@dataclass(frozen=True)
class TurnGateResult:
    """单个触发门控的判定结果。"""

    decision: TurnGateDecision
    detail: str
    delay_seconds: float = 0.0

    @property
    def should_trigger(self) -> bool:
        return self.decision == "trigger"
