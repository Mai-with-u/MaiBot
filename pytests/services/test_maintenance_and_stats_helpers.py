from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock

import asyncio
import pytest
from PIL import Image
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine

from src.common.database.database_model import Messages, OnlineTime
from src.prompt.prompt_manager import Prompt, PromptManager
from src.services import image_path_maintenance_service as image_maint
from src.services import statistics_service
from src.services import tool_record_cleanup_service as tool_cleanup
from src.services.html_render_service import HTMLRenderService, HtmlRenderRequest
from src.services.maintenance_task_store import load_maintenance_task_state, save_maintenance_task_state
from src.services.statistics_usage_rules import merge_time_intervals, sum_merged_interval_seconds


def test_merge_time_intervals_clips_and_merges_overlaps():
    start = datetime(2026, 12, 1, 10, 0, 0)
    end = datetime(2026, 12, 1, 12, 0, 0)
    intervals = [
        (datetime(2026, 12, 1, 9, 30, 0), datetime(2026, 12, 1, 10, 20, 0)),
        (datetime(2026, 12, 1, 10, 10, 0), datetime(2026, 12, 1, 10, 40, 0)),
        (datetime(2026, 12, 1, 10, 40, 0), datetime(2026, 12, 1, 11, 0, 0)),
        (datetime(2026, 12, 1, 11, 30, 0), datetime(2026, 12, 1, 12, 30, 0)),
        (datetime(2026, 12, 1, 8, 0, 0), datetime(2026, 12, 1, 9, 0, 0)),
    ]

    merged = merge_time_intervals(intervals, start_time=start, end_time=end)

    assert merged == [
        (datetime(2026, 12, 1, 10, 0, 0), datetime(2026, 12, 1, 11, 0, 0)),
        (datetime(2026, 12, 1, 11, 30, 0), datetime(2026, 12, 1, 12, 0, 0)),
    ]
    assert sum_merged_interval_seconds(intervals, start_time=start, end_time=end) == 5400.0
    assert merge_time_intervals([]) == []


def test_maintenance_task_store_roundtrip_and_wrappers(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'maint.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE one_time_maintenance_tasks (
                task_name TEXT PRIMARY KEY,
                phase TEXT NOT NULL,
                status TEXT NOT NULL,
                cursor_id INTEGER NOT NULL DEFAULT 0,
                stats_json TEXT,
                last_error TEXT,
                completed_at DATETIME,
                updated_at DATETIME
            )
            """
        )

    with Session(engine) as session:
        default_record = load_maintenance_task_state(
            session,
            "missing_task",
            default_phase="normalize",
            default_status="pending",
            stat_keys=("scanned_records", "updated_records"),
        )
        assert default_record.phase == "normalize"
        assert default_record.status == "pending"
        assert default_record.stats == {"scanned_records": 0, "updated_records": 0}

        save_maintenance_task_state(
            session,
            "demo_task",
            phase="running_phase",
            status="running",
            cursor_id=42,
            stats={"scanned_records": 100, "updated_records": 12},
            last_error="boom",
        )
        session.commit()

        loaded = load_maintenance_task_state(
            session,
            "demo_task",
            default_phase="done",
            default_status="done",
            stat_keys=("scanned_records", "updated_records"),
        )
        assert loaded.phase == "running_phase"
        assert loaded.status == "running"
        assert loaded.cursor_id == 42
        assert loaded.stats == {"scanned_records": 100, "updated_records": 12}

        tool_cleanup._save_state(
            session,
            phase="awaiting_vacuum",
            status="running",
            cursor_id=7,
            scanned_records=10,
            updated_records=3,
        )
        tool_state = tool_cleanup._get_state(session)
        assert tool_state == tool_cleanup.MaintenanceTaskState(
            phase="awaiting_vacuum",
            status="running",
            cursor_id=7,
            scanned_records=10,
            updated_records=3,
        )

        image_maint._save_state(
            session,
            phase="normalize",
            status="running",
            cursor_id=9,
            scanned_records=20,
            converted_records=5,
            discarded_records=2,
        )
        img_state = image_maint._get_state(session)
        assert img_state == image_maint.ImagePathMaintenanceState(
            phase="normalize",
            status="running",
            cursor_id=9,
            scanned_records=20,
            converted_records=5,
            discarded_records=2,
        )


@pytest.mark.asyncio
async def test_image_path_maintenance_background_runs_without_rich_progress(monkeypatch):
    batches = iter(
        [
            image_maint.ImagePathMaintenanceBatchResult(
                completed=False,
                scanned_records=10,
                converted_records=4,
                discarded_records=1,
                skipped_records=5,
                last_processed_id=10,
                total_scanned_records=10,
                total_converted_records=4,
                total_discarded_records=1,
            ),
            image_maint.ImagePathMaintenanceBatchResult(
                completed=True,
                last_processed_id=10,
                total_scanned_records=10,
                total_converted_records=4,
                total_discarded_records=1,
            ),
        ]
    )
    monkeypatch.setattr(
        image_maint,
        "get_image_path_maintenance_state",
        lambda: image_maint.ImagePathMaintenanceState(phase="normalize", status="pending"),
    )
    monkeypatch.setattr(image_maint, "count_remaining_image_path_maintenance_records", lambda: 10)
    monkeypatch.setattr(image_maint, "run_image_path_maintenance_batch", lambda: next(batches))

    await image_maint.run_image_path_maintenance_background()
    assert not hasattr(image_maint, "ImagePathMaintenanceSpeedColumn")


@pytest.mark.asyncio
async def test_prompt_manager_readonly_render_and_trimmed_write_api():
    manager = PromptManager()
    manager.prompts["greet"] = Prompt("greet", "Hello {name}, {{escaped}}")

    for removed in ("add_prompt", "remove_prompt", "replace_prompt", "add_context_construct_function", "save_prompts"):
        assert not hasattr(manager, removed)

    prompt = manager.get_prompt("greet")
    prompt.add_context("name", "Mai")
    rendered = await manager.render_prompt(prompt)
    assert rendered == "Hello Mai, {escaped}"

    # 确认 load_prompts 只读加载真实模板不报错。
    manager.load_prompts()
    assert isinstance(manager.prompts, dict)
    assert SimpleNamespace(loaded=manager._loaded_from_files).loaded is True


def _png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (2, 2), color=(255, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_html_render_waits_for_active_renders_to_drain_before_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    service = HTMLRenderService()
    config = SimpleNamespace(
        enabled=True,
        concurrency_limit=2,
        render_timeout_sec=5.0,
        restart_after_render_count=2,
    )
    monkeypatch.setattr(service, "_get_render_config", lambda: config)
    monkeypatch.setattr(service, "_configure_page", AsyncMock())
    png = _png_bytes()
    monkeypatch.setattr(service, "_capture_image", AsyncMock(return_value=png))

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    third_waiting = asyncio.Event()
    active_browsers: List[int] = []
    reset_calls_during_active: List[int] = []
    browser_seq = 0

    class FakeContext:
        async def new_page(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def close(self) -> None:
            return None

    class FakeBrowser:
        def __init__(self, seq: int) -> None:
            self.seq = seq
            self.connected = True

        def is_connected(self) -> bool:
            return self.connected

        async def new_context(self, **_kwargs: Any) -> FakeContext:
            active_browsers.append(self.seq)
            if self.seq == 1 and len(active_browsers) == 1:
                first_started.set()
                await release_first.wait()
            return FakeContext()

    async def fake_ensure(_cfg: Any) -> FakeBrowser:
        nonlocal browser_seq
        if service._browser is None:
            browser_seq += 1
            service._browser = FakeBrowser(browser_seq)
        return service._browser

    async def fake_reset(restart_playwright: bool = False) -> None:
        del restart_playwright
        reset_calls_during_active.append(service._active_renders)
        if service._browser is not None:
            service._browser.connected = False
        service._browser = None

    monkeypatch.setattr(service, "_ensure_browser", fake_ensure)
    monkeypatch.setattr(service, "reset_browser", fake_reset)

    task1 = asyncio.create_task(service.render_html_to_png(HtmlRenderRequest(html="<p>1</p>")))
    await asyncio.wait_for(first_started.wait(), timeout=2.0)

    # 在途期间完成 2 次渲染达到 restart_after_render_count=2，不应关闭仍在使用的浏览器。
    await service.render_html_to_png(HtmlRenderRequest(html="<p>2</p>"))
    await service.render_html_to_png(HtmlRenderRequest(html="<p>3</p>"))
    assert service._restart_pending is True
    assert reset_calls_during_active == []
    assert service._active_renders == 1

    # 第四个请求在 _restart_pending 期间排队等待，待第一个请求完成后再以新浏览器执行。
    async def run_fourth() -> Any:
        third_waiting.set()
        return await service.render_html_to_png(HtmlRenderRequest(html="<p>4</p>"))

    task4 = asyncio.create_task(run_fourth())
    await asyncio.wait_for(third_waiting.wait(), timeout=2.0)
    await asyncio.sleep(0)
    assert reset_calls_during_active == []

    release_first.set()
    await asyncio.gather(task1, task4)
    # task1 收尾触发第 2 次累计重建，task4（第 4 次渲染）再次命中周期 2，两次均在 _active_renders == 0 时重建。
    assert reset_calls_during_active == [0, 0]
    assert active_browsers == [1, 1, 1, 2]


@pytest.mark.asyncio
async def test_html_render_cancellation_during_context_close_releases_active_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = HTMLRenderService()
    config = SimpleNamespace(
        enabled=True,
        concurrency_limit=2,
        render_timeout_sec=5.0,
        restart_after_render_count=1,
    )
    monkeypatch.setattr(service, "_get_render_config", lambda: config)
    monkeypatch.setattr(service, "_configure_page", AsyncMock())
    monkeypatch.setattr(service, "_capture_image", AsyncMock(return_value=_png_bytes()))

    close_entered = asyncio.Event()
    close_gate = asyncio.Event()
    close_calls = 0

    class FakeContext:
        async def new_page(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                close_entered.set()
                await close_gate.wait()

    class FakeBrowser:
        def is_connected(self) -> bool:
            return True

        async def new_context(self, **_kwargs: Any) -> FakeContext:
            return FakeContext()

    async def fake_ensure(_cfg: Any) -> FakeBrowser:
        if service._browser is None:
            service._browser = FakeBrowser()
        return service._browser

    async def fake_reset(restart_playwright: bool = False) -> None:
        del restart_playwright
        service._browser = None

    monkeypatch.setattr(service, "_ensure_browser", fake_ensure)
    monkeypatch.setattr(service, "reset_browser", fake_reset)

    task1 = asyncio.create_task(service.render_html_to_png(HtmlRenderRequest(html="<p>cancel</p>")))
    await asyncio.wait_for(close_entered.wait(), timeout=2.0)
    assert service._active_renders == 1
    assert not service._renders_idle_event.is_set()

    task1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task1

    assert service._active_renders == 0
    assert service._restart_pending is False
    assert service._renders_idle_event.is_set()

    # 取消后状态已恢复，后续渲染不会被死锁。
    result = await asyncio.wait_for(service.render_html_to_png(HtmlRenderRequest(html="<p>next</p>")), timeout=2.0)
    assert result.width == 2
    assert result.height == 2


@pytest.mark.asyncio
async def test_html_render_waiter_blocks_until_reset_browser_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    service = HTMLRenderService()
    config = SimpleNamespace(
        enabled=True,
        concurrency_limit=2,
        render_timeout_sec=5.0,
        restart_after_render_count=1,
    )
    monkeypatch.setattr(service, "_get_render_config", lambda: config)
    monkeypatch.setattr(service, "_configure_page", AsyncMock())
    monkeypatch.setattr(service, "_capture_image", AsyncMock(return_value=_png_bytes()))

    reset_entered = asyncio.Event()
    allow_reset_finish = asyncio.Event()
    events: List[str] = []

    class FakeContext:
        async def new_page(self) -> SimpleNamespace:
            return SimpleNamespace()

        async def close(self) -> None:
            return None

    class FakeBrowser:
        def is_connected(self) -> bool:
            return True

        async def new_context(self, **_kwargs: Any) -> FakeContext:
            events.append("render_start")
            return FakeContext()

    async def fake_ensure(_cfg: Any) -> FakeBrowser:
        if service._browser is None:
            service._browser = FakeBrowser()
        return service._browser

    async def fake_reset(restart_playwright: bool = False) -> None:
        del restart_playwright
        events.append("reset_start")
        reset_entered.set()
        await allow_reset_finish.wait()
        assert service._active_renders == 0
        assert service._restart_pending is True
        service._browser = None
        events.append("reset_end")

    monkeypatch.setattr(service, "_ensure_browser", fake_ensure)
    monkeypatch.setattr(service, "reset_browser", fake_reset)

    task1 = asyncio.create_task(service.render_html_to_png(HtmlRenderRequest(html="<p>1</p>")))
    await asyncio.wait_for(reset_entered.wait(), timeout=2.0)
    assert service._active_renders == 0
    assert service._restart_pending is True
    assert not service._renders_idle_event.is_set()

    task2 = asyncio.create_task(service.render_html_to_png(HtmlRenderRequest(html="<p>2</p>")))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert service._active_renders == 0
    assert events == ["render_start", "reset_start"]

    allow_reset_finish.set()
    await asyncio.wait_for(asyncio.gather(task1, task2), timeout=2.0)
    assert events == ["render_start", "reset_start", "reset_end", "render_start", "reset_start", "reset_end"]
    assert service._active_renders == 0
    assert service._restart_pending is False
    assert service._renders_idle_event.is_set()


@pytest.mark.asyncio
async def test_dashboard_statistics_single_flight_and_usage_hourly_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    data = statistics_service.build_empty_dashboard_statistics()
    monkeypatch.setattr(statistics_service, "get_cached_dashboard_statistics", lambda _hours: None)
    monkeypatch.setattr(statistics_service, "store_dashboard_statistics_cache", lambda *_args, **_kwargs: None)

    entered = asyncio.Event()
    release = asyncio.Event()
    compute_calls = 0

    async def slow_compute(hours: int = 24, **_kwargs: Any) -> Any:
        nonlocal compute_calls
        compute_calls += 1
        assert hours == 24
        entered.set()
        await release.wait()
        return data

    monkeypatch.setattr(statistics_service, "compute_dashboard_statistics", slow_compute)

    first = asyncio.create_task(statistics_service.get_dashboard_statistics(24))
    second = asyncio.create_task(statistics_service.get_dashboard_statistics(24))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second is data
    assert compute_calls == 1


@pytest.mark.asyncio
async def test_dashboard_statistics_coalesces_across_cache_lookup_thread_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = statistics_service.build_empty_dashboard_statistics()
    cache_entered = Event()
    cache_release = Event()
    cache_return: Any = None
    cache_calls = 0
    compute_calls = 0

    def blocking_cache_lookup(hours: int) -> Any:
        nonlocal cache_calls
        cache_calls += 1
        assert hours == 24
        cache_entered.set()
        assert cache_release.wait(timeout=2.0)
        return cache_return

    async def fake_compute(hours: int = 24, **_kwargs: Any) -> Any:
        nonlocal compute_calls
        compute_calls += 1
        assert hours == 24
        return data

    monkeypatch.setattr(statistics_service, "get_cached_dashboard_statistics", blocking_cache_lookup)
    monkeypatch.setattr(statistics_service, "compute_dashboard_statistics", fake_compute)
    monkeypatch.setattr(statistics_service, "store_dashboard_statistics_cache", lambda *_args, **_kwargs: None)

    first = asyncio.create_task(statistics_service.get_dashboard_statistics(24))
    second = asyncio.create_task(statistics_service.get_dashboard_statistics(24))
    await asyncio.wait_for(asyncio.to_thread(cache_entered.wait, 2.0), timeout=3.0)
    assert cache_entered.is_set()

    # 即使首个调用在缓存读线程阻塞期间被取消，并发调用仍复用同一个单飞任务，不会触发第二次查缓存或计算。
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    cache_release.set()
    assert await asyncio.wait_for(second, timeout=2.0) is data
    assert cache_calls == 1
    assert compute_calls == 1

    # 命中缓存时并发调用同样合并为一次线程查缓存，并在完成后清理单飞表。
    cache_return = data
    cache_entered.clear()
    cache_release.clear()

    third = asyncio.create_task(statistics_service.get_dashboard_statistics(24))
    fourth = asyncio.create_task(statistics_service.get_dashboard_statistics(24))
    await asyncio.wait_for(asyncio.to_thread(cache_entered.wait, 2.0), timeout=3.0)
    assert cache_entered.is_set()

    cache_release.set()
    third_result, fourth_result = await asyncio.wait_for(asyncio.gather(third, fourth), timeout=2.0)
    assert third_result is data
    assert fourth_result is data
    assert cache_calls == 2
    assert compute_calls == 1


@pytest.mark.asyncio
async def test_compute_dashboard_statistics_auto_refreshes_usage_hourly(monkeypatch: pytest.MonkeyPatch) -> None:
    refreshed: List[tuple[float, bool]] = []
    seen_usage_hourly: List[Any] = []
    marker_state = SimpleNamespace(ready=False, cursor=0)

    def fake_refresh(*, time_budget_seconds: float = 20.0, wait_for_lock: bool = True) -> Any:
        refreshed.append((time_budget_seconds, wait_for_lock))
        return marker_state

    def fake_window(_start: datetime, _end: datetime, _inclusive: bool, usage_hourly: Any) -> None:
        seen_usage_hourly.append(usage_hourly)
        return None

    monkeypatch.setattr("src.services.statistics_usage_hourly.refresh_usage_hourly", fake_refresh)
    monkeypatch.setattr(statistics_service, "_window_usage_items", fake_window)
    monkeypatch.setattr(
        statistics_service,
        "get_summary_statistics",
        AsyncMock(return_value=statistics_service.build_empty_dashboard_statistics().summary),
    )
    monkeypatch.setattr(statistics_service, "get_model_statistics", AsyncMock(return_value=[]))
    monkeypatch.setattr(statistics_service, "get_hourly_statistics", AsyncMock(return_value=[]))
    monkeypatch.setattr(statistics_service, "get_hourly_online_seconds", AsyncMock(return_value={}))
    monkeypatch.setattr(statistics_service, "get_daily_statistics", AsyncMock(return_value=[]))
    monkeypatch.setattr(statistics_service, "get_recent_activity", AsyncMock(return_value=[]))

    await statistics_service.compute_dashboard_statistics(hours=24)
    assert len(refreshed) == 1
    assert refreshed[0][1] is False
    assert seen_usage_hourly == [marker_state]


def test_apply_summary_activity_uses_and_filter_and_single_message_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    engine = create_engine(f"sqlite:///{tmp_path / 'stats.db'}")
    SQLModel.metadata.create_all(
        engine,
        tables=[SQLModel.metadata.tables["online_time"], SQLModel.metadata.tables["mai_messages"]],
    )
    start = datetime(2026, 12, 1, 10, 0, 0)
    end = datetime(2026, 12, 1, 12, 0, 0)

    with Session(engine) as session:
        session.add_all(
            [
                OnlineTime(
                    timestamp=start,
                    duration_minutes=60,
                    start_timestamp=start - timedelta(minutes=30),
                    end_timestamp=start + timedelta(minutes=30),
                ),
                OnlineTime(
                    timestamp=start - timedelta(hours=2),
                    duration_minutes=60,
                    start_timestamp=start - timedelta(hours=3),
                    end_timestamp=start - timedelta(hours=1),
                ),
                Messages(
                    message_id="m1",
                    timestamp=start + timedelta(minutes=10),
                    platform="qq",
                    user_id="u1",
                    user_nickname="u1",
                    session_id="s1",
                    raw_content=b"",
                ),
                Messages(
                    message_id="m2",
                    timestamp=start + timedelta(minutes=20),
                    platform="qq",
                    user_id="u2",
                    user_nickname="u2",
                    session_id="s1",
                    reply_to="m1",
                    raw_content=b"",
                ),
                Messages(
                    message_id="notice",
                    timestamp=start + timedelta(minutes=25),
                    platform="qq",
                    user_id="u2",
                    user_nickname="u2",
                    session_id="s1",
                    reply_to="m1",
                    raw_content=b"",
                ),
            ]
        )
        session.commit()

    @contextmanager
    def session_factory(auto_commit: bool = False):
        del auto_commit
        with Session(engine, expire_on_commit=False) as session:
            yield session

    monkeypatch.setattr(statistics_service, "get_db_session", session_factory)

    executed_sql: List[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        executed_sql.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        summary = statistics_service.build_empty_dashboard_statistics().summary
        statistics_service._apply_summary_activity(summary, start, end)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        engine.dispose()

    assert summary.online_time == 1800.0
    assert summary.total_messages == 2
    assert summary.total_replies == 1
    online_queries = [sql for sql in executed_sql if "online_time" in sql]
    message_queries = [sql for sql in executed_sql if "mai_messages" in sql]
    assert len(online_queries) == 1 and " OR " not in online_queries[0].upper()
    assert len(message_queries) == 1
