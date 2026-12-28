"""重复日程的下一次触发时间，按本机时区的钟点推算。"""

from datetime import datetime, timedelta
from typing import Iterator, List

import calendar

NO_REPEAT = "none"
REPEAT_CHOICES = (NO_REPEAT, "daily", "weekly", "monthly", "yearly")
MONTHS_PER_REPEAT = {"monthly": 1, "yearly": 12}


def next_occurrence(start: float, repeat: str, weekdays: List[int], after: float) -> float:
    """返回晚于 after 的第一次触发时间，不会早于首次时间 start。

    每次都从 start 重新推算，而不是在上一次的结果上累加：每月 31 日遇到小月会提前到月底，
    夏令时切换会让某一天的钟点落空，累加会把这种一次性的偏移带到以后每一次。
    """
    first = datetime.fromtimestamp(start)
    # 停机很久后恢复时直接从 after 附近找起，中间错过的次数不逐个补。
    skipped_days = max(0, (datetime.fromtimestamp(after) - first).days - 1)
    if repeat in MONTHS_PER_REPEAT:
        candidates = _monthly(first, MONTHS_PER_REPEAT[repeat], skipped_days)
    else:
        allowed = weekdays or ([first.isoweekday()] if repeat == "weekly" else list(range(1, 8)))
        candidates = _daily(first, allowed, skipped_days)
    return next(moment for moment in candidates if moment > after)


def _daily(first: datetime, allowed: List[int], skipped_days: int) -> Iterator[float]:
    """逐日向后，只给出允许的星期。"""
    day = first + timedelta(days=skipped_days)
    while True:
        if day.isoweekday() in allowed:
            # 夏令时拨回当晚有两个相同钟点，加减天数会丢掉“是第二个”的标记，首次时间要原样给出。
            yield (first if day == first else day).timestamp()
        day += timedelta(days=1)


def _monthly(first: datetime, step: int, skipped_days: int) -> Iterator[float]:
    """按月或按年向后；当月没有这一天时取月底，下个周期仍回到原来的日子。"""
    # 每月最多 31 天，按此折算得到的周期数不会越过目标时间。
    index = skipped_days // (31 * step) * step
    while True:
        year, month = divmod(first.year * 12 + first.month - 1 + index, 12)
        day = min(first.day, calendar.monthrange(year, month + 1)[1])
        yield first.replace(year=year, month=month + 1, day=day).timestamp()
        index += step
