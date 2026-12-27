"""重复日程：周期推算、到点后自动排下一次，以及聊天与面板各自怎样结束重复。"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List
from unittest.mock import AsyncMock, Mock

import json
import time

import pytest

from src.chat.heart_flow.heartflow_manager import heartflow_manager
from src.chat.message_receive.chat_manager import chat_manager
from src.common.prompt_i18n import load_prompt
from src.core.tooling import ToolInvocation
from src.desktop_pet.service import desktop_pet_service
from src.maisaka.builtin_tool import schedule
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.services.schedules.recurrence import next_occurrence
from src.services.schedules.repository import ScheduleRepository, read_schedule_items
from src.services.schedules.service import ScheduleService
from src.services.schedules.store import TodoStore


@pytest.fixture(autouse=True)
def use_timezone(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """周期按本机时区的钟点推算，测试固定时区，避免结果随运行机器变化。"""
    if not hasattr(time, "tzset"):
        pytest.skip("当前系统不能在进程内切换时区")

    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    use("Asia/Shanghai")
    yield use
    # 先还原环境变量再重新载入时区，不影响后面的测试。
    monkeypatch.undo()
    time.tzset()


class Clock:
    """替换存储模块读取的当前时间。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, now: str) -> None:
        self.now = at(now)
        monkeypatch.setattr("src.services.schedules.store.time.time", lambda: self.now)
        monkeypatch.setattr("src.services.schedules.repository.time.time", lambda: self.now)

    def move(self, now: str) -> None:
        self.now = at(now)


def at(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def local(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def occurrences(start: str, repeat: str, weekdays: List[int], count: int) -> List[str]:
    found: List[str] = []
    after = at(start) - 1
    for _ in range(count):
        after = next_occurrence(at(start), repeat, weekdays, after)
        found.append(local(after))
    return found


@pytest.mark.parametrize(
    ("start", "repeat", "weekdays", "expected"),
    [
        ("2030-01-31 08:00", "daily", [], ["2030-01-31 08:00", "2030-02-01 08:00", "2030-02-02 08:00"]),
        # 2030-01-04 是周五
        ("2030-01-04 17:30", "weekly", [], ["2030-01-04 17:30", "2030-01-11 17:30", "2030-01-18 17:30"]),
        ("2030-01-04 08:00", "weekly", [1, 2, 3, 4, 5], ["2030-01-04 08:00", "2030-01-07 08:00", "2030-01-08 08:00"]),
        (
            "2030-01-31 09:00",
            "monthly",
            [],
            ["2030-01-31 09:00", "2030-02-28 09:00", "2030-03-31 09:00", "2030-04-30 09:00"],
        ),
        (
            "2028-02-29 09:00",
            "yearly",
            [],
            ["2028-02-29 09:00", "2029-02-28 09:00", "2030-02-28 09:00", "2031-02-28 09:00", "2032-02-29 09:00"],
        ),
    ],
)
def test_occurrences_follow_the_wall_clock(start: str, repeat: str, weekdays: List[int], expected: List[str]) -> None:
    assert occurrences(start, repeat, weekdays, len(expected)) == expected


@pytest.mark.parametrize(
    ("repeat", "expected"),
    [
        ("daily", "2036-05-21 08:00"),
        ("weekly", "2036-05-22 08:00"),
        ("monthly", "2036-05-31 08:00"),
        ("yearly", "2037-01-31 08:00"),
    ],
)
def test_long_gap_skips_to_the_next_occurrence(repeat: str, expected: str) -> None:
    # 2030-01-31 是周四
    assert local(next_occurrence(at("2030-01-31 08:00"), repeat, [], at("2036-05-20 12:00"))) == expected


@pytest.mark.parametrize("repeat", ["daily", "weekly", "monthly", "yearly"])
def test_the_moment_just_fired_is_never_returned_again(repeat: str) -> None:
    start = at("2030-01-31 08:00")
    due = start
    for _ in range(40):
        following = next_occurrence(start, repeat, [], due)
        assert following > due
        due = following


def test_daily_keeps_the_hour_across_daylight_saving(use_timezone: Callable[[str], None]) -> None:
    use_timezone("America/New_York")
    # 2030-03-10 凌晨两点拨快一小时，02:30 当天不存在，第二天仍应回到 02:30。
    assert occurrences("2030-03-09 08:00", "daily", [], 3)[-1] == "2030-03-11 08:00"
    assert occurrences("2030-03-09 02:30", "daily", [], 3)[-1] == "2030-03-11 02:30"


@pytest.mark.parametrize("repeat", ["daily", "weekly", "monthly", "yearly"])
def test_first_time_in_the_repeated_hour_is_not_moved(use_timezone: Callable[[str], None], repeat: str) -> None:
    use_timezone("America/New_York")
    # 2030-11-03 凌晨两点拨回一点，当晚有两个 01:30，这里指第二个。
    start = at("2030-11-03T01:30:00-05:00")
    assert next_occurrence(start, repeat, [], start - 1800) == start


def test_first_time_moves_to_an_allowed_weekday(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Clock(monkeypatch, "2030-01-04 20:00")
    # 周五晚上要求工作日早上提醒，首次时间写成了周六。
    item = TodoStore(tmp_path / "group.json").add(
        "起床", due_at="2030-01-05T08:00:00", repeat="weekly", repeat_weekdays=[5, 1, 2, 3, 4, 1]
    )
    assert item["repeat_weekdays"] == [1, 2, 3, 4, 5]
    assert local(item["due_at"]) == "2030-01-07 08:00"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"repeat": "daily"}, "首次时间"),
        ({"repeat": "daily", "due_at": None}, "首次时间"),
        ({"repeat": "hourly", "delay_seconds": 60}, "重复周期"),
        ({"repeat": "daily", "delay_seconds": 60, "repeat_weekdays": [1]}, "每周重复"),
        ({"delay_seconds": 60, "repeat_weekdays": [1]}, "每周重复"),
        ({"repeat": "weekly", "delay_seconds": 60, "repeat_weekdays": [0]}, "1 至 7"),
        ({"repeat": "weekly", "delay_seconds": 60, "repeat_weekdays": [True]}, "1 至 7"),
        ({"repeat": "daily", "delay_seconds": 60, "condition": "出门"}, "不能同时设置条件"),
    ],
)
def test_invalid_repeat_is_rejected_without_saving(tmp_path: Path, options: Dict[str, Any], message: str) -> None:
    store = TodoStore(tmp_path / "group.json")
    with pytest.raises(ValueError, match=message):
        store.add("提醒", **options)
    assert store.list(True) == []


def test_update_changes_or_stops_the_repeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("喝水", due_at="2030-01-04T08:00:00", repeat="weekly", repeat_weekdays=[1, 5])["id"]

    renamed = store.update(todo_id, "多喝水")
    assert (renamed["repeat"], renamed["repeat_weekdays"], local(renamed["due_at"])) == (
        "weekly",
        [1, 5],
        "2030-01-04 08:00",
    )
    # 换周期时不带上一个周期的星期
    daily = store.update(todo_id, repeat="daily")
    assert (daily["repeat_weekdays"], local(daily["due_at"])) == ([], "2030-01-04 08:00")
    moved = store.update(todo_id, due_at="2030-01-02T21:00:00")
    assert (moved["repeat"], local(moved["due_at"])) == ("daily", "2030-01-02 21:00")
    clock.move("2030-01-02 12:00")
    once = store.update(todo_id, repeat="none")
    assert (once["repeat"], once["repeat_start"], local(once["due_at"])) == ("none", None, "2030-01-02 21:00")
    store.update(todo_id, repeat="daily")
    with pytest.raises(ValueError, match="不能同时设置条件"):
        store.update(todo_id, condition="出门")
    untimed = store.update(todo_id, due_at=None)
    assert (untimed["repeat"], untimed["repeat_start"], untimed["due_at"]) == ("none", None, None)


def fire(store: TodoStore, clock: Clock) -> str:
    """走到下一次触发时间，领取并确认，返回这一次的时间。"""
    clock.now = store.list(True)[0]["due_at"]
    [claimed] = store.claim_due()
    store.finish(claimed["id"], claimed["revision"], "")
    return local(clock.now)


@pytest.mark.parametrize(
    ("start", "options", "expected"),
    [
        # 2030-01-02 是周三
        (
            "2030-01-02T08:00:00",
            {"repeat": "weekly", "repeat_weekdays": [1, 3]},
            ["2030-01-02 08:00", "2030-01-07 08:00", "2030-01-09 08:00", "2030-01-14 08:00"],
        ),
        (
            "2030-01-31T08:00:00",
            {"repeat": "monthly"},
            ["2030-01-31 08:00", "2030-02-28 08:00", "2030-03-31 08:00", "2030-04-30 08:00"],
        ),
    ],
)
def test_store_schedules_each_following_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, options: Dict[str, Any], expected: List[str]
) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    store.add("提醒", due_at=start, **options)
    assert [fire(store, clock) for _ in expected] == expected


@pytest.mark.parametrize("change", [{"due_at": "2030-01-02T21:00:00"}, {"delay_seconds": 33 * 3600}])
def test_new_time_applies_to_every_later_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Dict[str, Any]
) -> None:
    clock = Clock(monkeypatch, "2030-01-01 12:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("喝水", due_at="2030-01-04T08:00:00", repeat="daily")["id"]
    store.update(todo_id, **change)
    assert [fire(store, clock) for _ in range(2)] == ["2030-01-02 21:00", "2030-01-03 21:00"]


def test_changing_only_the_hour_keeps_the_day_of_month(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("交房租", due_at="2030-01-31T08:00:00", repeat="monthly")["id"]
    fire(store, clock)
    # 1 月 31 日上午刚触发过，把 2 月那次改到更晚的钟点，不能让今天再响一次。
    store.update(todo_id, due_at="2030-02-28T10:00:00")
    assert [fire(store, clock) for _ in range(3)] == ["2030-02-28 10:00", "2030-03-31 10:00", "2030-04-30 10:00"]
    # 真的换了日子才从新日子算起
    store.update(todo_id, due_at="2030-05-20T10:00:00")
    assert [fire(store, clock) for _ in range(2)] == ["2030-05-20 10:00", "2030-06-20 10:00"]


def test_resending_the_same_repeat_keeps_the_weekdays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Clock(monkeypatch, "2030-01-04 20:00")
    store = TodoStore(tmp_path / "group.json")
    workdays = [1, 2, 3, 4, 5]
    todo_id = store.add("起床", due_at="2030-01-05T08:00:00", repeat="weekly", repeat_weekdays=workdays)["id"]
    item = store.update(todo_id, "起床，带伞", repeat="weekly")
    assert (item["repeat_weekdays"], local(item["due_at"])) == (workdays, "2030-01-07 08:00")
    item = store.update(todo_id, due_at="2030-01-08T07:30:00", repeat="weekly")
    assert (item["repeat_weekdays"], local(item["due_at"])) == (workdays, "2030-01-08 07:30")
    # 去掉指定的星期后，沿用当前触发时间所在的周二，而不是最初填写的周六。
    item = store.update(todo_id, repeat_weekdays=[])
    assert (item["repeat_weekdays"], local(item["due_at"])) == ([], "2030-01-08 07:30")


def test_editing_text_does_not_skip_an_overdue_occurrence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(monkeypatch, "2030-01-04 00:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("起床", due_at="2030-01-04T08:00:00", repeat="weekly", repeat_weekdays=[1, 5])["id"]
    # 桌宠离线时，到点的用户提醒会一直等着领取；改文字时原样带上周期和星期，不能把这一次跳过去。
    clock.move("2030-01-04 09:00")
    item = store.update(todo_id, "起床，带伞", repeat="weekly", repeat_weekdays=[5, 1])
    assert local(item["due_at"]) == "2030-01-04 08:00"
    assert [due["id"] for due in store.claim_due()] == [todo_id]


@pytest.mark.parametrize(
    ("zone", "start", "repeat", "changed", "expected"),
    [
        # 首次那天凌晨两点拨快到三点，02:30 只在那一天不存在，不能因此把之后都改成 03:30。
        ("America/New_York", "2030-03-10T03:30:00", "daily", "2030-03-11T02:30:00", "2030-03-12 02:30"),
        ("America/New_York", "2030-03-10T03:30:00", "monthly", "2030-04-10T02:30:00", "2030-05-10 02:30"),
        ("Europe/Berlin", "2030-03-31T03:30:00", "monthly", "2030-04-30T02:30:00", "2030-05-31 02:30"),
    ],
)
def test_new_hour_missing_on_the_first_day_is_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_timezone: Callable[[str], None],
    zone: str,
    start: str,
    repeat: str,
    changed: str,
    expected: str,
) -> None:
    use_timezone(zone)
    clock = Clock(monkeypatch, "2030-03-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("喝水", due_at=start, repeat=repeat)["id"]
    fire(store, clock)
    store.update(todo_id, due_at=changed)
    assert [fire(store, clock) for _ in range(2)] == [changed.replace("T", " ")[:16], expected]


def test_moving_to_another_weekday(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Clock(monkeypatch, "2030-01-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    # 桌宠面板只能改时间：每周五的事项挪到周四，就是改成每周四。
    weekly = store.add("写周报", due_at="2030-01-04T17:00:00", repeat="weekly", repeat_weekdays=[5])["id"]
    item = store.update(weekly, due_at="2030-01-10T17:00:00")
    assert (item["repeat_weekdays"], local(item["due_at"])) == ([4], "2030-01-10 17:00")
    # 指定了多个星期时说不清是换掉哪一天，要求一并给出星期。
    workdays = store.add("起床", due_at="2030-01-04T08:00:00", repeat="weekly", repeat_weekdays=[1, 5])["id"]
    with pytest.raises(ValueError, match="repeat_weekdays"):
        store.update(workdays, due_at="2030-01-10T08:00:00")
    item = store.update(workdays, due_at="2030-01-10T08:00:00", repeat_weekdays=[2, 4])
    assert local(item["due_at"]) == "2030-01-10 08:00"
    assert local(store.update(workdays, repeat_weekdays=[2])["due_at"]) == "2030-01-15 08:00"


def test_switching_period_starts_from_the_current_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("喝水", due_at="2030-01-04T08:00:00", repeat="daily")["id"]
    for _ in range(5):
        fire(store, clock)
    # 首次时间是周五，眼下排在周三；改成每周后按看得见的周三算。
    assert local(store.update(todo_id, repeat="weekly")["due_at"]) == "2030-01-09 08:00"


def test_triggered_single_item_can_start_repeating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    store = TodoStore(tmp_path / "group.json")
    todo_id = store.add("喝水", due_at="2030-01-01T08:00:00")["id"]
    fire(store, clock)
    assert store.list()[0]["status"] == "triggered"
    clock.move("2030-01-03 12:00")
    item = store.update(todo_id, repeat="daily")
    assert (item["status"], local(item["due_at"])) == ("pending", "2030-01-04 08:00")


def test_items_saved_before_repeat_existed_stay_single(tmp_path: Path) -> None:
    old = {"id": "old", "text": "旧提醒", "session_id": "group", "status": "pending", "due_at": None, "condition": ""}
    (tmp_path / "group.json").write_text(json.dumps([old], ensure_ascii=False), encoding="utf-8")
    for item in (read_schedule_items(tmp_path)[0], ScheduleRepository(tmp_path).list()[0]):
        assert (item["repeat"], item["repeat_weekdays"], item["repeat_start"]) == ("none", [], None)


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScheduleService:
    monkeypatch.setattr(chat_manager, "get_session_name", lambda sid: "聊天 " + sid)
    monkeypatch.setattr(chat_manager, "get_session_by_session_id", lambda sid: SimpleNamespace(session_id=sid))
    monkeypatch.setattr("src.desktop_pet.chat_tools.is_owner_chat", lambda sid: sid == "owner")
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": False})
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    result = ScheduleService(tmp_path)
    result._store = ScheduleRepository(tmp_path)
    result._refresh_desktop = Mock()
    return result


async def add_daily(service: ScheduleService, text: str = "起床") -> str:
    result = await service.command(
        {
            "action": "add",
            "text": text,
            "options": {"kind": "bot", "due_at": "2030-01-01T08:00:00", "repeat": "daily"},
        },
        session_id="group",
    )
    return result["item"]["id"]


@pytest.mark.asyncio
async def test_due_item_wakes_the_chat_once_and_waits_for_tomorrow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: ScheduleService
) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    runtime = SimpleNamespace(enqueue_internal_task=Mock())
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    monkeypatch.setattr("src.services.schedules.service.load_prompt", lambda name, schedule: name + schedule)
    await add_daily(service)

    clock.move("2030-01-01 08:00")
    await service.tick()
    await service.tick()
    runtime.enqueue_internal_task.assert_called_once()
    text = runtime.enqueue_internal_task.call_args.kwargs["text"]
    assert text.startswith("schedule_due_repeat{")
    assert json.loads(text.removeprefix("schedule_due_repeat"))["repeat"] == "daily"
    item = read_schedule_items(tmp_path)[0]
    assert (item["status"], local(item["due_at"]), local(item["last_triggered_at"])) == (
        "pending",
        "2030-01-02 08:00",
        "2030-01-01 08:00",
    )

    # 停机三天只补一次，不把错过的每一天都投递一遍。
    service._store = ScheduleRepository(tmp_path)
    clock.move("2030-01-05 12:00")
    await service.tick()
    await service.tick()
    assert runtime.enqueue_internal_task.call_count == 2
    assert local(read_schedule_items(tmp_path)[0]["due_at"]) == "2030-01-06 08:00"


@pytest.mark.asyncio
async def test_failed_delivery_keeps_the_next_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: ScheduleService
) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    dispatch = AsyncMock(side_effect=[PermissionError("当前策略禁止唤醒"), None])
    monkeypatch.setattr(service, "dispatch", dispatch)
    await add_daily(service)

    clock.move("2030-01-01 08:00")
    await service.tick()
    await service.tick()
    failed = read_schedule_items(tmp_path)[0]
    assert (failed["status"], failed["error"]) == ("pending", "当前策略禁止唤醒")
    assert "last_triggered_at" not in failed
    dispatch.assert_awaited_once()

    clock.move("2030-01-02 08:00")
    await service.tick()
    recovered = read_schedule_items(tmp_path)[0]
    assert (recovered["error"], local(recovered["due_at"])) == ("", "2030-01-03 08:00")


@pytest.mark.asyncio
async def test_unsaved_receipt_does_not_deliver_the_same_occurrence_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: ScheduleService
) -> None:
    clock = Clock(monkeypatch, "2030-01-01 00:00")
    dispatch = AsyncMock()
    monkeypatch.setattr(service, "dispatch", dispatch)
    await add_daily(service)
    save = TodoStore._save
    failures = iter([True])

    def fail_receipt(store: TodoStore, items: List[Dict[str, Any]]) -> None:
        if "last_triggered_at" in items[0] and next(failures, False):
            raise OSError("disk full")
        save(store, items)

    monkeypatch.setattr(TodoStore, "_save", fail_receipt)
    clock.move("2030-01-01 08:00")
    await service.tick()
    assert read_schedule_items(tmp_path)[0]["status"] == "dispatching"
    await service.tick()
    dispatch.assert_awaited_once()
    assert local(read_schedule_items(tmp_path)[0]["due_at"]) == "2030-01-02 08:00"


@pytest.mark.asyncio
async def test_chat_cannot_end_a_repeat_by_completing_it(
    monkeypatch: pytest.MonkeyPatch, service: ScheduleService
) -> None:
    Clock(monkeypatch, "2030-01-01 00:00")
    first = await add_daily(service)
    with pytest.raises(ValueError, match="cancel"):
        await service.command({"action": "complete", "todo_id": first}, session_id="group")
    await service.command({"action": "cancel", "todo_id": first}, session_id="group")
    # 桌宠面板不带会话，勾选就是停止重复。
    second = await add_daily(service)
    await service.command({"action": "complete", "todo_id": second})
    items = {item["id"]: item["status"] for item in service._repository.list(True)}
    assert items == {first: "cancelled", second: "completed"}


@pytest.mark.asyncio
async def test_tool_creates_a_repeat_in_an_ordinary_chat(
    monkeypatch: pytest.MonkeyPatch, service: ScheduleService
) -> None:
    Clock(monkeypatch, "2030-01-01 00:00")
    monkeypatch.setattr(schedule, "schedule_service", service)
    monkeypatch.setattr(schedule, "is_owner_chat", lambda _: False)
    schema = schedule.get_tool_spec().parameters_schema
    assert schema is not None and {"repeat", "repeat_weekdays"} <= set(schema["properties"])
    context = BuiltinToolRuntimeContext(Mock(), Mock(session_id="group"))
    arguments = {"action": "add", "text": "写周报", "due_at": "2030-01-04T17:00:00+08:00", "repeat": "weekly"}
    created = await schedule.handle_tool(context, ToolInvocation("schedule", {**arguments, "repeat_weekdays": [5]}))
    assert created.success, created.error_message
    item = created.structured_content["item"]
    assert (item["repeat"], item["repeat_weekdays"]) == ("weekly", [5])
    completed = await schedule.handle_tool(
        context, ToolInvocation("schedule", {"action": "complete", "todo_id": item["id"]})
    )
    assert not completed.success and "cancel" in completed.error_message


@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
def test_repeat_prompt_exists_in_every_language(locale: str) -> None:
    text = load_prompt("schedule_due_repeat", locale=locale, schedule='{"repeat": "daily"}')
    assert '{"repeat": "daily"}' in text
    assert text != load_prompt("schedule_due", locale=locale, schedule='{"repeat": "daily"}')
