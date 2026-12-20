from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import hashlib

import pytest

from src.chat.image_system import image_manager as image_manager_module
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.image_data_model import MaiImage
from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import EmojiComponent, ImageComponent, MessageSequence
from src.common.database.database_model import Images, ImageType
from src.emoji_system import emoji_manager as emoji_manager_module
from src.maisaka import reasoning_engine
from src.maisaka.chat_loop_service import ChatResponse
from src.maisaka.context.history import build_prefixed_message_sequence, build_session_message_visible_text
from src.maisaka.context.messages import LLMContextMessage, SessionBackedMessage
from src.maisaka.focus import group_runtime as focus_group_module
from src.maisaka.focus.context import FocusContextEntry
from src.maisaka.focus.group_runtime import FocusGroupRuntime
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.visual import chat_history_refresher as refresher_module
from src.maisaka.visual.chat_history_refresher import _ImageRecordView, log_tracked_image_recognition_completed


def _build_image_session_message(session_id: str, image_hash: str) -> tuple[SessionMessage, SessionBackedMessage]:
    message = SessionMessage(
        message_id="img-msg-1",
        timestamp=datetime.now(),
        platform="qq",
    )
    message.session_id = session_id
    message.message_info = MessageInfo(
        user_info=UserInfo(user_id="u1", user_nickname="Alice"),
        group_info=GroupInfo(group_id="g1", group_name="测试群"),
    )
    image_comp = ImageComponent(
        binary_hash=image_hash,
        binary_data=b"fake-png",
        content="[图片，识别中.....]",
    )
    message.raw_message = MessageSequence([image_comp])
    message.processed_plain_text = "[图片，识别中.....]"
    message.initialized = True

    prefix = f"[12:00:00][chat_id={session_id}][msg_id=img-msg-1] Alice: "
    history_msg = SessionBackedMessage.from_session_message(
        message,
        raw_message=build_prefixed_message_sequence(message.raw_message, prefix),
        visible_text=build_session_message_visible_text(message),
        source_kind="user",
    )
    return message, history_msg


def _make_fake_member(session_id: str, initial_history: List[LLMContextMessage]) -> MaisakaHeartFlowChatting:
    def rebuild_history_message(msg: SessionMessage, *, source_kind: str = "user") -> SessionBackedMessage:
        prefix = f"[12:00:00][chat_id={session_id}][msg_id={msg.message_id}] Alice: "
        return SessionBackedMessage.from_session_message(
            msg,
            raw_message=build_prefixed_message_sequence(msg.raw_message, prefix),
            visible_text=build_session_message_visible_text(msg),
            source_kind=source_kind,
        )

    engine = SimpleNamespace(
        _build_history_message=rebuild_history_message,
        _build_legacy_visible_text=lambda msg, seq, *, source_kind="user": build_session_message_visible_text(
            msg, seq
        ),
        _build_planner_injected_user_messages=AsyncMock(return_value=[]),
        _refresh_jargon_reference_message=AsyncMock(return_value=None),
    )
    engine._refresh_chat_history_visual_placeholders_once = lambda chat_history: (
        refresher_module.refresh_chat_history_visual_placeholders(
            chat_history=chat_history,
            build_history_message=lambda m, sk: rebuild_history_message(m, source_kind=sk),
            build_visible_text=lambda m, _sk: build_session_message_visible_text(m),
        )
    )
    member = SimpleNamespace(
        session_id=session_id,
        session_name="测试群",
        log_prefix="[测试]",
        _max_context_size=10,
        _cycle_counter=1,
        _consecutive_wait_count=0,
        _chat_loop_service=Mock(select_llm_context_messages=lambda history, **kwargs: (list(history), "test")),
        chat_stream=SimpleNamespace(is_group_session=True, platform="qq", group_id="g1"),
        _running=True,
        _STATE_STOP="stop",
        _agent_state="stop",
        _chat_history=list(initial_history),
        _update_stage_status=Mock(),
        _prepare_tool_prompt_records=Mock(return_value={}),
        _render_context_usage_panel=Mock(),
        _reasoning_engine=engine,
    )
    return cast(MaisakaHeartFlowChatting, member)


@pytest.mark.parametrize("visual,ready", [(False, True), (False, False), (True, True)])
@pytest.mark.asyncio
async def test_planner_refreshes_late_image_after_context_preparation(
    monkeypatch: pytest.MonkeyPatch, visual: bool, ready: bool,
) -> None:
    message, placeholder = _build_image_session_message("session", "late")
    member = _make_fake_member("session", [])
    engine = reasoning_engine.MaisakaReasoningEngine(member)
    records: dict[str, _ImageRecordView] = {}

    async def ingest():
        member._chat_history.append(placeholder)
        return [message]

    async def prepare(**kwargs):
        if kwargs["source_messages"] and ready:
            records["late"] = _ImageRecordView("一张照片", True, False)
        return []

    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: visual)
    monkeypatch.setattr(reasoning_engine, "log_pending_image_recognition_before_text_planner", Mock())
    monkeypatch.setattr(reasoning_engine.global_config.debug, "save_maisaka_reasoning", False)
    load = Mock(return_value=records)
    monkeypatch.setattr(refresher_module, "_load_image_record_views", load)
    engine._build_history_message = member._reasoning_engine._build_history_message
    engine._ingest_pending_messages = AsyncMock(side_effect=ingest)
    engine._build_action_tool_definitions = AsyncMock(return_value=([], ""))
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._build_planner_injected_user_messages = AsyncMock(side_effect=prepare)
    engine._emit_flow_step = AsyncMock()
    engine._run_interruptible_planner = AsyncMock()
    await engine._run_planner_request(
        trigger_message=SessionMessage("first", datetime.now(), "qq"), source_messages=[],
        round_index=0, round_text="第 1 轮", state=reasoning_engine.CycleRuntimeState(),
    )
    (selected,), _ = engine._run_interruptible_planner.call_args.kwargs["preselected_history"]
    assert selected is member._chat_history[0]
    assert ("一张照片" if ready and not visual else "识别中") in selected.visible_text
    assert load.call_count == (0 if visual else 1)
    engine._ingest_pending_messages.assert_awaited_once()


@pytest.mark.asyncio
async def test_focus_group_waits_and_refreshes_image_placeholder_before_planner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "focus-session-1"
    image_hash = "hash_focus_vlm_1"
    _msg, history_msg = _build_image_session_message(session_id, image_hash)

    image_views: dict[str, _ImageRecordView] = {
        image_hash: _ImageRecordView(description="", vlm_processed=False, no_file_flag=False)
    }

    monkeypatch.setattr(refresher_module.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(
        refresher_module,
        "_load_image_record_views",
        lambda hashes, _image_type: {h: image_views[h] for h in hashes if h in image_views},
    )
    monkeypatch.setattr(focus_group_module, "resolve_enable_visual_planner", lambda: False)
    monkeypatch.setattr(focus_group_module.global_config.visual, "wait_image_recognize_max_time", 2.0)

    group = object.__new__(FocusGroupRuntime)
    group.scope_id = "scope-vlm"
    member = _make_fake_member(session_id, [history_msg])
    group.members = {session_id: member}
    group.entries = []
    group._pending = [FocusContextEntry([history_msg], {session_id}, sequence=1, inputs={session_id: [(1, "img-msg-1")]})]
    group._sent = []
    group._seen = OrderedDict()
    group._considered = {}
    group._sequence = 1
    group._generation = 0
    group._closed = False
    group._wait_until = None
    group._wait_session_id = None
    group._consecutive_waits = 0
    group._active_batch = None
    group._post_messages = []
    group._run_id = "run-1"
    group._cycle = 0
    group._state = "running"
    group._planner_started_at = 0.0
    group._planner_ended_at = 0.0
    group._planner_retry_after_sequence = None
    group.is_member_valid = lambda runtime: True
    group._publish_monitor_stage = Mock()
    group._schedule_checkpoint = Mock()
    group.checkpoint = AsyncMock()
    group._emit_response = AsyncMock()
    group.tools = cast(
        Any,
        SimpleNamespace(refresh=AsyncMock(), definitions=lambda: [], deferred_notice=lambda: "", knowledge_chat_ids=lambda: []),
    )

    captured_planner_texts: list[str] = []

    async def fake_chat_loop_step(history: List[LLMContextMessage], **_kwargs: Any) -> ChatResponse:
        captured_planner_texts.extend(item.processed_plain_text for item in history)
        return ChatResponse(
            output_items=(),
            request_messages=[],
            selected_history_count=len(history),
            tool_count=0,
            prompt_tokens=10,
            built_message_count=len(history),
            completion_tokens=5,
            total_tokens=15,
        )

    group._service = cast(
        Any,
        SimpleNamespace(
            planner_request_snapshot=None,
            last_planner_prompt_tokens=0,
            chat_loop_step=fake_chat_loop_step,
        ),
    )

    async def complete_vlm_shortly() -> None:
        await asyncio.sleep(0.05)
        image_views[image_hash] = _ImageRecordView(
            description="一只趴在键盘上的橘猫",
            vlm_processed=True,
            no_file_flag=False,
        )
        log_tracked_image_recognition_completed(image_hash)

    vlm_task = asyncio.create_task(complete_vlm_shortly())
    try:
        await group._run_turn()
    finally:
        await vlm_task

    assert len(captured_planner_texts) == 1
    assert "[图片，识别中.....]" not in captured_planner_texts[0]
    assert "[图片：一只趴在键盘上的橘猫]" in captured_planner_texts[0]
    assert "[图片：一只趴在键盘上的橘猫]" in member._chat_history[0].processed_plain_text


@pytest.mark.asyncio
async def test_refresh_partial_recognized_images_in_same_message_keeps_pending_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    session_id = "focus-session-multi"
    img1 = ImageComponent(binary_data=b"fake-png-1")
    img2 = ImageComponent(binary_data=b"fake-png-2")
    expected_hash_1 = img1.binary_hash
    expected_hash_2 = img2.binary_hash
    assert expected_hash_1 != expected_hash_2

    message = SessionMessage(
        message_id="multi-img-1",
        timestamp=datetime.now(),
        platform="qq",
    )
    message.session_id = session_id
    message.message_info = MessageInfo(
        user_info=UserInfo(user_id="u1", user_nickname="Alice"),
        group_info=GroupInfo(group_id="g1", group_name="测试群"),
    )
    message.raw_message = MessageSequence([img1, img2])
    message.initialized = True

    manager = image_manager_module.image_manager

    async def fake_ensure_image_saved(image_bytes: bytes) -> MaiImage:
        file_hash = hashlib.sha256(image_bytes).hexdigest()
        image_path = tmp_path / f"{file_hash}.png"
        image_path.write_bytes(image_bytes)
        saved = MaiImage(image_path, image_bytes=image_bytes)
        saved.file_hash = file_hash
        saved.vlm_processed = False
        saved.description = ""
        return saved

    monkeypatch.setattr(image_manager_module.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(manager, "ensure_image_saved", fake_ensure_image_saved)
    monkeypatch.setattr(manager, "_schedule_description_build", Mock())

    await message.process(enable_heavy_media_analysis=False, enable_voice_transcription=False)

    assert img1.binary_data == b""
    assert img2.binary_data == b""
    assert img1.binary_hash == expected_hash_1
    assert img2.binary_hash == expected_hash_2
    assert img1.content == ""
    assert img2.content == ""

    def build_history(msg: SessionMessage, source_kind: str) -> SessionBackedMessage:
        prefix = f"[12:00:00][chat_id={session_id}][msg_id={msg.message_id}] Alice: "
        return SessionBackedMessage.from_session_message(
            msg,
            raw_message=build_prefixed_message_sequence(msg.raw_message, prefix),
            visible_text=build_session_message_visible_text(msg),
            source_kind=source_kind,
        )

    chat_history: list[LLMContextMessage] = [build_history(message, "user")]
    db_views = {
        expected_hash_1: _ImageRecordView(description="一只橘猫", vlm_processed=True, no_file_flag=False),
        expected_hash_2: _ImageRecordView(description="", vlm_processed=False, no_file_flag=False),
    }
    db_records = {
        expected_hash_1: Images(
            image_hash=expected_hash_1,
            full_path=f"{expected_hash_1}.png",
            description="一只橘猫",
            image_type=ImageType.IMAGE,
            vlm_processed=True,
            no_file_flag=False,
        ),
        expected_hash_2: Images(
            image_hash=expected_hash_2,
            full_path=f"{expected_hash_2}.png",
            description="",
            image_type=ImageType.IMAGE,
            vlm_processed=False,
            no_file_flag=False,
        ),
    }
    warning_spy = Mock()
    monkeypatch.setattr(
        refresher_module,
        "_load_image_record_views",
        lambda hashes, _image_type: {h: db_views[h] for h in hashes if h in db_views},
    )
    monkeypatch.setattr(manager, "_get_image_record", lambda h: db_records.get(h))
    monkeypatch.setattr(image_manager_module.logger, "warning", warning_spy)

    refreshed = await refresher_module.refresh_chat_history_visual_placeholders(
        chat_history=chat_history,
        build_history_message=build_history,
        build_visible_text=lambda msg, _sk: build_session_message_visible_text(msg),
    )

    assert refreshed == 1
    assert img1.content == "[图片：一只橘猫]"
    assert img2.content == ""
    assert img2.binary_hash == expected_hash_2
    assert "[图片：一只橘猫]" in chat_history[0].processed_plain_text
    warning_spy.assert_not_called()


@pytest.mark.asyncio
async def test_process_emoji_component_passes_binary_hash_without_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = SessionMessage(
        message_id="emoji-msg-1",
        timestamp=datetime.now(),
        platform="qq",
    )
    message.session_id = "focus-session-emoji"
    emoji = EmojiComponent(binary_hash="emoji_hash_1", binary_data=b"", content="")
    get_emoji_desc = AsyncMock(return_value=("开心", ["开心"]))
    monkeypatch.setattr(emoji_manager_module.emoji_manager, "get_emoji_description", get_emoji_desc)

    result = await message.process_emoji_component(emoji, enable_heavy_media_analysis=False)

    assert result == "[表情包: 开心]"
    assert emoji.content == "[表情包: 开心]"
    get_emoji_desc.assert_awaited_once_with(
        emoji_hash="emoji_hash_1",
        emoji_bytes=b"",
        session_id="focus-session-emoji",
        wait_for_build=False,
    )
