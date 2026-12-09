"""固定消息防抖：安静/活跃开批，同人/换人续发，图片与表情包特殊处理。"""

from dataclasses import dataclass
from typing import Dict, Literal, Optional
import asyncio

DebounceMode = Literal["fast", "natural", "steady"]


@dataclass(frozen=True)
class WaitTimes:
    quiet: float
    active: float
    same_author: float
    different_author: float
    batch_limit: float = 8.0
    mention_limit: float = 1.0


WAIT_PROFILES: Dict[DebounceMode, WaitTimes] = {
    "fast": WaitTimes(1.0, 3.0, 1.0, 0.5),
    "natural": WaitTimes(2.0, 5.0, 2.0, 0.5),
    "steady": WaitTimes(4.0, 7.0, 4.0, 2.0),
}

GROUP_WAIT_PROFILES: Dict[DebounceMode, WaitTimes] = {
    "fast": WAIT_PROFILES["fast"],
    "natural": WaitTimes(2.5, 6.0, 2.5, 1.0, batch_limit=10.0, mention_limit=2.0),
    "steady": WaitTimes(5.0, 9.0, 5.0, 3.0, batch_limit=12.0, mention_limit=3.5),
}

QUIET_THRESHOLD = 30.0
BARE_IMAGE_MIN_WAIT = 4.0


class MessageDebouncer:
    """一个运行时一个实例；只管理防抖，不启动后台任务或调用外部接口。"""

    def __init__(self) -> None:
        self._first: Optional[float] = None
        self._batch_deadline: Optional[float] = None
        self._last_arrival: Optional[float] = None
        self._last_author: Optional[str] = None
        self._deadline: Optional[float] = None
        self._urgent: Optional[float] = None
        self.changed = asyncio.Event()

    @property
    def deadline(self) -> Optional[float]:
        """当前批次的单调时钟截止时间。"""
        return self._deadline

    def observe(
        self,
        *,
        author: str,
        is_bare_image: bool,
        is_pure_emoji: bool,
        at_bot: bool,
        received_at: float,
        wall_time: float,
        now: float,
        mode: DebounceMode = "natural",
        is_group: bool = False,
    ) -> str:
        """更新截止时间并返回本次规则说明；预处理耗时也计入批次和提及上限。"""
        waits = (GROUP_WAIT_PROFILES if is_group else WAIT_PROFILES)[mode]
        arrival = now - max(0.0, wall_time - received_at)
        previous_arrival = self._last_arrival
        previous_author = self._last_author
        if self._last_arrival is not None:
            arrival = max(arrival, self._last_arrival)
        self._last_arrival = arrival
        self._last_author = author
        first = self._first
        new_batch = first is None
        if first is None:
            first = arrival
            self._first = first
        batch_deadline = first + waits.batch_limit
        existing_batch_deadline = self._batch_deadline
        if existing_batch_deadline is not None:
            batch_deadline = min(existing_batch_deadline, batch_deadline)
        self._batch_deadline = batch_deadline
        if at_bot:
            urgent = now - max(0.0, wall_time - received_at) + waits.mention_limit
            self._urgent = min(self._urgent, urgent) if self._urgent is not None else urgent
        # 已到期但因模型/工具忙碌尚未消费的批次，不允许被新消息重新延长。
        # 这些消息仍进入原有上下文缓存，一起消费，不为补偿模型忙碌再排一遍队。
        deadline = self._deadline
        urgent_limit = self._urgent
        if deadline is None or deadline > now:
            reasons = []
            limit = batch_deadline
            if urgent_limit is not None:
                limit = min(limit, urgent_limit)
            if new_batch:
                active = previous_arrival is not None and arrival - previous_arrival <= QUIET_THRESHOLD
                wait = waits.active if active else waits.quiet
                reasons.append(f"{'活跃' if active else '安静'}开批 {wait:g} 秒")
                if is_bare_image:
                    reasons.append("裸图开批至少 4 秒")
                    wait = max(wait, BARE_IMAGE_MIN_WAIT)
            else:
                wait = waits.same_author if author == previous_author else waits.different_author
                reasons.append(f"{'同人续发' if author == previous_author else '换人'} {wait:g} 秒")
            candidate = arrival + wait
            # 纯表情包仍可把截止时间提前，但不能在已有批次上继续续长。
            if is_pure_emoji and not new_batch:
                reasons.append("纯表情包不延长等待")
                if deadline is None:
                    raise RuntimeError("防抖批次缺少截止时间")
                candidate = min(candidate, deadline)
            if candidate > batch_deadline:
                reasons.append(f"受整批 {batch_deadline - first:g} 秒上限限制")
            if urgent_limit is not None and candidate > urgent_limit:
                reasons.append("受@或提及上限限制")
            self._deadline = min(candidate, limit)
            reason = "；".join(reasons)
        else:
            reason = "批次已到期，不再延长等待"
        self.changed.set()
        return reason

    def finish(self, *, now: float) -> None:
        """立即结束当前批次等待，保留已到期状态，避免后续消息重新延长本批。"""
        if self._deadline is not None:
            self._deadline = min(self._deadline, now)
        self.changed.set()

    def consume(self) -> None:
        """结束当前防抖批次，只保留上一条消息的时间和发言人供下一批使用。"""
        self._first = self._batch_deadline = self._deadline = self._urgent = None
        self.changed.set()
