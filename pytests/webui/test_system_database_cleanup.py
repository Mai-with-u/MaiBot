"""数据库清理白名单、按天预览计数与实际删除行数。"""

from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

import pytest

from src.webui.routers import system as system_module
from src.webui.routes import router as webui_router

OLDER_THAN_DAYS_OLD_COUNTS = {
    "mai_messages": 2,
    "maisaka_monitor_events": 1,
    "model_task_usage": 1,
}
OLDER_THAN_DAYS_RECENT_COUNTS = {
    "mai_messages": 1,
    "maisaka_monitor_events": 1,
    "model_task_usage": 2,
}
STATISTICS_USAGE_HOURLY_COUNT = 4
OLDER_THAN_DAYS_TABLES = list(OLDER_THAN_DAYS_OLD_COUNTS)
ALL_TRACKED_TABLES = [*OLDER_THAN_DAYS_TABLES, "statistics_usage_hourly"]


def _create_cleanup_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    now = datetime.now()
    old_time = now - timedelta(days=120)
    recent_time = now - timedelta(days=5)
    very_old_stamp = (now - timedelta(days=400)).timestamp()
    recent_stamp = now.timestamp()
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE mai_messages (id INTEGER PRIMARY KEY, timestamp DATETIME)"
        ))
        connection.execute(text(
            "CREATE TABLE maisaka_monitor_events ("
            "event_id INTEGER PRIMARY KEY, timestamp FLOAT NOT NULL, created_at DATETIME NOT NULL)"
        ))
        connection.execute(text(
            "CREATE TABLE statistics_usage_hourly (id INTEGER PRIMARY KEY, bucket_time DATETIME)"
        ))
        connection.execute(text(
            "CREATE TABLE model_task_usage ("
            "bucket_time DATETIME NOT NULL, task_name TEXT NOT NULL, PRIMARY KEY (bucket_time, task_name))"
        ))
        for _index in range(OLDER_THAN_DAYS_OLD_COUNTS["mai_messages"]):
            connection.execute(
                text("INSERT INTO mai_messages (timestamp) VALUES (:timestamp)"),
                {"timestamp": old_time},
            )
        connection.execute(
            text("INSERT INTO mai_messages (timestamp) VALUES (:timestamp)"),
            {"timestamp": recent_time},
        )
        # created_at 与 timestamp 故意相反，确认清理和预览使用 created_at。
        connection.execute(
            text(
                "INSERT INTO maisaka_monitor_events (timestamp, created_at) "
                "VALUES (:timestamp, :created_at)"
            ),
            {"timestamp": recent_stamp, "created_at": old_time},
        )
        connection.execute(
            text(
                "INSERT INTO maisaka_monitor_events (timestamp, created_at) "
                "VALUES (:timestamp, :created_at)"
            ),
            {"timestamp": very_old_stamp, "created_at": recent_time},
        )
        for _index in range(STATISTICS_USAGE_HOURLY_COUNT - 1):
            connection.execute(
                text("INSERT INTO statistics_usage_hourly (bucket_time) VALUES (:bucket_time)"),
                {"bucket_time": old_time},
            )
        connection.execute(
            text("INSERT INTO statistics_usage_hourly (bucket_time) VALUES (:bucket_time)"),
            {"bucket_time": recent_time},
        )
        connection.execute(
            text(
                "INSERT INTO model_task_usage (bucket_time, task_name) "
                "VALUES (:bucket_time, :task_name)"
            ),
            {"bucket_time": old_time, "task_name": "old-a"},
        )
        for task_name in ("recent-a", "recent-b"):
            connection.execute(
                text(
                    "INSERT INTO model_task_usage (bucket_time, task_name) "
                    "VALUES (:bucket_time, :task_name)"
                ),
                {"bucket_time": recent_time, "task_name": task_name},
            )
    return engine


def _counts(engine) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as connection:
        for table_name in ALL_TRACKED_TABLES:
            counts[table_name] = int(
                connection.execute(text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one()
            )
    return counts


@pytest.fixture
def cleanup_db(monkeypatch):
    engine = _create_cleanup_engine()
    monkeypatch.setattr(system_module, "engine", engine)

    def forbid_vacuum():
        raise AssertionError("测试不应执行真实数据库 VACUUM")

    monkeypatch.setattr(system_module, "_vacuum_database_response", forbid_vacuum)
    app = FastAPI()
    app.include_router(webui_router)
    client = TestClient(app)
    yield client, engine
    engine.dispose()


def test_database_cleanup_whitelist_includes_monitor_and_usage_tables():
    tables = system_module._DATABASE_CLEANUP_TABLES
    assert tables["maisaka_monitor_events"] == {
        "label": "MaiSaka 监控事件",
        "category": "调用与统计",
        "description": "思考过程、消息发送与工具执行的监控事件记录。",
        "date_column": "created_at",
    }
    assert tables["statistics_usage_hourly"] == {
        "label": "用量小时统计",
        "category": "统计缓存",
        "description": "按小时全维度汇总的模型用量统计缓存。",
        "date_column": "bucket_time",
    }
    assert tables["model_task_usage"] == {
        "label": "模型任务分钟统计",
        "category": "统计缓存",
        "description": "模型任务的分钟级调用与失败尝试汇总。",
        "date_column": "bucket_time",
    }


def test_preview_older_than_days_counts_only_rows_before_cutoff(cleanup_db):
    client, _engine = cleanup_db
    response = client.post(
        "/api/webui/system/local-cache/database/cleanup-preview",
        json={
            "tables": OLDER_THAN_DAYS_TABLES,
            "database_mode": "older_than_days",
            "older_than_days": 90,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["per_table"] == OLDER_THAN_DAYS_OLD_COUNTS
    assert body["total_records"] == sum(OLDER_THAN_DAYS_OLD_COUNTS.values())

    beyond_existing = client.post(
        "/api/webui/system/local-cache/database/cleanup-preview",
        json={
            "tables": OLDER_THAN_DAYS_TABLES,
            "database_mode": "older_than_days",
            "older_than_days": 200,
        },
    )
    assert beyond_existing.status_code == 200
    beyond_body = beyond_existing.json()
    assert beyond_body["total_records"] == 0
    assert sum(beyond_body["per_table"].values()) == 0


def test_cleanup_older_than_days_deletes_only_old_rows_and_reports_per_table(cleanup_db):
    client, engine = cleanup_db
    response = client.post(
        "/api/webui/system/local-cache/cleanup",
        json={
            "target": "database_logs",
            "tables": OLDER_THAN_DAYS_TABLES,
            "database_mode": "older_than_days",
            "older_than_days": 90,
            "vacuum_after_cleanup": False,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["removed_records"] == sum(OLDER_THAN_DAYS_OLD_COUNTS.values())
    assert body["removed_by_table"] == OLDER_THAN_DAYS_OLD_COUNTS
    assert _counts(engine) == {
        **OLDER_THAN_DAYS_RECENT_COUNTS,
        "statistics_usage_hourly": STATISTICS_USAGE_HOURLY_COUNT,
    }


def test_hourly_cumulative_tables_reject_older_than_days_cleanup(cleanup_db):
    client, engine = cleanup_db
    before = _counts(engine)
    for hourly_table in sorted(system_module._HOURLY_CUMULATIVE_CLEANUP_TABLES):
        preview = client.post(
            "/api/webui/system/local-cache/database/cleanup-preview",
            json={
                "tables": [hourly_table],
                "database_mode": "older_than_days",
                "older_than_days": 90,
            },
        )
        assert preview.status_code == 400
        cleanup = client.post(
            "/api/webui/system/local-cache/cleanup",
            json={
                "target": "database_logs",
                "tables": [hourly_table],
                "database_mode": "older_than_days",
                "older_than_days": 90,
                "vacuum_after_cleanup": False,
            },
        )
        assert cleanup.status_code == 400
    assert _counts(engine) == before


def _create_cursor_cleanup_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    now = datetime.now()
    old_time = now - timedelta(days=120)
    recent_time = now - timedelta(days=5)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE mai_messages (id INTEGER PRIMARY KEY, timestamp DATETIME)"))
        connection.execute(text("CREATE TABLE tool_records (id INTEGER PRIMARY KEY, timestamp DATETIME)"))
        connection.execute(text("CREATE TABLE llm_usage (id INTEGER PRIMARY KEY, timestamp DATETIME)"))
        connection.execute(text("CREATE TABLE statistics_usage_hourly (id INTEGER PRIMARY KEY, bucket_time DATETIME)"))
        connection.execute(
            text(
                "CREATE TABLE statistics_aggregation_cursors ("
                "source_name VARCHAR(100) PRIMARY KEY, "
                "last_processed_id INTEGER NOT NULL DEFAULT 0, "
                "updated_at DATETIME NOT NULL)"
            )
        )
        for row_id, ts in ((1, old_time), (5, recent_time), (10, old_time)):
            connection.execute(
                text("INSERT INTO mai_messages (id, timestamp) VALUES (:row_id, :timestamp)"),
                {"row_id": row_id, "timestamp": ts},
            )
        for row_id, ts in ((1, old_time), (2, old_time)):
            connection.execute(
                text("INSERT INTO tool_records (id, timestamp) VALUES (:row_id, :timestamp)"),
                {"row_id": row_id, "timestamp": ts},
            )
        for row_id, ts in ((1, old_time), (12, recent_time)):
            connection.execute(
                text("INSERT INTO llm_usage (id, timestamp) VALUES (:row_id, :timestamp)"),
                {"row_id": row_id, "timestamp": ts},
            )
        connection.execute(
            text("INSERT INTO statistics_usage_hourly (id, bucket_time) VALUES (1, :bucket_time)"),
            {"bucket_time": old_time},
        )
        for source_name, last_id in (
            ("messages", 10),
            ("tool_records", 2),
            ("model_usage", 3),
            ("usage_hourly_v1", 99),
        ):
            connection.execute(
                text(
                    "INSERT INTO statistics_aggregation_cursors (source_name, last_processed_id, updated_at) "
                    "VALUES (:source_name, :last_processed_id, CURRENT_TIMESTAMP)"
                ),
                {"source_name": source_name, "last_processed_id": last_id},
            )
    return engine


def _cursor_map(engine) -> dict[str, int]:
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT source_name, last_processed_id FROM statistics_aggregation_cursors")
        ).all()
    return {str(name): int(last_id) for name, last_id in rows}


def test_cleanup_syncs_and_clamps_statistics_aggregation_cursors(monkeypatch):
    engine = _create_cursor_cleanup_engine()
    monkeypatch.setattr(system_module, "engine", engine)
    monkeypatch.setattr(system_module, "_vacuum_database_response", lambda: None)
    app = FastAPI()
    app.include_router(webui_router)
    client = TestClient(app)
    try:
        partial_resp = client.post(
            "/api/webui/system/local-cache/cleanup",
            json={
                "target": "database_logs",
                "tables": ["mai_messages", "tool_records", "llm_usage"],
                "database_mode": "older_than_days",
                "older_than_days": 90,
                "vacuum_after_cleanup": False,
            },
        )
        assert partial_resp.status_code == 200
        # mai_messages 剩余 MAX(id)=5 -> 游标从 10 钳制为 5；
        # tool_records 按天数已全删空 -> 游标归 0；
        # llm_usage 剩余 MAX(id)=12，原游标 3/99 分别保持 3 与钳制为 12。
        assert _cursor_map(engine) == {
            "messages": 5,
            "tool_records": 0,
            "model_usage": 3,
            "usage_hourly_v1": 12,
        }

        full_hourly_resp = client.post(
            "/api/webui/system/local-cache/cleanup",
            json={
                "target": "database_logs",
                "tables": ["statistics_usage_hourly"],
                "database_mode": "all",
                "vacuum_after_cleanup": False,
            },
        )
        assert full_hourly_resp.status_code == 200
        assert _cursor_map(engine) == {
            "messages": 5,
            "tool_records": 0,
            "model_usage": 3,
            "usage_hourly_v1": 0,
        }

        full_source_resp = client.post(
            "/api/webui/system/local-cache/cleanup",
            json={
                "target": "database_logs",
                "tables": ["mai_messages", "llm_usage"],
                "database_mode": "all",
                "vacuum_after_cleanup": False,
            },
        )
        assert full_source_resp.status_code == 200
        assert _cursor_map(engine) == {
            "messages": 0,
            "tool_records": 0,
            "model_usage": 0,
            "usage_hourly_v1": 0,
        }
    finally:
        engine.dispose()


def test_unknown_cleanup_table_returns_http_400(cleanup_db):
    client, engine = cleanup_db
    before = _counts(engine)
    cleanup = client.post(
        "/api/webui/system/local-cache/cleanup",
        json={
            "target": "database_logs",
            "tables": ["mai_messages", "not_allowed"],
            "database_mode": "all",
            "vacuum_after_cleanup": False,
        },
    )
    assert cleanup.status_code == 400
    assert _counts(engine) == before

    preview = client.post(
        "/api/webui/system/local-cache/database/cleanup-preview",
        json={"tables": ["not_allowed"], "database_mode": "all"},
    )
    assert preview.status_code == 400
    assert _counts(engine) == before
