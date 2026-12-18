"""监控持久化、取消和广播顺序。"""

from typing import Any, Dict, List
import asyncio
import pytest
import threading

from src.maisaka.monitor import event_store, events as monitor_events


@pytest.mark.asyncio
async def test_monitor_cancel_after_commit_keeps_broadcasting(monkeypatch: pytest.MonkeyPatch) -> None:
    committed = threading.Event()
    release = threading.Event()
    sent: List[int] = []

    def record(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if data["event_id"] == 2:
            committed.set()
            assert release.wait(3)
        return data

    async def send(event: str, data: Dict[str, Any]) -> None:
        sent.append(data["event_id"])

    monkeypatch.setattr(event_store, "record_monitor_event", record)
    monkeypatch.setattr(monitor_events, "_send_monitor_event", send)
    await monitor_events._persist_and_broadcast("flow.step", [{"event_id": 1}])
    second = asyncio.create_task(monitor_events._persist_and_broadcast("flow.step", [{"event_id": 2}]))
    try:
        assert await asyncio.to_thread(committed.wait, 1)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
    finally:
        release.set()

    await monitor_events._persist_and_broadcast("flow.step", [{"event_id": 3}, {"event_id": 5}])
    assert sent == [1, 2, 3, 5]


@pytest.mark.asyncio
async def test_monitor_slow_send_does_not_block_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    sending = asyncio.Event()
    release = asyncio.Event()
    committed = threading.Event()
    sent: List[int] = []

    def record(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if data["event_id"] == 2:
            committed.set()
        return data

    async def send(event: str, data: Dict[str, Any]) -> None:
        if data["event_id"] == 1:
            sending.set()
            await release.wait()
        sent.append(data["event_id"])

    monkeypatch.setattr(event_store, "record_monitor_event", record)
    monkeypatch.setattr(monitor_events, "_send_monitor_event", send)
    first = asyncio.create_task(monitor_events._persist_and_broadcast("flow.step", [{"event_id": 1}]))
    await asyncio.wait_for(sending.wait(), timeout=1)
    second = asyncio.create_task(monitor_events._persist_and_broadcast("flow.step", [{"event_id": 2}]))
    try:
        assert await asyncio.to_thread(committed.wait, 1)
        assert sent == []
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert sent == [1, 2]


@pytest.mark.asyncio
async def test_monitor_stage_snapshot_does_not_wait_for_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    writing = threading.Event()
    release = threading.Event()
    sent: List[str] = []

    def record(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
        writing.set()
        assert release.wait(3)
        return {**data, "event_id": 1}

    async def send(event: str, data: Dict[str, Any]) -> None:
        sent.append(event)

    monkeypatch.setattr(event_store, "record_monitor_event", record)
    monkeypatch.setattr(monitor_events, "_send_monitor_event", send)
    monkeypatch.setattr(monitor_events, "_enrich_session_identity", lambda data: data)
    pending = asyncio.create_task(monitor_events._broadcast("flow.step", {"session_id": "s"}))
    try:
        assert await asyncio.to_thread(writing.wait, 1)
        await asyncio.wait_for(monitor_events._broadcast("stage.snapshot", {"session_id": "s"}), timeout=1)
        assert sent == ["stage.snapshot"]
    finally:
        release.set()
        await pending
    assert sent == ["stage.snapshot", "flow.step"]
