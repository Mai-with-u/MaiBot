"""一次性维护任务表 `one_time_maintenance_tasks` 公共状态读写封装。"""

from __future__ import annotations

from dataclasses import dataclass
from json import dumps, loads
from typing import Any, Mapping, Sequence

from sqlalchemy import text


@dataclass(frozen=True)
class MaintenanceTaskRecord:
    """一次性维护任务表通用状态记录。"""

    phase: str
    status: str
    cursor_id: int
    stats: dict[str, int]


def _load_stats(raw_stats: Any, stat_keys: Sequence[str]) -> dict[str, int]:
    defaults = {key: 0 for key in stat_keys}
    if not isinstance(raw_stats, str) or not raw_stats.strip():
        return defaults
    try:
        parsed = loads(raw_stats)
    except Exception:
        return defaults
    if not isinstance(parsed, dict):
        return defaults
    return {key: int(parsed.get(key) or 0) for key in stat_keys}


def load_maintenance_task_state(
    session: Any,
    task_name: str,
    *,
    default_phase: str,
    default_status: str,
    stat_keys: Sequence[str],
) -> MaintenanceTaskRecord:
    """从 `one_time_maintenance_tasks` 读取任务状态；不存在时返回默认值。"""

    row = session.exec(
        text(
            """
            SELECT phase, status, cursor_id, stats_json
            FROM one_time_maintenance_tasks
            WHERE task_name = :task_name
            """
        ),
        params={"task_name": task_name},
    ).first()
    if row is None:
        return MaintenanceTaskRecord(
            phase=default_phase,
            status=default_status,
            cursor_id=0,
            stats={key: 0 for key in stat_keys},
        )
    return MaintenanceTaskRecord(
        phase=str(row[0] or default_phase),
        status=str(row[1] or default_status),
        cursor_id=int(row[2] or 0),
        stats=_load_stats(row[3], stat_keys),
    )


def save_maintenance_task_state(
    session: Any,
    task_name: str,
    *,
    phase: str,
    status: str,
    cursor_id: int,
    stats: Mapping[str, int],
    completed: bool = False,
    last_error: str = "",
) -> None:
    """向 `one_time_maintenance_tasks` 写入或更新任务状态。"""

    session.exec(
        text(
            """
            INSERT INTO one_time_maintenance_tasks (
                task_name, phase, status, cursor_id, stats_json,
                last_error, completed_at, updated_at
            )
            VALUES (
                :task_name, :phase, :status, :cursor_id, :stats_json,
                :last_error,
                CASE WHEN :completed = 1 THEN CURRENT_TIMESTAMP ELSE NULL END,
                CURRENT_TIMESTAMP
            )
            ON CONFLICT(task_name) DO UPDATE SET
                phase = excluded.phase,
                status = excluded.status,
                cursor_id = excluded.cursor_id,
                stats_json = excluded.stats_json,
                last_error = excluded.last_error,
                completed_at = CASE
                    WHEN :completed = 1 THEN CURRENT_TIMESTAMP
                    ELSE one_time_maintenance_tasks.completed_at
                END,
                updated_at = excluded.updated_at
            """
        ),
        params={
            "task_name": task_name,
            "phase": phase,
            "status": status,
            "cursor_id": cursor_id,
            "stats_json": dumps(dict(stats), ensure_ascii=False, separators=(",", ":")),
            "last_error": last_error[:1000] if last_error else None,
            "completed": 1 if completed else 0,
        },
    )
