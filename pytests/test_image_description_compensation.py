from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from src.services import memory_flow_service as memory_flow_module


def _compensation_item(
    *,
    occurrence_id: str,
    message_id: str,
    occurred_at: float,
    chat_id: str = "chat-1",
) -> Dict[str, Any]:
    return {
        "chat_id": chat_id,
        "message_id": message_id,
        "occurred_at": occurred_at,
        "occurrence_id": occurrence_id,
        "description_hash": f"hash-{occurrence_id}",
        "summary_external_id": f"image_description_compensation:{occurrence_id}:{message_id}",
    }


def _install_summary_cursor(monkeypatch: pytest.MonkeyPatch, chat_id: str, summarized_count: int) -> None:
    states = memory_flow_module.memory_automation_service.chat_summary_writeback._states
    states[chat_id] = memory_flow_module.ChatSummaryWritebackState(last_trigger_message_count=summarized_count)

    class _MetadataStore:
        @staticmethod
        def get_summary_checkpoint_count(requested_chat_id: str) -> int:
            assert requested_chat_id == chat_id
            return summarized_count

    async def _ensure_kernel() -> SimpleNamespace:
        return SimpleNamespace(metadata_store=_MetadataStore())

    monkeypatch.setattr(
        memory_flow_module.memory_service_module,
        "a_memorix_host_service",
        SimpleNamespace(_ensure_kernel=_ensure_kernel),
    )


def _clear_summary_cursor(chat_id: str) -> None:
    memory_flow_module.memory_automation_service.chat_summary_writeback._states.pop(chat_id, None)


async def _run_compensations(
    monkeypatch: pytest.MonkeyPatch,
    items: List[Dict[str, Any]],
    *,
    message_counts: Dict[float, int],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    ingest_calls: List[Dict[str, Any]] = []
    completions: List[Dict[str, Any]] = []

    async def image_memory(*, action: str, **kwargs: Any) -> Dict[str, Any]:
        if action == "claim_description_compensations":
            return {"success": True, "items": items, "lease_token": "lease-1"}
        if action == "complete_description_compensation":
            completions.append({"action": action, **kwargs})
            return {"success": True}
        raise AssertionError(action)

    async def ingest_summary(**kwargs: Any) -> SimpleNamespace:
        ingest_calls.append(kwargs)
        return SimpleNamespace(success=True, detail="")

    def count_messages(*, session_id: str, end_time: float | None = None, **kwargs: Any) -> int:
        del kwargs
        assert session_id == "chat-1"
        assert end_time in message_counts
        return message_counts[end_time]

    monkeypatch.setattr(memory_flow_module.memory_service, "image_memory", image_memory)
    monkeypatch.setattr(memory_flow_module.memory_service, "ingest_summary", ingest_summary)
    monkeypatch.setattr(memory_flow_module, "count_messages", count_messages)
    service = object.__new__(memory_flow_module.ImageMemoryWritebackService)
    await service._process_description_compensations()
    return ingest_calls, completions


@pytest.mark.asyncio
async def test_compensation_skips_images_not_yet_covered_by_summary_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """正常摘要还没覆盖到图片所在消息时，不重跑摘要，并直接完成补偿。"""
    items = [
        _compensation_item(occurrence_id="occ-1", message_id="m1", occurred_at=100.0),
        _compensation_item(occurrence_id="occ-2", message_id="m2", occurred_at=110.0),
    ]
    _install_summary_cursor(monkeypatch, "chat-1", 36)
    try:
        ingest_calls, completions = await _run_compensations(
            monkeypatch,
            items,
            message_counts={100.0: 42, 110.0: 42},
        )
    finally:
        _clear_summary_cursor("chat-1")

    assert ingest_calls == []
    assert len(completions) == 2
    assert {item["occurrence_id"] for item in completions} == {"occ-1", "occ-2"}
    assert all(item["success"] is True and item["error"] == "" and item["lease_token"] == "lease-1" for item in completions)


@pytest.mark.asyncio
async def test_late_image_compensations_in_one_chat_share_one_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一会话里多张已越过摘要游标的图片只以最新时间为锚点补偿一次。"""
    items = [
        _compensation_item(occurrence_id="occ-1", message_id="m1", occurred_at=100.0),
        _compensation_item(occurrence_id="occ-2", message_id="m2", occurred_at=180.0),
        _compensation_item(occurrence_id="occ-3", message_id="m3", occurred_at=240.0),
    ]
    _install_summary_cursor(monkeypatch, "chat-1", 36)
    try:
        ingest_calls, completions = await _run_compensations(
            monkeypatch,
            items,
            message_counts={100.0: 20, 180.0: 30, 240.0: 36},
        )
    finally:
        _clear_summary_cursor("chat-1")

    assert len(ingest_calls) == 1
    anchor = ingest_calls[0]
    assert anchor["chat_id"] == "chat-1"
    assert anchor["external_id"] == "image_description_compensation:occ-3:m3"
    assert anchor["time_end"] == 240.0 + 0.001
    assert anchor["metadata"]["summary_review_count"] == 1
    assert anchor["metadata"]["image_message_id"] == "m3"
    assert anchor["metadata"]["writeback_source"] == "image_description_compensation"
    assert len(completions) == 3
    assert {item["occurrence_id"] for item in completions} == {"occ-1", "occ-2", "occ-3"}
    assert all(item["success"] is True and item["error"] == "" for item in completions)


@pytest.mark.asyncio
async def test_compensation_paragraphs_do_not_advance_summary_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """只有图片补偿段落且检查点为 0 时，游标不能退化成当前消息总数。"""

    class _MetadataStore:
        @staticmethod
        def get_summary_checkpoint_count(chat_id: str) -> int:
            assert chat_id == "session-1"
            return 0

        @staticmethod
        def get_paragraphs_by_source(source: str) -> List[Dict[str, Any]]:
            assert source == "chat_summary:session-1"
            return [
                {
                    "created_at": 1.0,
                    "metadata": {
                        "chat_id": "session-1",
                        "writeback_source": "image_description_compensation",
                        "trigger_message_count": 0,
                    },
                },
                {
                    "created_at": 2.0,
                    "metadata": {
                        "chat_id": "session-1",
                        "writeback_source": "image_description_compensation",
                    },
                },
            ]

    async def _ensure_kernel() -> SimpleNamespace:
        return SimpleNamespace(metadata_store=_MetadataStore())

    monkeypatch.setattr(
        memory_flow_module.memory_service_module,
        "a_memorix_host_service",
        SimpleNamespace(_ensure_kernel=_ensure_kernel),
    )
    service = memory_flow_module.ChatSummaryWritebackService()

    restored = await service._load_last_trigger_message_count(session_id="session-1", total_message_count=80)

    assert restored == 0
