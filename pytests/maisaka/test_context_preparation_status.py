from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncio

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import MessageSequence
from src.maisaka import reasoning_engine
from src.maisaka.context.messages import SessionBackedMessage


@pytest.mark.asyncio
async def test_context_status_tracks_parallel_injections(monkeypatch: pytest.MonkeyPatch) -> None:
    statuses = []
    logs = []
    started = asyncio.Event()
    release_profile = asyncio.Event()
    profile_inputs = []
    image_inputs = []

    async def memory(**kwargs):
        return "记忆"

    async def profile(**kwargs):
        profile_inputs.append(kwargs["pending_messages"])
        started.set()
        await release_profile.wait()
        return ["画像"]

    async def image(**kwargs):
        image_inputs.append(kwargs["source_messages"])
        return "图片"

    monkeypatch.setattr(reasoning_engine.heuristic_memory_injector, "build_injection_message", memory)
    monkeypatch.setattr(reasoning_engine.image_memory_injector, "build_injection_message", image)
    monkeypatch.setattr(reasoning_engine, "build_person_profile_injection_messages", profile)
    monkeypatch.setattr(reasoning_engine.global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: True)
    monkeypatch.setattr(reasoning_engine.logger, "info", logs.append)
    engine = object.__new__(reasoning_engine.MaisakaReasoningEngine)
    engine._force_reply_without_tools = False
    engine._runtime = SimpleNamespace(
        session_id="session",
        log_prefix="[测试]",
        _chat_history=[],
        _cycle_counter=1,
        _consecutive_wait_count=0,
        _update_stage_status=lambda *args, **kwargs: statuses.append(args),
    )
    engine._build_action_tool_definitions = AsyncMock(return_value=([], "工具目录"))
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._emit_flow_step = AsyncMock()
    engine._run_interruptible_planner = AsyncMock()
    late = SessionMessage("late", datetime(2026, 1, 1), "test")
    late.session_id = "session"
    sent = SessionMessage("sent", datetime(2026, 1, 2), "test")
    sent.session_id = "session"
    engine._runtime._chat_history.append(
        SessionBackedMessage.from_session_message(
            sent, raw_message=MessageSequence(components=[]), visible_text="sent", source_kind="guided_reply"
        )
    )
    pending = []
    engine._runtime._has_pending_messages = lambda: bool(pending)
    engine._runtime._wait_for_message_quiet_period = AsyncMock()
    engine._runtime._mark_message_turn_unscheduled = lambda: None
    engine._runtime._collect_pending_messages = lambda: [pending.pop()]
    engine._build_history_message = AsyncMock(
        return_value=SessionBackedMessage.from_session_message(
            late, raw_message=MessageSequence(components=[]), visible_text="late"
        )
    )
    state = reasoning_engine.CycleRuntimeState()

    task = asyncio.create_task(
        engine._run_planner_request(
            trigger_message=None,
            source_messages=[],
            round_index=0,
            round_text="第 1 轮",
            state=state,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0)
    assert statuses[-1] == ("组织上下文", "正在等待：人物画像")
    assert not any("上下文准备" in entry for entry in logs)
    pending.append(late)
    release_profile.set()
    await task
    assert not pending
    assert state.reply_target_message is late
    assert state.preparation_messages == [late]
    assert engine._runtime._chat_history[0].message_id == "late"
    assert profile_inputs[-1] == [late]
    assert image_inputs[-1] == [late]
    assert engine._run_interruptible_planner.call_args.kwargs["injected_user_messages"] == ["记忆", "画像", "图片"]
    assert engine._run_interruptible_planner.call_args.kwargs["deferred_tools_reminder"] == "工具目录"
    (summary,) = [entry for entry in logs if "上下文准备" in entry]
    assert all(
        f"{name}=" in summary for name in ("总耗时", "可用工具", "黑话参考", "启发式记忆", "人物画像", "图片记忆")
    )
