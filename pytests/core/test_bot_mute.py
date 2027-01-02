"""机器人群禁言静默状态与集成链路单元测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional, Set, cast
from unittest.mock import AsyncMock

import json
import pytest

from src.chat.heart_flow import heartflow_manager as heartflow_manager_module
from src.chat.heart_flow.heartflow_manager import ChatPausedError, HeartflowManager
from src.chat.heart_flow.heartflow_message_processor import HeartFCMessageReceiver
from src.chat.message_receive import bot as bot_module
from src.chat.message_receive.chat_manager import BotChatSession, chat_manager
from src.chat.message_receive.message import SessionMessage
from src.core import bot_mute as bot_mute_module
from src.core.bot_mute import (
    EVENT_GROUP_MUTE,
    EVENT_GROUP_UNMUTE,
    PLATFORM_EVENT_KEY,
    BotMuteManager,
    parse_mute_event,
)
from src.core.chat_pause import ChatPauseState
from src.maisaka.focus.group_runtime import FocusContextEntry, FocusGroupRuntime
from src.maisaka.focus.manager import FocusModeManager
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.platform_io.dedupe import InboundDelivery, current_delivery
from src.services import send_service
from src.webui.routers.chat import routes as chat_routes


def _event_message(
    session_id: str,
    event: Dict[str, Any],
    *,
    group_id: Optional[str] = "888",
    user_id: str = "",
    user_nickname: str = "",
    platform: str = "qq",
) -> SessionMessage:
    group_info = SimpleNamespace(group_id=group_id, group_name="测试群") if group_id is not None else None
    return cast(
        SessionMessage,
        SimpleNamespace(
            message_id=f"msg-{session_id}",
            is_notify=True,
            platform=platform,
            session_id=session_id,
            received_at=None,
            raw_message=SimpleNamespace(components=[]),
            message_info=SimpleNamespace(
                group_info=group_info,
                user_info=SimpleNamespace(user_id=user_id, user_nickname=user_nickname, user_cardname=None),
                additional_config={PLATFORM_EVENT_KEY: event},
            ),
        ),
    )


def _mute(
    target: str = "self",
    *,
    group_id: Optional[str] = "888",
    duration: int = 0,
    lift_time: Optional[int] = None,
    is_replay: bool = False,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"type": EVENT_GROUP_MUTE, "target": target}
    if group_id is not None:
        payload["group_id"] = group_id
    if duration:
        payload["duration"] = duration
    if lift_time is not None:
        payload["lift_time"] = lift_time
    if is_replay:
        payload["is_replay"] = True
    return payload


def _unmute(target: str = "self", *, group_id: Optional[str] = "888") -> Dict[str, Any]:
    payload: Dict[str, Any] = {"type": EVENT_GROUP_UNMUTE, "target": target}
    if group_id is not None:
        payload["group_id"] = group_id
    return payload


@pytest.fixture
def mute_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    stop = AsyncMock()
    monkeypatch.setattr(heartflow_manager_module.heartflow_manager, "stop_paused_chats", stop)
    monkeypatch.setattr(BotMuteManager, "_is_enabled", staticmethod(lambda: True))
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(bot_mute_module.time, "time", lambda: clock["now"])
    path = tmp_path / "bot_mute_state.json"
    return BotMuteManager(path), stop, path, clock


def test_parse_mute_event_protocol_and_validation() -> None:
    event = parse_mute_event(
        _event_message(
            "sess-parse",
            {
                "type": EVENT_GROUP_MUTE,
                "target": "all",
                "group_id": "888",
                "duration": 600,
                "lift_time": 1_000_600,
                "is_replay": True,
            },
        )
    )
    assert event is not None
    assert event.event_type == EVENT_GROUP_MUTE
    assert event.target == "all"
    assert event.group_id == "888"
    assert event.duration == 600
    assert event.lift_time == 1_000_600
    assert event.is_replay is True

    # 忽略平台原生字段，只认平台无关的 platform_event
    legacy = _event_message("sess-legacy", {})
    legacy.message_info.additional_config = {
        "napcat_notice_type": "group_ban",
        "napcat_notice_sub_type": "ban",
    }
    assert parse_mute_event(legacy) is None
    # 私聊、未知事件类型、错误目标和跨群编号均拒收
    assert parse_mute_event(_event_message("sess-priv", _mute("self"), group_id=None)) is None
    assert parse_mute_event(_event_message("sess-mismatch", _mute("self", group_id="999"))) is None
    assert parse_mute_event(_event_message("sess-bad-target", {"type": "group_mute", "target": "other"})) is None
    assert parse_mute_event(_event_message("sess-bad-type", {"type": "kick", "target": "self"})) is None


@pytest.mark.asyncio
async def test_self_and_whole_mute_independent_and_idempotent(mute_env: Any) -> None:
    mgr, stop, path, clock = mute_env

    assert await mgr.on_message(_event_message("sess-1", _mute("self", duration=600))) is True
    assert mgr.is_muted("sess-1")
    assert stop.await_count == 1

    # 抖动窗口内的重复推送保持幂等：不更改解除时间且不再重复 stop_paused_chats
    clock["now"] += 3
    assert await mgr.on_message(_event_message("sess-1", _mute("self", duration=600))) is False
    assert mgr._records["sess-1"].targets["self"].lift_time == 1_000_600
    assert stop.await_count == 1

    # 缺少时长的重复推送不覆盖已有定时到期时间
    assert await mgr.on_message(_event_message("sess-1", _mute("self", duration=0))) is False
    assert mgr._records["sess-1"].targets["self"].lift_time == 1_000_600

    # 叠加全体禁言；单独解禁 self 时整体仍保持静默，直到全体也解禁
    assert await mgr.on_message(_event_message("sess-1", _mute("all"))) is True
    assert await mgr.on_message(_event_message("sess-1", _unmute("self"))) is True
    assert mgr.is_muted("sess-1")
    assert await mgr.on_message(_event_message("sess-1", _unmute("all"))) is True
    assert not mgr.is_muted("sess-1")
    assert json.loads(path.read_text(encoding="utf-8")) == []


@pytest.mark.asyncio
async def test_unknown_duration_replay_renewal_and_explicit_lift_time(mute_env: Any) -> None:
    mgr, _, _, clock = mute_env

    # 未知时长随后收到明确时长时采纳新期限
    assert await mgr.on_message(_event_message("sess-a", _mute("self", duration=0))) is True
    assert mgr._records["sess-a"].targets["self"].lift_time is None
    clock["now"] += 10
    assert await mgr.on_message(_event_message("sess-a", _mute("self", duration=300))) is True
    assert mgr._records["sess-a"].targets["self"].lift_time == 1_000_310

    # is_replay=True 对已有定时记录不覆盖（避免残余秒数覆写）；明确续禁超过抖动则延长
    clock["now"] += 100
    assert await mgr.on_message(_event_message("sess-a", _mute("self", duration=200, is_replay=True))) is False
    assert mgr._records["sess-a"].targets["self"].lift_time == 1_000_310

    assert await mgr.on_message(_event_message("sess-a", _mute("self", duration=600))) is True
    assert mgr._records["sess-a"].targets["self"].lift_time == 1_000_710

    # 支持绝对 lift_time 且重复投递保持幂等
    assert await mgr.on_message(_event_message("sess-a", _mute("self", lift_time=1_002_000))) is True
    assert mgr._records["sess-a"].targets["self"].lift_time == 1_002_000
    assert await mgr.on_message(_event_message("sess-a", _mute("self", lift_time=1_002_000))) is False

    # 未知到期的记录遇到 is_replay=True 带明确定期时间可补录
    assert await mgr.on_message(_event_message("sess-b", _mute("all", duration=0))) is True
    assert await mgr.on_message(_event_message("sess-b", _mute("all", duration=120, is_replay=True))) is True
    assert mgr._records["sess-b"].targets["all"].lift_time == int(clock["now"]) + 120


@pytest.mark.asyncio
async def test_lazy_expiration_and_already_expired_event(mute_env: Any) -> None:
    mgr, stop, _, clock = mute_env

    # 已过期的禁言事件直接忽略
    assert await mgr.on_message(_event_message("sess-past", _mute("self", lift_time=999_999))) is False
    assert not mgr.is_muted("sess-past")
    assert stop.await_count == 0

    await mgr.on_message(_event_message("sess-exp", _mute("self", duration=60)))
    assert mgr.is_muted("sess-exp")
    clock["now"] = 1_000_060.0
    assert not mgr.is_muted("sess-exp")
    assert "sess-exp" not in mgr._records
    assert mgr._dirty is True


@pytest.mark.asyncio
async def test_persistence_restart_drops_expired_and_indefinite_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(bot_mute_module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(BotMuteManager, "_is_enabled", staticmethod(lambda: True))
    path = tmp_path / "bot_mute_state.json"
    path.write_text(
        json.dumps(
            [
                {"session_id": "keep-timed", "targets": {"self": {"lift_time": 1_000_500}}},
                {"session_id": "drop-expired", "targets": {"self": {"lift_time": 999_900}}},
                {"session_id": "drop-indefinite", "targets": {"all": {"lift_time": None}}},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    mgr = BotMuteManager(path)
    await mgr.start()
    try:
        assert mgr.is_muted("keep-timed")
        assert not mgr.is_muted("drop-expired")
        assert not mgr.is_muted("drop-indefinite")

        persisted = json.loads(path.read_text(encoding="utf-8"))
        assert persisted == [{"session_id": "keep-timed", "targets": {"self": {"lift_time": 1_000_500}}}]

        # 持久化失败时保留脏标记并在 stop 时重试写入
        clock["now"] = 1_000_600.0
        assert not mgr.is_muted("keep-timed")
        original_write = mgr._write_file_sync
        monkeypatch.setattr(mgr, "_write_file_sync", lambda _payload: (_ for _ in ()).throw(OSError("disk full")))
        await mgr.persist()
        assert mgr._dirty is True

        monkeypatch.setattr(mgr, "_write_file_sync", original_write)
    finally:
        await mgr.stop()

    assert mgr._dirty is False
    assert json.loads(path.read_text(encoding="utf-8")) == []


@pytest.mark.asyncio
async def test_config_reload_disables_and_clears_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = {"now": 1_000_000.0}
    enabled = {"value": True}
    monkeypatch.setattr(bot_mute_module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(BotMuteManager, "_is_enabled", staticmethod(lambda: enabled["value"]))
    monkeypatch.setattr(heartflow_manager_module.heartflow_manager, "stop_paused_chats", AsyncMock())
    path = tmp_path / "bot_mute_state.json"

    mgr = BotMuteManager(path)
    await mgr.start()
    try:
        await mgr.on_message(_event_message("sess-cfg", _mute("self", duration=600)))
        assert mgr.is_muted("sess-cfg")

        enabled["value"] = False
        mgr._on_config_reloaded()
        assert not mgr.is_muted("sess-cfg")
    finally:
        await mgr.stop()

    assert json.loads(path.read_text(encoding="utf-8")) == []


@pytest.mark.asyncio
async def test_heartflow_union_and_online_command_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(bot_mute_module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(BotMuteManager, "_is_enabled", staticmethod(lambda: True))
    mute_mgr = BotMuteManager(tmp_path / "mute.json")
    pause_state = ChatPauseState()
    monkeypatch.setattr(heartflow_manager_module, "bot_mute_manager", mute_mgr)
    monkeypatch.setattr(heartflow_manager_module, "chat_pause_state", pause_state)
    from src.chat.heart_flow import heartflow_message_processor as proc_module

    monkeypatch.setattr(proc_module, "bot_mute_manager", mute_mgr)
    monkeypatch.setattr(proc_module, "chat_pause_state", pause_state)

    group_session = BotChatSession("grp-1", "qq", group_id="888", group_name="测试群")
    monkeypatch.setattr(chat_manager, "sessions", {"grp-1": group_session})
    monkeypatch.setattr(chat_manager, "get_session_by_session_id", lambda sid: group_session if sid == "grp-1" else None)

    await mute_mgr.load()
    monkeypatch.setattr(heartflow_manager_module.heartflow_manager, "stop_paused_chats", AsyncMock())
    await mute_mgr.on_message(_event_message("grp-1", _mute("self", duration=600)))

    hf = HeartflowManager()
    chat = SimpleNamespace(chat_stream=group_session, stop=AsyncMock(), register_message=AsyncMock())
    hf.heartflow_chat_list["grp-1"] = cast(MaisakaHeartFlowChatting, chat)
    await hf.stop_paused_chats()
    chat.stop.assert_awaited_once()
    assert "grp-1" not in hf.heartflow_chat_list

    with pytest.raises(ChatPausedError):
        await hf.get_or_create_heartflow_chat("grp-1")

    # /online group 不解除禁言静默
    pause_state.set_type(True, False)
    with pytest.raises(ChatPausedError):
        await hf.get_or_create_heartflow_chat("grp-1")

    # 普通消息在禁言期间照常入库和进入记忆自动化，但不唤醒运行时
    stored = AsyncMock()
    memory_called = AsyncMock()
    monkeypatch.setattr(proc_module, "store_inbound_message", stored)
    from src.services import memory_flow_service as mem_module

    monkeypatch.setattr(mem_module.memory_automation_service, "on_incoming_message", memory_called)
    monkeypatch.setattr(chat_manager, "get_session_name", lambda _sid: "测试群")
    monkeypatch.setattr(proc_module.Person, "has_unchanged_registration", lambda **_kwargs: True)

    ordinary = cast(
        SessionMessage,
        SimpleNamespace(
            message_id="normal-1",
            platform="qq",
            session_id="grp-1",
            processed_plain_text="大家好",
            message_info=SimpleNamespace(
                user_info=SimpleNamespace(user_id="u1", user_nickname="群友", user_cardname=None),
                group_info=SimpleNamespace(group_id="888", group_name="测试群"),
                additional_config={},
            ),
        ),
    )
    receiver = HeartFCMessageReceiver()
    monkeypatch.setattr(receiver, "_acquire_chat_runtime", AsyncMock(return_value=cast(MaisakaHeartFlowChatting, chat)))
    await receiver.process_message(ordinary)
    stored.assert_awaited_once_with(ordinary)
    memory_called.assert_awaited_once_with(ordinary)
    chat.register_message.assert_not_awaited()

    # 人工暂停与解禁互不误清
    pause_state.set_session("grp-1", True, True)
    await mute_mgr.on_message(_event_message("grp-1", _unmute("self")))
    assert not mute_mgr.is_muted("grp-1")
    with pytest.raises(ChatPausedError):
        await hf.get_or_create_heartflow_chat("grp-1")


@pytest.mark.asyncio
async def test_chatbot_receive_message_short_circuits_mute_event_and_list_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(bot_mute_module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(BotMuteManager, "_is_enabled", staticmethod(lambda: True))
    mute_mgr = BotMuteManager(tmp_path / "bot_mute.json")
    pause_state = ChatPauseState()
    monkeypatch.setattr(bot_module, "bot_mute_manager", mute_mgr)
    monkeypatch.setattr(bot_module, "chat_pause_state", pause_state)
    monkeypatch.setattr(heartflow_manager_module.heartflow_manager, "stop_paused_chats", AsyncMock())

    from src.desktop_pet import service as pet_module

    pet_notify = AsyncMock()
    monkeypatch.setattr(pet_module.desktop_pet_service, "notify_user_message", pet_notify)

    chatbot = bot_module.ChatBot()
    process_msg = AsyncMock()
    monkeypatch.setattr(chatbot.heartflow_message_receiver, "process_message", process_msg)

    # 纯系统禁言通知即使缺少 user_nickname 也应正常处理、确认投递且短路后续链路
    delivery = InboundDelivery(key="mute-event-1")
    token = current_delivery.set(delivery)
    try:
        await chatbot._receive_message(_event_message("grp-short", _mute("all"), user_id="", user_nickname=""))
    finally:
        current_delivery.reset(token)

    assert mute_mgr.is_muted("grp-short")
    assert delivery.consumed is True
    pet_notify.assert_not_called()
    process_msg.assert_not_awaited()

    # /list chat 应列出禁言中的群聊并区分状态展示
    group_session = BotChatSession("grp-short", "qq", group_id="888", group_name="禁言测试群")
    monkeypatch.setattr(chat_manager, "sessions", {"grp-short": group_session})
    monkeypatch.setattr(chat_manager, "get_session_name", lambda _sid: "禁言测试群")
    monkeypatch.setattr(bot_module, "has_plugin_management_permission", lambda *args, **kwargs: True)
    monkeypatch.setattr(chatbot, "_mark_command_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(chatbot, "_store_intercepted_command_message", AsyncMock())
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(send_service, "text_to_stream", send)

    cmd_msg = cast(
        SessionMessage,
        SimpleNamespace(
            processed_plain_text="/list chat",
            platform="qq",
            session_id="priv-admin",
            message_info=SimpleNamespace(additional_config={}, user_info=SimpleNamespace(user_id="admin")),
        ),
    )
    assert await chatbot._process_adapter_lifecycle_command(cmd_msg)
    reply_text = send.call_args.args[0]
    assert "禁言测试群" in reply_text
    assert "禁言暂停中" in reply_text


@pytest.mark.asyncio
async def test_focus_attach_skips_muted_member_preserves_context_and_clears_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = FocusModeManager()
    active_sess = BotChatSession("sess-active", "qq", group_id="100", group_name="活跃群")
    muted_sess = BotChatSession("sess-muted", "qq", group_id="200", group_name="禁言群")
    sessions = {"sess-active": active_sess, "sess-muted": muted_sess}
    monkeypatch.setattr(chat_manager, "get_session_by_session_id", lambda sid: sessions.get(sid))
    monkeypatch.setattr(mgr, "get_focus_scope_key", lambda _sid: "group:shared")

    shared_entry = FocusContextEntry(
        messages=[],
        session_ids={"sess-active", "sess-muted"},
        sequence=1,
    )

    async def fake_restore(self: FocusGroupRuntime) -> Set[str]:
        self.entries.append(shared_entry)
        self._wait_until = 9_999_999_999.0
        self._wait_session_id = "sess-muted"
        return {"sess-active", "sess-muted"}

    monkeypatch.setattr(FocusGroupRuntime, "restore", fake_restore)
    monkeypatch.setattr(FocusGroupRuntime, "publish_monitor_session", AsyncMock())
    monkeypatch.setattr(FocusGroupRuntime, "_ensure_worker", lambda self: None)
    monkeypatch.setattr(heartflow_manager_module.heartflow_manager, "_is_session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(
        heartflow_manager_module.heartflow_manager,
        "get_or_create_heartflow_chat",
        AsyncMock(side_effect=ChatPausedError("muted")),
    )

    active_runtime = cast(
        MaisakaHeartFlowChatting,
        SimpleNamespace(
            session_id="sess-active",
            session_name="活跃群",
            _focus_group=None,
            chat_stream=active_sess,
            _chat_loop_service=SimpleNamespace(planner_request_snapshot=None),
        ),
    )

    group = await mgr.attach(active_runtime)
    # 必须保留共享上下文条目，同时清理被跳过成员遗留的整组等待状态
    assert shared_entry in group.entries
    assert group._wait_until is None
    assert group._wait_session_id is None
    assert any(
        getattr(msg, "display_prefix", "") == "[Focus 等待结束]"
        for entry in group._pending
        for msg in entry.messages
    )


@pytest.mark.asyncio
async def test_webui_scheduling_status_includes_muted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(bot_mute_module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(BotMuteManager, "_is_enabled", staticmethod(lambda: True))
    mute_mgr = BotMuteManager(tmp_path / "webui_mute.json")
    pause_state = ChatPauseState()
    monkeypatch.setattr(chat_routes, "bot_mute_manager", mute_mgr)
    monkeypatch.setattr(chat_routes, "chat_pause_state", pause_state)
    monkeypatch.setattr(heartflow_manager_module.heartflow_manager, "stop_paused_chats", AsyncMock())

    group_session = BotChatSession("sess-web", "qq", group_id="888", group_name="WebUI群")
    monkeypatch.setattr(
        chat_routes.core_chat_manager,
        "get_session_by_session_id",
        lambda sid: group_session if sid == "sess-web" else None,
    )
    monkeypatch.setattr(chat_routes.heartflow_manager, "heartflow_chat_list", {})
    monkeypatch.setattr(chat_routes.ChatConfigUtils, "get_talk_value", lambda *_args, **_kwargs: 1.0)

    await mute_mgr.load()
    status_before = await chat_routes._read_chat_scheduling_status("sess-web")
    assert status_before["paused"] is False

    await mute_mgr.on_message(_event_message("sess-web", _mute("self", duration=300)))
    status_after = await chat_routes._read_chat_scheduling_status("sess-web")
    assert status_after["paused"] is True
