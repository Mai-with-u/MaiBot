from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio

import pytest

from src.A_memorix.host_service import AMemorixHostService
from src.services import memory_flow_service as flow
from src.services.memory_service import MemoryService


@pytest.fixture
def summary(monkeypatch):
    service = flow.ChatSummaryWritebackService()
    config = flow.global_config.a_memorix.integration
    monkeypatch.setattr(config, "chat_summary_writeback_message_threshold", 3)
    monkeypatch.setattr(config, "chat_summary_writeback_context_length", 3)
    monkeypatch.setattr(flow, "count_messages", lambda **kwargs: int(kwargs["end_time"]))
    monkeypatch.setattr(service, "_load_last_trigger_message_count", AsyncMock(return_value=3))
    return service


def test_explicit_write_failure_takes_priority_over_receipts():
    for ids in ("skipped_ids", "stored_ids"):
        result = MemoryService._coerce_write_result({"success": False, ids: ["id"], "error": "failed"})
        assert not result.success
        assert result.detail == "failed"
    assert not MemoryService._coerce_write_result({}).success
    assert MemoryService._coerce_write_result({"stored_ids": ["id"]}).success


@pytest.mark.asyncio
async def test_host_queue_and_rejection_keep_the_completed_cursor(monkeypatch, tmp_path):
    host = AMemorixHostService()
    host._config_cache = {"plugin": {"enabled": True}, "storage": {"data_dir": str(tmp_path)}}
    host._runtime_state = "starting"
    monkeypatch.setattr(flow.memory_service_module, "a_memorix_host_service", host)
    monkeypatch.setattr(flow, "get_runtime_kernel", lambda: None)
    monkeypatch.setattr(flow, "count_messages", lambda **kwargs: int(kwargs["end_time"]))
    monkeypatch.setattr(flow.global_config.a_memorix.integration, "chat_summary_writeback_message_threshold", 3)
    service = flow.ChatSummaryWritebackService()
    for timestamp in (3, 4):
        await service._handle_message(SimpleNamespace(session_id="chat", timestamp=timestamp))
    assert len(host._startup_queue_pending_records()) == 1
    assert service._states["chat"].last_trigger_message_count == 0

    host._runtime_state = "failed"
    host._startup_error = "初始化失败"
    result = await flow.memory_service.ingest_summary(external_id="next", chat_id="chat", text="摘要")
    assert not result.success
    assert not result.queued
    assert result.skipped_ids == ["a_memorix_initialization_failed"]
    assert len(host._startup_queue_pending_records()) == 1


@pytest.mark.asyncio
async def test_restore_prefers_completed_checkpoint_and_surfaces_storage_failure(monkeypatch):
    store = Mock()
    host = SimpleNamespace(_ensure_kernel=AsyncMock(return_value=SimpleNamespace(metadata_store=store)))
    monkeypatch.setattr(flow.memory_service_module, "a_memorix_host_service", host)
    service = flow.ChatSummaryWritebackService()
    store.get_summary_checkpoint_count.return_value = 9
    assert await service._load_last_trigger_message_count(session_id="chat", total_message_count=12) == 9
    store.get_paragraphs_by_source.assert_not_called()

    store.get_summary_checkpoint_count.return_value = 0
    store.get_paragraphs_by_source.return_value = [
        {"metadata": {"dedup_phase": "pending", "trigger_message_count": 12}},
        {"metadata": {"chat_id": "other", "trigger_message_count": 15}},
    ]
    assert await service._load_last_trigger_message_count(session_id="chat", total_message_count=12) == 0
    store.get_summary_checkpoint_count.side_effect = RuntimeError("读取检查点失败")
    monkeypatch.setattr(flow, "count_messages", lambda **kwargs: 12)
    with pytest.raises(RuntimeError, match="读取检查点失败"):
        await service._handle_message(SimpleNamespace(session_id="chat", timestamp=12))
    assert "chat" not in service._states


@pytest.mark.asyncio
async def test_failed_window_retries_original_bounds_before_processing_new_messages(monkeypatch, summary):
    invoke = AsyncMock(
        side_effect=[
            {"success": False, "queued": False, "skipped_ids": ["a_memorix_initialization_failed"]},
            {"success": True, "stored_ids": ["summary"]},
            {"success": True, "skipped_ids": ["empty_increment"]},
        ]
    )
    monkeypatch.setattr(flow.memory_service, "_invoke", invoke)

    await summary._handle_message(SimpleNamespace(session_id="chat", timestamp=6))
    state = summary._states["chat"]
    assert state.last_trigger_message_count == 3
    await summary._handle_message(SimpleNamespace(session_id="chat", timestamp=9))
    first, retry, latest = invoke.await_args_list
    assert first == retry
    assert retry.args[1]["time_end"] == 6
    assert retry.args[1]["external_id"] == "chat_auto_summary:chat:6"
    assert latest.args[1]["metadata"]["previous_trigger_message_count"] == 6
    assert state.last_trigger_message_count == 9
    assert state.pending_window is None


@pytest.mark.asyncio
@pytest.mark.parametrize("replayed", [True, False])
async def test_startup_queue_waits_for_replay_and_only_retries_unfinished_window(monkeypatch, summary, replayed):
    invoke = AsyncMock(
        side_effect=[
            {"success": True, "queued": True, "reason": "a_memorix_initializing_queued"},
            {"success": True, "stored_ids": ["summary"]},
        ]
    )
    monkeypatch.setattr(flow.memory_service, "_invoke", invoke)
    monkeypatch.setattr(flow, "get_runtime_kernel", lambda: None)
    for timestamp in (6, 7):
        await summary._handle_message(SimpleNamespace(session_id="chat", timestamp=timestamp))
    invoke.assert_awaited_once()
    state = summary._states["chat"]
    assert state.last_trigger_message_count == 3

    metadata = SimpleNamespace(get_summary_checkpoint_count=Mock(return_value=6 if replayed else 3))
    monkeypatch.setattr(flow, "get_runtime_kernel", lambda: SimpleNamespace(metadata_store=metadata))
    startup = asyncio.create_task(asyncio.sleep(0))
    monkeypatch.setattr(flow.memory_service_module.a_memorix_host_service, "_startup_task", startup)
    await summary._handle_message(SimpleNamespace(session_id="chat", timestamp=8))
    metadata.get_summary_checkpoint_count.assert_not_called()
    invoke.assert_awaited_once()
    await startup
    await summary._handle_message(SimpleNamespace(session_id="chat", timestamp=8))
    metadata.get_summary_checkpoint_count.assert_called_once_with("chat")
    assert invoke.await_count == (1 if replayed else 2)
    assert invoke.await_args == invoke.await_args_list[0]
    assert state.last_trigger_message_count == 6
    assert state.pending_window is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt",
    [
        {"success": True, "skipped_ids": ["external_id"], "detail": "chat_filtered"},
        {"success": True, "disabled": True, "skipped_ids": ["a_memorix_disabled"]},
    ],
)
async def test_skipped_by_policy_does_not_move_completed_cursor(monkeypatch, summary, receipt):
    monkeypatch.setattr(flow.memory_service, "_invoke", AsyncMock(return_value=receipt))
    await summary._handle_message(SimpleNamespace(session_id="chat", timestamp=6))
    state = summary._states["chat"]
    assert state.last_trigger_message_count == 3
    assert state.pending_window is None


@pytest.mark.asyncio
async def test_disabled_memory_skips_enqueuing_and_pending_fact_extraction(monkeypatch):
    monkeypatch.setattr(flow.global_config.a_memorix.plugin, "enabled", False)
    fact = flow.PersonFactWritebackService()
    summary = flow.ChatSummaryWritebackService()
    load = Mock()
    monkeypatch.setattr(fact, "_load_person_fact_inputs", load)
    message = SimpleNamespace(session_id="chat", processed_plain_text="她最近在学法语和钢琴")
    await fact.enqueue(message)
    await summary.enqueue(message)
    assert fact._queue.empty() and summary._queue.empty()
    await fact._handle_message(message)
    load.assert_not_called()
