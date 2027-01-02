"""群聊调度：按批查看、思考轮数记账与静默判定。"""

from dataclasses import dataclass, field
from heapq import heappush, heappushpop
from math import ceil
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple
import asyncio
import random
import time

from src.common.logger import get_logger
from src.maisaka.turn_trigger.gates import TurnGateResult
from src.maisaka.turn_trigger.messages import filter_external_messages, online_accounts_for
from src.maisaka.turn_trigger.scheduler import MAX_INTERNAL_ROUNDS, MessageTurnScheduler
from src.maisaka.turn_trigger.view_frequency import mean_message_interval, predict_message_interval

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage
    from src.maisaka.runtime import MaisakaHeartFlowChatting

logger = get_logger("maisaka_turn_scheduler")
LOW_FREQUENCY_ROUND_LIMIT = 8
# 最后一次收到外部消息后静默查看的有效期，超过后不再按预测间隔唤醒。
SILENCE_CHECK_MAX_AGE_SECONDS = 2 * 60 * 60


def group_view_probability(frequency: float) -> float:
    return min(1.0, max(0.0, frequency)) ** 2


@dataclass
class _PendingWindow:
    """未消费消息只追加，按接收时间保留最新一个窗口，允许媒体乱序入队。"""

    first: Optional["SessionMessage"]
    limit: int
    scanned: int = 0
    accounts: Dict[str, Set[str]] = field(default_factory=dict)
    message_ids: List[str] = field(default_factory=list)
    times: List[float] = field(default_factory=list)

    def append(self, messages: List["SessionMessage"], log_prefix: str) -> None:
        for message in filter_external_messages(messages, log_prefix=log_prefix, online_accounts=self.accounts):
            self.message_ids.append(message.message_id)
            if message.received_at is not None:
                timestamp = message.received_at.timestamp()
                if len(self.times) < self.limit:
                    heappush(self.times, timestamp)
                else:
                    heappushpop(self.times, timestamp)
        self.scanned += len(messages)


class GroupTurnScheduler(MessageTurnScheduler):
    def __init__(self, runtime: "MaisakaHeartFlowChatting") -> None:
        super().__init__(runtime)
        self._logical_turn_id: Optional[str] = None
        self._in_planner_turn = False
        self._completed_rounds = 0
        self._round_allowance = 0
        self._round_debt = 0
        self._pending: Optional[_PendingWindow] = None
        self._last_batch: Tuple[List[str], int] = ([], 0)
        self._silence_task: Optional[asyncio.Task[None]] = None
        self._silence_triggered = False
        self._silence_handled_at = 0.0
        self._previous_context_interval: Optional[float] = None
        self._current_context_interval: Optional[float] = None

    @property
    def allows_timed_wakeup(self) -> bool:
        return self._round_debt == 0

    def monitor_status(self, frequency: float) -> Dict[str, object]:
        """读取群聊查看状态，不触发抽签或更改定时器。"""
        silence = "unscheduled"
        if self._silence_task is not None:
            silence = "scheduled"
        elif self._silence_handled_at > 0 and self._silence_handled_at == self._runtime._last_message_received_at:
            silence = "sampled"
        return {
            "view_probability": group_view_probability(frequency),
            "completed_rounds": self._completed_rounds if self._logical_turn_id is not None else None,
            "round_limit": self._runtime._max_internal_rounds if self._logical_turn_id is not None else None,
            "round_debt": self._round_debt,
            "silence": silence,
        }

    @staticmethod
    def _sample_view(frequency: float) -> Tuple[float, bool]:
        probability = group_view_probability(frequency)
        return probability, random.random() < probability

    def accept_wait_timeout(self) -> bool:
        runtime = self._runtime
        probability, accepted = self._sample_view(runtime._get_effective_reply_frequency())
        logger.debug(f"{runtime.log_prefix} wait 到期查看判定 概率={probability:.3f} 放行={accepted}")
        return accepted

    def schedule_message_turn(self) -> None:
        # 运行中由下一轮接入消息。wait 工具可先于本轮记账进入等待态，待收尾后再判定。
        if not self._in_planner_turn and self._runtime._agent_state != self._runtime._STATE_RUNNING:
            super().schedule_message_turn()

    def _pending_window(self) -> _PendingWindow:
        runtime = self._runtime
        cache, start = runtime.message_cache, runtime._last_processed_index
        first = cache[start] if start < len(cache) else None
        limit = runtime._max_context_size
        window = self._pending
        # 裁掉已消费前缀时 start 会变化，首条未消费消息仍是同一个对象。
        if window is None or window.first is not first or window.limit != limit or window.scanned > len(cache) - start:
            window = _PendingWindow(first, limit)
        new_messages = cache[start + window.scanned :]
        accounts = online_accounts_for(set(window.accounts) | {message.platform for message in new_messages})
        if any(accounts[platform] != previous for platform, previous in window.accounts.items()):
            # 网关上下线会改变整批中哪些消息来自自身账号。
            window = _PendingWindow(first, limit)
            new_messages = cache[start:]
        window.accounts = accounts
        if new_messages:
            window.append(new_messages, runtime.log_prefix)
        self._pending = window
        return window

    def _take_new_batch(self) -> bool:
        ids = self._pending_window().message_ids
        if not ids:
            return False
        # 同一窗口只追加，保存抽签时的长度即可。重建时按原始 ID 序列核对。
        previous, count = self._last_batch
        self._last_batch = ids, len(ids)
        return len(ids) != count or (ids is not previous and ids != previous[:count])

    def _evaluate_scene(self, pending_count: int, frequency: float) -> TurnGateResult:
        runtime = self._runtime
        if runtime._has_forced_turn_trigger():
            return TurnGateResult(decision="trigger", detail=f"调度=强制查看 外部频率={frequency:.3f}")
        if not self._take_new_batch():
            return TurnGateResult(decision="wait", detail="本批已判定，等待新批次或静默判定")
        probability, accepted = self._sample_view(frequency)
        # 本批即使未放行也已结束防抖，后续消息重新开批；缓存留作下次查看上下文。
        runtime._fixed_message_debouncer.consume()
        if accepted and self._round_debt:
            self._round_debt -= 1
            self._arm_silence_check()
            return TurnGateResult(decision="wait", detail=f"本批查看抵扣 1 轮欠债 剩余={self._round_debt}")
        if not accepted:
            self._arm_silence_check()
        return TurnGateResult(
            decision="trigger" if accepted else "wait",
            detail=f"概率查看 外部频率={frequency:.3f} 放行概率={probability:.3f}",
        )

    def start_planner_turn(self, logical_turn_id: str) -> int:
        self.close()
        self._in_planner_turn = True
        if logical_turn_id != self._logical_turn_id:
            frequency = min(1.0, self._runtime._get_effective_reply_frequency())
            self._logical_turn_id = logical_turn_id
            self._completed_rounds = 0
            self._round_allowance = ceil(frequency * MAX_INTERNAL_ROUNDS)
            self._runtime._max_internal_rounds = LOW_FREQUENCY_ROUND_LIMIT if frequency < 0.5 else MAX_INTERNAL_ROUNDS
        return self._completed_rounds

    def record_planner_run(self) -> None:
        # Focus 自己维护统一循环，不参与普通群聊的频率状态。
        if self._runtime._is_focus_mode_active_for_current_chat():
            return
        self._completed_rounds += 1
        if self._completed_rounds > self._round_allowance:
            self._round_debt += 1
        self._previous_context_interval = self._current_context_interval
        self._current_context_interval = self._context_interval()

    def finish_planner_turn(self) -> None:
        self._in_planner_turn = False
        # 最后一轮模型或工具执行期间到达的消息可能尚未接入，退出后仍须为其完成一次判定。
        self._runtime._schedule_message_turn()
        self._arm_silence_check()

    def end_logical_turn(self) -> None:
        self._logical_turn_id = None

    def discard_pending_window(self) -> None:
        self._pending = None
        self._last_batch = ([], 0)

    def observe_message(self) -> None:
        self._arm_silence_check()

    def consume_silence_trigger(self) -> bool:
        triggered = self._silence_triggered
        self._silence_triggered = False
        return triggered

    def suppress_current_silence_check(self) -> None:
        # 发送期间新到的消息仍需要独立判定，不能把它标记为已查看。
        if not self._runtime._has_pending_messages():
            self._silence_handled_at = self._runtime._last_message_received_at

    def close(self) -> None:
        if self._silence_task is not None:
            self._silence_task.cancel()
            self._silence_task = None

    def _context_interval(self) -> Optional[float]:
        runtime = self._runtime
        # 只读取上下文窗口的接收时间，定时调度不构建包含图片处理的模型请求。
        window = self._pending_window()
        received_times = list(window.times)
        context_count = 0
        for message in reversed(runtime._chat_history):
            if not message.count_in_context:
                continue
            if message.source == "user" and message.received_at is not None:
                received_times.append(message.received_at.timestamp())
            context_count += 1
            if context_count >= window.limit:
                break
        # 相同时间的消息分别占用窗口，截取后再合并相同时间。
        if len(received_times) > window.limit:
            received_times = sorted(received_times)[-window.limit :]
        return mean_message_interval(received_times)

    def _arm_silence_check(self) -> None:
        self.close()
        runtime = self._runtime
        if (
            not runtime._running
            or self._in_planner_turn
            or not self.allows_timed_wakeup
            or runtime._focus_group is not None
            or runtime._agent_state == runtime._STATE_RUNNING
            or runtime._message_turn_scheduled
            or runtime._is_reply_frequency_silent()
            or runtime._last_message_received_at <= self._silence_handled_at
        ):
            return
        interval = predict_message_interval(self._context_interval(), self._previous_context_interval)
        if interval is not None and interval <= SILENCE_CHECK_MAX_AGE_SECONDS:
            self._silence_task = asyncio.create_task(self._check_silence(interval))

    @staticmethod
    def _silence_expired(received_at: float) -> bool:
        return time.time() - received_at > SILENCE_CHECK_MAX_AGE_SECONDS

    async def _check_silence(self, interval: float) -> None:
        runtime = self._runtime
        received_at = runtime._last_message_received_at
        deadline = received_at + interval
        try:
            while runtime._running:
                await asyncio.sleep(max(0.0, deadline - time.time()))
                if (
                    runtime._last_message_received_at != received_at
                    or received_at <= self._silence_handled_at
                    or self._silence_expired(received_at)
                    or not self.allows_timed_wakeup
                    or runtime._focus_group is not None
                    or runtime._agent_state == runtime._STATE_RUNNING
                    or runtime._message_turn_scheduled
                    or runtime._is_reply_frequency_silent()
                ):
                    return
                quiet_seconds = runtime._get_message_quiet_period_remaining_seconds()
                if quiet_seconds > 0:
                    deadline = time.time() + quiet_seconds
                    continue
                probability, accepted = self._sample_view(runtime._get_effective_reply_frequency())
                self._silence_handled_at = received_at
                logger.debug(
                    f"{runtime.log_prefix} 静默查看判定 间隔={interval:.3f}s 概率={probability:.3f} 放行={accepted}"
                )
                if not accepted:
                    return
                self._silence_triggered = True
                if runtime._agent_state == runtime._STATE_WAIT:
                    self.accepted_wait_started_at = runtime._pending_wait_started_at
                    runtime._cancel_wait_timeout_task()
                runtime._enqueue_message_turn()
                return
        except asyncio.CancelledError:
            return
        finally:
            if self._silence_task is asyncio.current_task():
                self._silence_task = None
