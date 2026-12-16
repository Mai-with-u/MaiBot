"""会话日程分文件存储、旧数据迁移与读取一致性。"""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock

import asyncio
import base64
import json

import pytest

from src.chat.heart_flow.heartflow_manager import heartflow_manager
from src.chat.message_receive.chat_manager import chat_manager
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.core.tooling import ToolInvocation
from src.desktop_pet.service import desktop_pet_service
from src.desktop_pet.todo_context import build_todo_context
from src.maisaka.builtin_tool import schedule
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.services.schedules.repository import ScheduleRepository, read_schedule_items, schedule_path
from src.services.schedules.service import ScheduleService
from src.services.schedules.store import TodoStore
from src.webui.routers import desktop_pet


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_manager, "resolve_sessions_by_target", lambda **_: [SimpleNamespace(session_id="owner")])
    monkeypatch.setattr(chat_manager, "get_session_name", lambda sid: "聊天 " + sid)
    monkeypatch.setattr(chat_manager, "get_session_by_session_id", lambda sid: SimpleNamespace(session_id=sid))
    monkeypatch.setattr("src.desktop_pet.chat_tools.is_owner_chat", lambda sid: sid == "owner")
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": False})


def add(repository: ScheduleRepository, session_id: str, **options: Any) -> Dict[str, Any]:
    return repository.execute(
        {
            "action": "add",
            "text": session_id + " 的事项",
            "options": {
                "session_id": session_id,
                "session_name": "聊天 " + session_id,
                "kind": "bot",
                **options,
            },
        },
        session_id,
    )["item"]


def test_only_changed_session_is_written_and_restart_keeps_items(tmp_path: Path) -> None:
    repository = ScheduleRepository(tmp_path)
    first = add(repository, "group-a")
    second = add(repository, "group-b")
    original = (tmp_path / "group-b.json").read_bytes()
    repository.execute({"action": "complete", "todo_id": first["id"]}, "group-a")
    assert (tmp_path / "group-b.json").read_bytes() == original
    assert {path.name for path in tmp_path.glob("*.json")} == {"group-a.json", "group-b.json"}
    recovered = ScheduleRepository(tmp_path)
    assert recovered.list(session_id="group-a") == []
    assert recovered.list(True, "group-a")[0]["status"] == "completed"
    assert recovered.list(session_id="group-b")[0]["id"] == second["id"]


@pytest.mark.parametrize("action", ["update", "cancel", "complete", "delete", "claim_condition"])
def test_scoped_command_cannot_access_other_session(tmp_path: Path, action: str) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "group-a", condition="测试条件")
    with pytest.raises(ValueError, match="当前聊天中不存在"):
        repository.execute(
            {"action": action, "todo_id": item["id"], "revision": item["revision"], "evidence": "证据"}, "owner"
        )
    assert repository.list(session_id="owner") == []
    assert repository.list(session_id="group-a")[0]["status"] == "pending"


def test_global_window_add_resolves_real_owner(tmp_path: Path, sessions) -> None:
    repository = ScheduleRepository(tmp_path)
    item = repository.execute({"action": "add", "text": "窗口提醒"}, None)["item"]
    assert item["session_id"] == "owner"
    assert json.loads((tmp_path / "owner.json").read_text(encoding="utf-8"))[0] == item
    with pytest.raises(ValueError, match="不能修改日程所属聊天"):
        repository.execute({"action": "update", "todo_id": item["id"], "options": {"session_id": "other"}}, None)


def test_migration_preserves_ids_history_images_and_original_backup(tmp_path: Path, sessions) -> None:
    from PIL import Image

    legacy_path = tmp_path / "plugins" / "sengokucola.desktop-pet" / "todos.json"
    legacy = TodoStore(legacy_path)
    owner = legacy.add("旧主人提醒")
    group = legacy.add("群日程", session_id="group-a", session_name="群聊", kind="bot")
    legacy.done(group["id"])
    stream = BytesIO()
    Image.new("RGB", (1, 1)).save(stream, format="PNG")
    image_id = legacy._store_image("data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii"))
    owner = legacy.update(owner["id"], images=[image_id])
    original = legacy_path.read_bytes()
    directory = tmp_path / "schedules"
    repository = ScheduleRepository(directory, legacy_path)
    assert not legacy_path.exists()
    (backup,) = legacy_path.parent.glob("todos.json.migrated-*.bak")
    assert backup.read_bytes() == original
    assert repository.list(session_id="owner")[0]["id"] == owner["id"]
    assert repository.list(session_id="owner")[0]["revision"] == owner["revision"]
    assert repository.list(True, "group-a")[0]["status"] == "completed"
    assert (directory / "todo_images" / image_id).read_bytes() == stream.getvalue()
    assert repository.execute({"action": "image", "image_id": image_id}, None)["data_url"].startswith(
        "data:image/png;base64,"
    )
    assert len(ScheduleRepository(directory, legacy_path).list(True)) == 2


def test_interrupted_migration_resumes_without_duplicates_or_overwriting(tmp_path: Path, monkeypatch) -> None:
    legacy_path = tmp_path / "legacy" / "todos.json"
    legacy = TodoStore(legacy_path)
    first = legacy.add("A", session_id="group-a")
    legacy.add("B", session_id="group-b")
    directory = tmp_path / "schedules"
    save = TodoStore._save

    def fail_second(store: TodoStore, items):
        if store._path.name == "group-b.json":
            raise OSError("迁移中断")
        return save(store, items)

    with monkeypatch.context() as patch:
        patch.setattr(TodoStore, "_save", fail_second)
        with pytest.raises(OSError, match="迁移中断"):
            ScheduleRepository(directory, legacy_path)
    assert legacy_path.exists()
    migrated = TodoStore(directory / "group-a.json")
    migrated.done(first["id"])
    repository = ScheduleRepository(directory, legacy_path)
    assert len(repository.list(True)) == 2
    assert repository.list(True, "group-a")[0]["status"] == "completed"
    assert not legacy_path.exists()


def test_missing_owner_fails_without_inventing_id_or_changing_legacy(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "legacy.json"
    TodoStore(path).add("未分配主人事项")
    original = path.read_bytes()
    monkeypatch.setattr(chat_manager, "resolve_sessions_by_target", lambda **_: [])
    directory = tmp_path / "schedules"
    with pytest.raises(ValueError, match="唯一的主人会话"):
        ScheduleRepository(directory, path)
    assert path.read_bytes() == original
    assert not list(directory.glob("*.json"))


@pytest.mark.parametrize("session_id", ["", "../outside", "a/b", "a\\b", "C:outside"])
def test_session_filename_cannot_escape_directory(tmp_path: Path, session_id: str) -> None:
    with pytest.raises(ValueError):
        schedule_path(tmp_path, session_id)


def test_snapshot_and_webui_read_new_files_without_loading_old_storage(tmp_path: Path, monkeypatch, sessions) -> None:
    repository = ScheduleRepository(tmp_path)
    add(repository, "owner")
    add(repository, "group-a")
    monkeypatch.setattr("src.desktop_pet.todo_context.schedules_directory", lambda: tmp_path)
    monkeypatch.setattr("src.desktop_pet.todo_context.is_owner_chat", lambda sid: sid == "owner")
    monkeypatch.setattr("src.desktop_pet.todo_context.load_prompt", lambda name, **args: args["todos"])
    snapshot = json.loads(build_todo_context("owner"))
    assert [item["session_id"] for item in snapshot] == ["owner"]
    assert build_todo_context("group-a") == ""
    monkeypatch.setattr("src.webui.routers.desktop_pet.schedules_directory", lambda: tmp_path)
    assert desktop_pet._todo_summary()["pending"] == 2
    assert len(read_schedule_items(tmp_path)) == 2


def test_disabled_desktop_pet_skips_todo_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"enabled": False})
    read = Mock()
    monkeypatch.setattr(desktop_pet, "_todo_summary", read)
    response = desktop_pet.status()
    read.assert_not_called()
    assert response == {"enabled": False, "todos": None}


def test_pet_status_distinguishes_broken_schedules_from_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"enabled": True, "ready": True, "bubble": "你好"}
    monkeypatch.setattr(desktop_pet_service, "status", lambda: state)
    monkeypatch.setattr(desktop_pet, "schedules_directory", lambda: tmp_path)
    assert desktop_pet.status() == {**state, "todos": {"pending": 0, "items": []}}
    add(ScheduleRepository(tmp_path), "owner")
    (tmp_path / "broken.json").write_text("[", encoding="utf-8")
    assert desktop_pet.status() == {**state, "todos": None}


@pytest.mark.asyncio
async def test_schedule_records_senders_and_wakes_with_their_ids(tmp_path: Path, monkeypatch, sessions) -> None:
    service = ScheduleService(tmp_path)
    service._store = ScheduleRepository(tmp_path)
    monkeypatch.setattr(schedule, "schedule_service", service)
    monkeypatch.setattr(schedule, "is_owner_chat", lambda _: False)
    users = [UserInfo("001", "小林", "林同学"), UserInfo("002", "小周")]
    messages = {
        str(i): SimpleNamespace(session_id="group-a", message_info=MessageInfo(user)) for i, user in enumerate(users)
    }
    runtime = Mock(session_id="group-a")
    runtime.find_source_message_by_id.side_effect = messages.get
    ctx = BuiltinToolRuntimeContext(Mock(), runtime)
    result = await schedule.handle_tool(
        ctx,
        ToolInvocation(
            "schedule",
            {
                "action": "add",
                "text": "讨论作业",
                "delay_seconds": 60,
                "trigger_message_ids": ["0", "1", "0"],
            },
        ),
    )
    assert result.success, result.error_message
    expected = [{"name": "林同学", "user_id": "001"}, {"name": "小周", "user_id": "002"}]
    assert result.structured_content["item"]["trigger_people"] == expected
    service._store = ScheduleRepository(tmp_path)
    monkeypatch.setattr(
        "src.services.schedules.store.time.time", lambda: result.structured_content["item"]["due_at"] + 1
    )
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    monkeypatch.setattr("src.services.schedules.service.load_prompt", lambda _, schedule: schedule)
    await service.tick()
    assert json.loads(runtime.enqueue_internal_task.call_args.kwargs["text"])["trigger_people"] == expected


@pytest.mark.asyncio
async def test_start_migrates_then_schedules_and_recovery_is_per_session(tmp_path: Path, monkeypatch, sessions) -> None:
    legacy_path = tmp_path / "legacy.json"
    old = TodoStore(legacy_path)
    group = old.add("到期任务", session_id="group-a", kind="bot", due_at="2035-01-01T00:00:00+00:00")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = ScheduleService(tmp_path / "schedules", legacy_path)
    service._run = AsyncMock()
    service._refresh_desktop = Mock()
    runtime = SimpleNamespace(enqueue_internal_task=Mock())
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    try:
        await service.start()
        await service.tick()
        await service.tick()
        runtime.enqueue_internal_task.assert_called_once()
        items = (await service.command({"action": "list"}, session_id="group-a"))["items"]
        assert items[0]["id"] == group["id"] and items[0]["status"] == "triggered"
    finally:
        await service.stop()
    recovered = ScheduleRepository(tmp_path / "schedules")
    assert recovered.list(session_id="group-a")[0]["status"] == "triggered"


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["group-a", "group-b"])
async def test_session_write_failure_does_not_strand_other_delivery(
    tmp_path: Path, monkeypatch, sessions, failing: str
) -> None:
    repository = ScheduleRepository(tmp_path)
    add(repository, "group-a", due_at="2035-01-01T00:00:00+00:00")
    add(repository, "group-b", due_at="2035-01-01T00:00:00+00:00")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = ScheduleService(tmp_path)
    service._store = repository
    service._refresh_desktop = Mock()
    runtime = SimpleNamespace(enqueue_internal_task=Mock())
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    save = TodoStore._save

    def fail_one(store: TodoStore, items):
        if store._path.stem == failing:
            raise OSError("单个文件写入失败")
        return save(store, items)

    with monkeypatch.context() as patch:
        patch.setattr(TodoStore, "_save", fail_one)
        with pytest.raises(OSError, match="单个文件写入失败"):
            await service.tick()
    other = "group-b" if failing == "group-a" else "group-a"
    assert repository.list(session_id=other)[0]["status"] == "triggered"
    assert repository.list(session_id=failing)[0]["status"] == "pending"
    await service.tick()
    assert runtime.enqueue_internal_task.call_count == 2


def _service(tmp_path: Path, repository: ScheduleRepository) -> ScheduleService:
    service = ScheduleService(tmp_path)
    service._store = repository
    service._refresh_desktop = Mock()
    return service


@pytest.mark.asyncio
async def test_user_reminder_empty_timeout_marks_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", due_at="2035-01-01T00:00:00+00:00", kind="user")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = _service(tmp_path, repository)
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": True})
    monkeypatch.setattr(desktop_pet_service, "control", AsyncMock(return_value={"ready": True}))
    monkeypatch.setattr(desktop_pet_service, "_command", AsyncMock(side_effect=TimeoutError()))
    await service.tick()
    stored = ScheduleRepository(tmp_path).list(True, "owner")[0]
    assert stored["id"] == item["id"]
    assert stored["status"] == "failed"
    assert stored["error"] == "TimeoutError"


@pytest.mark.asyncio
async def test_dispatch_exception_with_message_preserves_error_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sessions,
) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", due_at="2035-01-01T00:00:00+00:00", kind="user")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = _service(tmp_path, repository)
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": True})
    monkeypatch.setattr(desktop_pet_service, "control", AsyncMock(return_value={"ready": True}))
    monkeypatch.setattr(desktop_pet_service, "_command", AsyncMock(side_effect=RuntimeError("连接断开")))
    await service.tick()
    stored = ScheduleRepository(tmp_path).list(True, "owner")[0]
    assert stored["id"] == item["id"]
    assert stored["status"] == "failed"
    assert stored["error"] == "连接断开"


def _count_dispatches(service: ScheduleService, monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    original = service.dispatch

    async def dispatch(item: Dict[str, Any]) -> None:
        counts[item["id"]] = counts.get(item["id"], 0) + 1
        await original(item)

    monkeypatch.setattr(service, "dispatch", dispatch)
    return counts


def _fail_first_triggered_save(monkeypatch: pytest.MonkeyPatch, todo_id: str) -> None:
    save = TodoStore._save
    failed = {"once": False}

    def fail_once(store: TodoStore, items: List[Dict[str, Any]]) -> None:
        if not failed["once"] and any(item["id"] == todo_id and item["status"] == "triggered" for item in items):
            failed["once"] = True
            raise OSError("disk full")
        return save(store, items)

    monkeypatch.setattr(TodoStore, "_save", fail_once)


@pytest.mark.asyncio
async def test_finish_oserror_recovers_receipt_and_dispatches_remaining_items_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sessions,
) -> None:
    repository = ScheduleRepository(tmp_path)
    first = add(repository, "group-a", due_at="2035-01-01T00:00:00+00:00")
    second = add(repository, "group-a", due_at="2035-01-01T00:00:00+00:00")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = _service(tmp_path, repository)
    runtime = SimpleNamespace(enqueue_internal_task=Mock())
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    monkeypatch.setattr("src.services.schedules.service.load_prompt", lambda _, schedule: schedule)
    counts = _count_dispatches(service, monkeypatch)
    _fail_first_triggered_save(monkeypatch, first["id"])
    await service.tick()
    await service.tick()
    stored = {item["id"]: item for item in ScheduleRepository(tmp_path).list(True, "group-a")}
    assert stored[first["id"]]["status"] == "triggered"
    assert stored[second["id"]]["status"] == "triggered"
    assert counts[first["id"]] == 1
    assert counts[second["id"]] == 1


@pytest.mark.asyncio
async def test_cancel_after_receipt_write_failure_persists_the_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sessions,
) -> None:
    repository = ScheduleRepository(tmp_path)
    first = add(repository, "group-a", due_at="2035-01-01T00:00:00+00:00")
    add(repository, "group-a", due_at="2035-01-01T00:00:00+00:00")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = _service(tmp_path, repository)
    runtime = SimpleNamespace(enqueue_internal_task=Mock())
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    monkeypatch.setattr("src.services.schedules.service.load_prompt", lambda _, schedule: schedule)
    _fail_first_triggered_save(monkeypatch, first["id"])
    await service.tick()
    await service.command({"action": "cancel", "todo_id": first["id"]}, session_id="group-a")
    await service.tick()
    stored = next(item for item in ScheduleRepository(tmp_path).list(True, "group-a") if item["id"] == first["id"])
    assert stored["status"] == "cancelled"


@pytest.mark.asyncio
async def test_deleted_todo_does_not_block_pending_receipt_or_next_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    repository = ScheduleRepository(tmp_path)
    first = add(repository, "owner", delay_seconds=10)
    second = add(repository, "owner", delay_seconds=10)
    third = add(repository, "z-group", delay_seconds=50)
    service = _service(tmp_path, repository)
    dispatch = AsyncMock()
    monkeypatch.setattr(service, "dispatch", dispatch)
    _fail_first_triggered_save(monkeypatch, first["id"])
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: first["due_at"] + 1)
    await service.tick()
    await service.command({"action": "delete", "todo_id": first["id"]})
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: third["due_at"] + 1)
    await service.tick()
    await service.tick()
    assert sorted(call.args[0]["id"] for call in dispatch.await_args_list) == sorted(
        [item["id"] for item in (first, second, third)]
    )
    assert {item["id"]: item["status"] for item in ScheduleRepository(tmp_path).list()} == {
        second["id"]: "triggered",
        third["id"]: "triggered",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_receipt_write_failure_retries_only_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions, shutdown: bool
) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", delay_seconds=1)
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: item["due_at"] + 1)
    service = _service(tmp_path, repository)
    dispatch = AsyncMock()
    monkeypatch.setattr(service, "dispatch", dispatch)
    _fail_first_triggered_save(monkeypatch, item["id"])
    await service.tick()
    assert repository.list()[0]["status"] == "triggered"
    assert read_schedule_items(tmp_path)[0]["status"] == "dispatching"
    if shutdown:
        await service.stop()
    else:
        await service.tick()
    assert read_schedule_items(tmp_path)[0]["status"] == "triggered"
    dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_receipt_programming_error_is_not_retried(tmp_path: Path, monkeypatch, sessions) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", delay_seconds=1)
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: item["due_at"] + 1)
    service = _service(tmp_path, repository)
    monkeypatch.setattr(service, "dispatch", AsyncMock())
    finish = Mock(side_effect=TypeError("回执字段错误"))
    monkeypatch.setattr(TodoStore, "finish", finish)
    with pytest.raises(TypeError, match="回执字段错误"):
        await service.tick()
    await service.tick()
    finish.assert_called_once()


@pytest.mark.asyncio
async def test_tick_only_claims_sessions_with_deliverable_timers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    repository = ScheduleRepository(tmp_path)
    due = add(repository, "due", delay_seconds=1)
    add(repository, "later", delay_seconds=90)
    add(repository, "owner", delay_seconds=1, kind="user")
    add(repository, "conditional", delay_seconds=1, condition="等候确认")
    add(repository, "undated")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: due["due_at"] + 2)
    service = _service(tmp_path, repository)
    monkeypatch.setattr(service, "dispatch", AsyncMock())
    claims = []
    claim_due = TodoStore.claim_due

    def record_claim(store: TodoStore, kind=None):
        claims.append(store._path.stem)
        return claim_due(store, kind)

    monkeypatch.setattr(TodoStore, "claim_due", record_claim)
    await service.tick()
    await service.tick()
    assert claims == ["due"]
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": True})
    await service.tick()
    assert claims == ["due", "owner"]


@pytest.mark.asyncio
async def test_invalid_due_time_in_one_file_does_not_block_other_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    (tmp_path / "broken.json").write_text(
        json.dumps([{"session_id": "broken", "id": "bad", "due_at": "invalid"}]), encoding="utf-8"
    )
    repository = ScheduleRepository(tmp_path)
    due = add(repository, "group", delay_seconds=1)
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: due["due_at"] + 1)
    service = _service(tmp_path, repository)
    monkeypatch.setattr(service, "dispatch", AsyncMock())
    with pytest.raises(TypeError) as raised:
        await service.tick()
    assert repository.list(session_id="group")[0]["status"] == "triggered"
    assert "broken" in "".join(raised.value.__notes__)


@pytest.mark.asyncio
async def test_waiting_for_desktop_only_blocks_changes_to_the_same_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    repository = ScheduleRepository(tmp_path)
    owner = add(repository, "owner", kind="user", delay_seconds=1)
    other = add(repository, "z-group", delay_seconds=1)
    service = _service(tmp_path, repository)
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: other["due_at"] + 1)
    entered, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wait_for_desktop(command):
        entered.set()
        await release.wait()

    runtime = SimpleNamespace(enqueue_internal_task=Mock(side_effect=lambda **_: delivered.set()))
    monkeypatch.setattr(heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=runtime))
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": True})
    monkeypatch.setattr(desktop_pet_service, "control", AsyncMock())
    monkeypatch.setattr(desktop_pet_service, "_command", wait_for_desktop)
    tick = asyncio.create_task(service.tick())
    await asyncio.wait_for(entered.wait(), 2)
    cancel = asyncio.create_task(service.command({"action": "cancel", "todo_id": owner["id"]}))
    try:
        async with asyncio.timeout(2):
            await delivered.wait()
            await service.command({"action": "list"}, session_id="z-group")
            assert not cancel.done()
    finally:
        release.set()
        await asyncio.gather(tick, cancel)
    assert repository.list(True, "owner")[0]["status"] == "cancelled"
    assert repository.list(True, "z-group")[0]["status"] == "triggered"


@pytest.mark.asyncio
async def test_resaving_while_delivering_does_not_reopen_a_sent_reminder(tmp_path: Path, monkeypatch, sessions) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", delay_seconds=1)
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: item["due_at"] + 1)
    service = _service(tmp_path, repository)
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(_item: Dict[str, Any]) -> None:
        entered.set()
        await release.wait()

    dispatch = AsyncMock(side_effect=send)
    monkeypatch.setattr(service, "dispatch", dispatch)
    tick = asyncio.create_task(service.tick())
    await asyncio.wait_for(entered.wait(), 2)
    edit = asyncio.create_task(service.command({"action": "update", "todo_id": item["id"], "text": item["text"]}))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(tick, edit)
    await service.tick()
    dispatch.assert_awaited_once()
    assert read_schedule_items(tmp_path)[0]["status"] == "triggered"


@pytest.mark.asyncio
async def test_condition_timeout_has_a_failed_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", condition="出发", kind="user")
    service = _service(tmp_path, repository)
    monkeypatch.setattr("src.desktop_pet.service.schedule_service", service)
    monkeypatch.setattr(service, "dispatch", AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(TimeoutError):
        await desktop_pet_service.trigger_condition_todo(item["id"], item["revision"], "已出发", session_id="owner")
    stored = ScheduleRepository(tmp_path).list(True, "owner")[0]
    assert stored["status"] == "failed"
    assert stored["error"] == "TimeoutError"


def test_readonly_list_for_missing_session_does_not_cache_empty_store(tmp_path: Path) -> None:
    repository = ScheduleRepository(tmp_path)
    assert repository.list(session_id="never-scheduled") == []
    assert "never-scheduled" not in repository._stores
    assert not (tmp_path / "never-scheduled.json").exists()
    assert repository.due_sessions(None) == ([], [])
    with pytest.raises(ValueError):
        repository.list(session_id="../escape")


@pytest.mark.asyncio
async def test_schedule_service_uses_public_desktop_pet_methods_with_sound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions
) -> None:
    repository = ScheduleRepository(tmp_path)
    item = add(repository, "owner", due_at="2035-01-01T00:00:00+00:00", kind="user")
    monkeypatch.setattr("src.services.schedules.store.time.time", lambda: 2100000000.0)
    service = ScheduleService(tmp_path)
    service._store = repository

    refresh = Mock()
    monkeypatch.setattr(desktop_pet_service, "refresh_todos", refresh)
    monkeypatch.setattr(desktop_pet_service, "status", lambda: {"ready": True})
    control = AsyncMock()
    sent: list[Dict[str, Any]] = []

    async def capture_command(command: Dict[str, Any]) -> None:
        sent.append(command)

    monkeypatch.setattr(desktop_pet_service, "control", control)
    monkeypatch.setattr(desktop_pet_service, "_command", capture_command)
    await service.tick()

    control.assert_awaited_once_with("show")
    assert len(sent) == 1
    assert sent[0]["type"] == "reply"
    assert "sound" in sent[0]
    assert item["text"] in sent[0]["parts"][0]["text"]
    refresh.assert_called_once()

    refresh.reset_mock()
    await service.command({"action": "add", "text": "新事项"})
    refresh.assert_called_once()
