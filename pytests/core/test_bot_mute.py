import asyncio
import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from src.chat.heart_flow.heartflow_manager import ChatPausedError, HeartflowManager
from src.chat.message_receive.chat_manager import BotChatSession, chat_manager
from src.core import bot_mute
from src.core.bot_mute import BotMuteManager, parse_mute_event
from src.core.chat_pause import ChatPauseState
from src.maisaka.runtime import MaisakaHeartFlowChatting


def _event_message(session_id: str, event: dict, group_id: str = "888"):
    return SimpleNamespace(
        is_notify=True,
        session_id=session_id,
        message_info=SimpleNamespace(
            group_info=SimpleNamespace(group_id=group_id, group_name="测试群"),
            additional_config={bot_mute.PLATFORM_EVENT_KEY: event},
        ),
    )


def _mute(target: str = "self", *, group_id: str = "888", duration: int = 0) -> dict:
    return {"type": "group_mute", "target": target, "group_id": group_id, "duration": duration}


def _unmute(target: str = "self", *, group_id: str = "888") -> dict:
    return {"type": "group_unmute", "target": target, "group_id": group_id}


@pytest.fixture
def manager(monkeypatch, tmp_path):
    stop = AsyncMock()
    from src.chat.heart_flow import heartflow_manager as manager_module

    monkeypatch.setattr(manager_module.heartflow_manager, "stop_paused_chats", stop)
    monkeypatch.setattr(BotMuteManager, "_enabled", staticmethod(lambda: True))
    clock = {"now": 1000000.0}
    monkeypatch.setattr(bot_mute.time, "time", lambda: clock["now"])
    path = tmp_path / "bot_mute_state.json"
    return BotMuteManager(path), stop, path, clock


@pytest.mark.asyncio
async def test_self_mute_silences_and_unmute_resumes(manager):
    mgr, stop, _, clock = manager
    assert await mgr.on_message(_event_message("sess-1", _mute("self", duration=600))) is True
    assert mgr.is_muted("sess-1")
    assert stop.await_count == 1
    # 重复推送同一禁言事件保持幂等：不重复停止会话，也不后移解除时间。
    clock["now"] += 2
    assert await mgr.on_message(_event_message("sess-1", _mute("self", duration=600))) is True
    assert stop.await_count == 1
    assert mgr._records["sess-1"].self_lift_time == 1000600
    assert await mgr.on_message(_event_message("sess-1", _unmute("self"))) is True
    assert not mgr.is_muted("sess-1")


@pytest.mark.asyncio
async def test_duplicate_mute_without_duration_keeps_existing_expiry(manager):
    mgr, stop, _, clock = manager
    await mgr.on_message(_event_message("sess-dup", _mute("self", duration=600)))
    clock["now"] += 5
    # 重复推送缺少时长时，不能把已知的定时禁言改成永久禁言。
    assert await mgr.on_message(_event_message("sess-dup", _mute("self", duration=0))) is True
    assert mgr._records["sess-dup"].self_lift_time == 1000600
    assert stop.await_count == 1
    # 到期后 is_muted 立即反映到期，不依赖轮询。
    clock["now"] = 1000601
    assert not mgr.is_muted("sess-dup")


@pytest.mark.asyncio
async def test_unknown_duration_then_explicit_duration_is_adopted(manager):
    mgr, _, _, clock = manager
    await mgr.on_message(_event_message("sess-adopt", _mute("self", duration=0)))
    assert mgr._records["sess-adopt"].self_lift_time == -1
    clock["now"] += 10
    await mgr.on_message(_event_message("sess-adopt", _mute("self", duration=300)))
    assert mgr._records["sess-adopt"].self_lift_time == 1000310


@pytest.mark.asyncio
async def test_whole_group_mute_silences_and_unmute_resumes(manager):
    mgr, stop, _, _ = manager
    assert await mgr.on_message(_event_message("sess-2", _mute("all"))) is True
    assert mgr.is_muted("sess-2")
    assert stop.await_count == 1
    assert await mgr.on_message(_event_message("sess-2", _unmute("all"))) is True
    assert not mgr.is_muted("sess-2")


@pytest.mark.asyncio
async def test_legacy_platform_notice_fields_are_ignored(manager):
    mgr, stop, path, _ = manager
    message = SimpleNamespace(
        is_notify=True,
        session_id="sess-3",
        message_info=SimpleNamespace(
            group_info=SimpleNamespace(group_id="888"),
            additional_config={
                "napcat_notice_type": "group_ban",
                "napcat_notice_sub_type": "ban",
                "napcat_notice_payload": {"group_id": "888", "user_id": "10001", "sub_type": "ban"},
            },
        ),
    )
    assert await mgr.on_message(message) is False
    assert not mgr.is_muted("sess-3")
    assert stop.await_count == 0
    assert not path.exists()


@pytest.mark.asyncio
async def test_mute_expires_and_resumes(manager):
    mgr, _, _, clock = manager
    await mgr.on_message(_event_message("sess-4", _mute("self", duration=600)))
    clock["now"] = 1000601.0
    await mgr._expire_records()
    assert not mgr.is_muted("sess-4")
    assert "sess-4" not in mgr._records


@pytest.mark.asyncio
async def test_self_and_whole_mute_tracked_independently(manager):
    mgr, _, _, _ = manager
    await mgr.on_message(_event_message("sess-5", _mute("self", duration=600)))
    await mgr.on_message(_event_message("sess-5", _mute("all")))
    assert await mgr.on_message(_event_message("sess-5", _unmute("self"))) is True
    assert mgr.is_muted("sess-5")
    assert await mgr.on_message(_event_message("sess-5", _unmute("all"))) is True
    assert not mgr.is_muted("sess-5")


@pytest.mark.asyncio
async def test_state_persists_and_restores_on_start(manager, monkeypatch):
    mgr, _, path, _ = manager
    await mgr.on_message(_event_message("sess-6", _mute("self", duration=600)))
    restored_stop = AsyncMock()
    from src.chat.heart_flow import heartflow_manager as manager_module

    monkeypatch.setattr(manager_module.heartflow_manager, "stop_paused_chats", restored_stop)
    restored = BotMuteManager(path)
    await restored.start()
    try:
        assert restored.is_muted("sess-6")
        assert restored_stop.await_count == 1
    finally:
        await restored.stop()


@pytest.mark.asyncio
async def test_unknown_duration_not_restored_after_restart(manager, monkeypatch):
    mgr, _, path, _ = manager
    await mgr.on_message(_event_message("sess-unknown", _mute("all")))
    restored_stop = AsyncMock()
    from src.chat.heart_flow import heartflow_manager as manager_module

    monkeypatch.setattr(manager_module.heartflow_manager, "stop_paused_chats", restored_stop)
    restored = BotMuteManager(path)
    await restored.start()
    try:
        # 无法验证是否仍有效的无期限记录不恢复，等待适配器重放当前仍生效的禁言。
        assert not restored.is_muted("sess-unknown")
        assert restored_stop.await_count == 0
        assert json.loads(path.read_text(encoding="utf-8")) == []
    finally:
        await restored.stop()


@pytest.mark.asyncio
async def test_concurrent_start_creates_single_poller(manager, monkeypatch):
    mgr, stop, path, _ = manager
    await mgr.on_message(_event_message("sess-concurrent", _mute("self", duration=600)))
    stop.reset_mock()

    async def slow_stop():
        await asyncio.sleep(0)

    stop.side_effect = slow_stop
    restored = BotMuteManager(path)
    try:
        await asyncio.gather(restored.start(), restored.start())
        assert stop.await_count == 1
        assert restored._poll_task is not None
    finally:
        await restored.stop()


@pytest.mark.asyncio
async def test_disabled_switch_ignores_event(manager, monkeypatch):
    mgr, stop, path, _ = manager
    monkeypatch.setattr(BotMuteManager, "_enabled", staticmethod(lambda: False))
    assert await mgr.on_message(_event_message("sess-7", _mute("self", duration=600))) is False
    assert not mgr.is_muted("sess-7")
    assert stop.await_count == 0
    assert not path.exists()


@pytest.mark.asyncio
async def test_disabled_switch_clears_persisted_state(manager, monkeypatch):
    mgr, _, path, _ = manager
    await mgr.on_message(_event_message("sess-8", _mute("self", duration=600)))
    assert path.exists()
    monkeypatch.setattr(BotMuteManager, "_enabled", staticmethod(lambda: False))
    assert not mgr.is_muted("sess-8")

    restored = BotMuteManager(path)
    await restored.start()
    try:
        assert not restored.is_muted("sess-8")
        assert json.loads(path.read_text(encoding="utf-8")) == []
    finally:
        await restored.stop()


@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"platform_event": "group_mute"},
        {"platform_event": {"type": "unknown", "target": "self"}},
        {"platform_event": {"type": "group_mute", "target": "other"}},
    ],
)
def test_parse_mute_event_rejects_invalid_payload(config):
    assert parse_mute_event(config) is None


def test_parse_mute_event_normalizes_duration_and_replay():
    event = parse_mute_event({"platform_event": {**_mute("self", duration=-5), "is_replay": "false"}})
    assert event is not None
    assert event.duration == 0
    assert event.target == "self"
    assert event.is_replay is False


@pytest.mark.asyncio
async def test_mute_union_with_manual_pause(manager, monkeypatch):
    mgr, _, _, _ = manager
    from src.chat.heart_flow import heartflow_manager as manager_module

    state = ChatPauseState()
    monkeypatch.setattr(manager_module, "chat_pause_state", state)
    monkeypatch.setattr(manager_module, "bot_mute_manager", mgr)
    sessions = {"group-id": BotChatSession("group-id", "qq", group_id="888", group_name="测试群")}
    monkeypatch.setattr(chat_manager, "sessions", sessions)

    await mgr.on_message(_event_message("group-id", _mute("self", duration=600)))
    # /online group 清除手动暂停时，不应解除禁言静默
    state.set_type(True, True)
    state.set_type(True, False)
    assert mgr.is_muted("group-id")

    flow_manager = HeartflowManager()
    chat = SimpleNamespace(chat_stream=sessions["group-id"], stop=AsyncMock())
    flow_manager.heartflow_chat_list["group-id"] = cast(MaisakaHeartFlowChatting, chat)
    with pytest.raises(ChatPausedError):
        await flow_manager.get_or_create_heartflow_chat("group-id")
    await flow_manager.stop_paused_chats()
    chat.stop.assert_awaited_once()
    assert "group-id" not in flow_manager.heartflow_chat_list

    # 解禁时不应解除管理员手动 /offline 的暂停
    state.set_session("group-id", True, True)
    await mgr.on_message(_event_message("group-id", _unmute("self")))
    assert not mgr.is_muted("group-id")
    assert state.is_paused("group-id", True)
    with pytest.raises(ChatPausedError):
        await flow_manager.get_or_create_heartflow_chat("group-id")


@pytest.mark.asyncio
async def test_remute_with_new_duration_updates_expiry(manager):
    mgr, _, _, clock = manager
    await mgr.on_message(_event_message("sess-remute", _mute("self", duration=600)))
    assert mgr._records["sess-remute"].self_lift_time == 1000600
    clock["now"] += 60
    # 再次禁言给出新的时长：更新到期时间，而不是当成重复推送忽略。
    assert await mgr.on_message(_event_message("sess-remute", _mute("self", duration=3600))) is True
    assert mgr._records["sess-remute"].self_lift_time == 1003660
    clock["now"] = 1000601
    assert mgr.is_muted("sess-remute")
    clock["now"] = 1003661
    assert not mgr.is_muted("sess-remute")


@pytest.mark.asyncio
async def test_remute_with_same_duration_does_not_extend(manager):
    mgr, _, _, clock = manager
    await mgr.on_message(_event_message("sess-same", _mute("self", duration=600)))
    clock["now"] += 60
    await mgr.on_message(_event_message("sess-same", _mute("self", duration=600)))
    assert mgr._records["sess-same"].self_lift_time == 1000600


@pytest.mark.asyncio
async def test_whole_remute_with_new_duration_updates_expiry(manager):
    mgr, _, _, clock = manager
    await mgr.on_message(_event_message("sess-whole-remute", _mute("all", duration=600)))
    assert mgr._records["sess-whole-remute"].whole_lift_time == 1000600
    clock["now"] += 5
    # 相同时长重复推送不顺延。
    await mgr.on_message(_event_message("sess-whole-remute", _mute("all", duration=600)))
    assert mgr._records["sess-whole-remute"].whole_lift_time == 1000600
    clock["now"] += 55
    await mgr.on_message(_event_message("sess-whole-remute", _mute("all", duration=1800)))
    assert mgr._records["sess-whole-remute"].whole_lift_time == 1001860
    clock["now"] = 1000601
    assert mgr.is_muted("sess-whole-remute")
    clock["now"] = 1001861
    assert not mgr.is_muted("sess-whole-remute")


@pytest.mark.asyncio
async def test_replay_remaining_duration_keeps_expiry(manager):
    mgr, _, _, clock = manager
    await mgr.on_message(_event_message("sess-replay", _mute("self", duration=600)))
    clock["now"] += 100
    # 适配器重放发送的是剩余秒数：更新后绝对到期时间保持不变。
    await mgr.on_message(_event_message("sess-replay", {**_mute("self", duration=500), "is_replay": True}))
    assert mgr._records["sess-replay"].self_lift_time == 1000600
