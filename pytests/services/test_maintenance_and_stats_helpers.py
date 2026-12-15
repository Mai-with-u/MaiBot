from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session, create_engine

from src.prompt.prompt_manager import Prompt, PromptManager
from src.services import image_path_maintenance_service as image_maint
from src.services import tool_record_cleanup_service as tool_cleanup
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
