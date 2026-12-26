"""表情包检查间隔关闭（0 分钟）与 WebUI 手动刷新接口测试。"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import asyncio
import hashlib
import io

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image as PILImage
from pydantic import ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select
import pytest

from src.common.data_models.image_data_model import MaiEmoji
from src.common.database.database_model import Images, ImageType
from src.config.official_configs import EmojiConfig
from src.emoji_system import emoji_manager as emoji_manager_module
from src.emoji_system.emoji_manager import EmojiMaintenanceResult, EmojiManager
from src.webui.config_schema import ConfigSchemaGenerator
from src.webui.routers.emoji import routes as emoji_routes


def _png_bytes(color: tuple[int, int, int] = (24, 48, 96)) -> bytes:
    buffer = io.BytesIO()
    PILImage.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def isolated_emoji_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Engine, EmojiManager]]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[SQLModel.metadata.tables["images"]])

    @contextmanager
    def db_session(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(emoji_manager_module, "get_db_session", db_session)
    monkeypatch.setattr(emoji_routes, "get_db_session", db_session)
    monkeypatch.setattr(emoji_manager_module, "EMOJI_DIR", tmp_path)
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)

    manager = EmojiManager()
    try:
        yield engine, manager
    finally:
        manager.shutdown()
        engine.dispose()


def test_emoji_config_allows_zero_check_interval_and_rejects_negative() -> None:
    config = EmojiConfig(check_interval=0)
    assert config.check_interval == 0

    with pytest.raises(ValidationError):
        EmojiConfig(check_interval=-1)

    schema = ConfigSchemaGenerator.generate_config_schema(EmojiConfig, include_nested=False)
    interval_field = next(field for field in schema["fields"] if field["name"] == "check_interval")
    assert interval_field["minValue"] == 0


@pytest.mark.asyncio
async def test_run_emoji_maintenance_once_registers_candidates_and_cleans_stale_records(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, manager = isolated_emoji_env

    # 1. 预置一条指向缺失文件的破损已注册记录
    with Session(engine) as session:
        session.add(
            Images(
                image_hash="missing-hash",
                description="旧表情",
                full_path=str(tmp_path / "missing.png"),
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=False,
            )
        )
        session.commit()

    # 2. 在目录中放入一张尚未入库的新表情文件
    png_data = _png_bytes()
    candidate_path = tmp_path / "fresh.png"
    candidate_path.write_bytes(png_data)
    candidate_hash = hashlib.sha256(png_data).hexdigest()

    async def fake_invoke_hook(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(aborted=False, kwargs={})

    async def fake_build_description(target_emoji: MaiEmoji, *, session_id: str = "") -> tuple[bool, MaiEmoji]:
        del session_id
        target_emoji.description = "开心"
        target_emoji.emotion = ["开心"]
        return True, target_emoji

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr(
        emoji_manager_module,
        "_get_runtime_manager",
        lambda: SimpleNamespace(invoke_hook=fake_invoke_hook),
    )
    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr("src.emoji_system.semantic_match.schedule_emoji_index", lambda _hash: None)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "steal_emoji", True)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "max_reg_num", 10)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "do_replace", False)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "content_filtration", False)
    monkeypatch.setattr(manager, "build_emoji_description", fake_build_description)

    result = await manager.run_emoji_maintenance_once(max_candidates=5, raise_on_error=True)

    assert result.scanned_candidates == 1
    assert result.registered_count == 1
    assert result.removed_count == 1
    assert result.available_count == 1
    assert manager.get_emoji_by_hash(candidate_hash) is not None

    with Session(engine) as session:
        hashes = {row.image_hash for row in session.exec(select(Images)).all()}
        assert hashes == {candidate_hash}


@pytest.mark.asyncio
async def test_run_emoji_maintenance_once_respects_steal_emoji_disabled(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    (tmp_path / "unregistered.png").write_bytes(_png_bytes((90, 80, 70)))

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "steal_emoji", False)

    result = await manager.run_emoji_maintenance_once(max_candidates=5, raise_on_error=True)
    assert result.scanned_candidates == 0
    assert result.registered_count == 0
    assert result.available_count == 0


@pytest.mark.asyncio
async def test_periodic_emoji_maintenance_suspends_when_zero_and_wakes_on_reload(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    calls: list[int] = []
    ran_event = asyncio.Event()

    async def fake_backfill() -> None:
        return None

    async def fake_run_once(*, max_candidates: int = 1, **_kwargs: object) -> EmojiMaintenanceResult:
        calls.append(max_candidates)
        ran_event.set()
        return EmojiMaintenanceResult()

    real_wait_for = asyncio.wait_for

    async def fast_wait_for(awaitable: object, timeout: float | None) -> object:
        # 将定时分支的 60 秒等待缩短为 0.02 秒以便验证唤醒后恢复轮询
        short_timeout = 0.02 if timeout is not None and timeout >= 60 else timeout
        return await real_wait_for(awaitable, timeout=short_timeout)  # type: ignore[arg-type]

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(manager, "run_emoji_maintenance_once", fake_run_once)
    monkeypatch.setattr(emoji_manager_module.asyncio, "wait_for", fast_wait_for)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "check_interval", 0)

    task = asyncio.create_task(manager.periodic_emoji_maintenance())
    try:
        await asyncio.sleep(0.06)
        assert calls == []

        # 热重载修改为正整数间隔后应自动唤醒并进入定时维护
        monkeypatch.setattr(emoji_manager_module.global_config.emoji, "check_interval", 5)
        manager.reload_runtime_config()
        await real_wait_for(ran_event.wait(), timeout=1.0)
        assert calls == [1]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_emoji_webui_stats_and_manual_refresh_endpoints(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    captured_limits: list[int] = []

    async def fake_run_once(
        *,
        max_candidates: int = 1,
        raise_on_error: bool = False,
        reject_if_running: bool = False,
    ) -> EmojiMaintenanceResult:
        assert raise_on_error is True
        assert reject_if_running is True
        captured_limits.append(max_candidates)
        return EmojiMaintenanceResult(
            scanned_candidates=3,
            registered_count=2,
            skipped_count=1,
            failed_count=0,
            removed_count=1,
            available_count=15,
        )

    monkeypatch.setattr(manager, "run_emoji_maintenance_once", fake_run_once)
    monkeypatch.setattr(emoji_manager_module, "emoji_manager", manager)
    monkeypatch.setattr(emoji_routes.global_config.emoji, "check_interval", 0)

    app = FastAPI()
    app.include_router(emoji_routes.router, prefix="/api/webui")

    with TestClient(app) as client:
        stats_resp = client.get("/api/webui/emoji/stats/summary")
        assert stats_resp.status_code == 200
        stats_json = stats_resp.json()
        assert stats_json["success"] is True
        assert stats_json["data"]["check_interval"] == 0

        refresh_resp = client.post("/api/webui/emoji/maintenance/refresh?limit=12")
        assert refresh_resp.status_code == 200
        refresh_json = refresh_resp.json()
        assert refresh_json == {
            "success": True,
            "message": "刷新完成：新注册 2 个，清理失效记录 1 条，当前可用 15 个",
            "scanned_candidates": 3,
            "registered_count": 2,
            "skipped_count": 1,
            "failed_count": 0,
            "removed_count": 1,
            "available_count": 15,
            "index_backfill_ok": True,
            "stopped_on_failures": False,
        }
        assert captured_limits == [12]


@pytest.mark.asyncio
async def test_run_emoji_maintenance_once_merges_concurrent_changes_in_single_scan(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env

    def make_emoji(name: str, file_hash: str) -> MaiEmoji:
        path = tmp_path / name
        path.write_bytes(_png_bytes((10, 20, 30)))
        emoji = MaiEmoji(full_path=path)
        emoji.file_hash = file_hash
        emoji.description = "开心"
        emoji.emotion = ["开心"]
        return emoji

    keep_before = make_emoji("keep.png", "hash-keep")
    keep_refreshed = make_emoji("keep.png", "hash-keep")
    updated_before = make_emoji("updated-v1.png", "hash-updated")
    updated_concurrent = make_emoji("updated-v2.png", "hash-updated")
    deleted_concurrent = make_emoji("deleted.png", "hash-deleted")
    broken_emoji = make_emoji("broken.png", "hash-broken")
    new_concurrent = make_emoji("new-concurrent.png", "hash-b")

    manager.publish_registered_emojis([keep_before, updated_before, deleted_concurrent, broken_emoji])

    scan_calls = 0

    def fake_scan() -> tuple[dict[str, MaiEmoji], set[str], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        # 模拟工作线程扫描期间，主循环并发发布新表情 B、替换 hash-updated 并删除 hash-deleted
        manager.publish_registered_emojis([new_concurrent, updated_concurrent])
        manager.remove_emojis_by_hash(["hash-deleted"])
        return (
            {
                "hash-keep": keep_refreshed,
                "hash-updated": updated_before,
                "hash-deleted": deleted_concurrent,
            },
            {"hash-broken"},
            1,
            4,
            0.0,
            0.0,
        )

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(manager, "_scan_registered_emojis", fake_scan)

    result = await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=True)

    assert scan_calls == 1
    assert manager.get_emoji_by_hash("hash-keep") is keep_refreshed
    assert manager.get_emoji_by_hash("hash-updated") is updated_concurrent
    assert manager.get_emoji_by_hash("hash-deleted") is None
    assert manager.get_emoji_by_hash("hash-broken") is None
    assert manager.get_emoji_by_hash("hash-b") is new_concurrent
    assert result.removed_count == 1
    assert result.available_count == 3


@pytest.mark.asyncio
async def test_periodic_maintenance_skips_when_disabled_while_waiting_for_lock(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    scan_calls = 0

    def fake_scan() -> tuple[dict[str, MaiEmoji], set[str], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        return {}, set(), 0, 0, 0.0, 0.0

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(manager, "_scan_registered_emojis", fake_scan)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "check_interval", 5)

    lock = manager._get_maintenance_lock()
    await lock.acquire()
    task = asyncio.create_task(manager.run_emoji_maintenance_once(scan_new=False, is_periodic=True))
    await asyncio.sleep(0.02)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "check_interval", 0)
    lock.release()

    result = await task
    assert scan_calls == 0
    assert result.removed_count == 0


@pytest.mark.asyncio
async def test_manual_refresh_rejects_concurrent_run_with_409(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env

    lock = manager._get_maintenance_lock()
    await lock.acquire()
    try:
        with pytest.raises(emoji_manager_module.EmojiMaintenanceBusyError, match="正在刷新中"):
            await manager.run_emoji_maintenance_once(
                scan_new=False,
                check_integrity=False,
                reject_if_running=True,
            )
    finally:
        lock.release()


def test_manual_refresh_endpoint_rejects_concurrent_requests_with_409(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading

    _engine, manager = isolated_emoji_env
    monkeypatch.setattr(emoji_manager_module, "emoji_manager", manager)

    scan_entered = threading.Event()
    release_scan = threading.Event()

    def slow_scan() -> tuple[dict[str, MaiEmoji], set[str], int, int, float, float]:
        scan_entered.set()
        assert release_scan.wait(timeout=5.0)
        return {}, set(), 0, 0, 0.0, 0.0

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr(manager, "_scan_registered_emojis", slow_scan)
    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)

    app = FastAPI()
    app.include_router(emoji_routes.router, prefix="/api/webui")
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(client.post, "/api/webui/emoji/maintenance/refresh?limit=0")
        assert scan_entered.wait(timeout=5.0)
        try:
            second_resp = client.post("/api/webui/emoji/maintenance/refresh?limit=0")
            assert second_resp.status_code == 409
            assert "正在刷新中" in second_resp.json()["detail"]
        finally:
            release_scan.set()

        first_resp = first_future.result(timeout=5.0)
        assert first_resp.status_code == 200
        assert first_resp.json()["success"] is True


@pytest.mark.asyncio
async def test_run_emoji_maintenance_once_trips_circuit_breaker_on_consecutive_failures(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    monkeypatch.setattr(emoji_manager_module, "emoji_manager", manager)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "steal_emoji", True)
    monkeypatch.setattr(emoji_manager_module.global_config.emoji, "max_reg_num", 10)

    for idx in range(5):
        candidate = emoji_manager_module.EMOJI_DIR / f"fail_{idx}.png"
        candidate.write_bytes(_png_bytes((idx * 10 + 1, 20, 30)))

    register_calls = 0

    async def always_fail_register(_filename: Path) -> str:
        nonlocal register_calls
        register_calls += 1
        return "failed"

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr(manager, "register_emoji_by_filename", always_fail_register)
    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)

    result = await manager.run_emoji_maintenance_once(
        max_candidates=20,
        check_integrity=False,
    )
    assert register_calls == emoji_manager_module.MAX_CONSECUTIVE_MAINTENANCE_FAILURES
    assert result.scanned_candidates == emoji_manager_module.MAX_CONSECUTIVE_MAINTENANCE_FAILURES
    assert result.failed_count == emoji_manager_module.MAX_CONSECUTIVE_MAINTENANCE_FAILURES
    assert result.stopped_on_failures is True

    app = FastAPI()
    app.include_router(emoji_routes.router, prefix="/api/webui")
    with TestClient(app) as client:
        resp = client.post("/api/webui/emoji/maintenance/refresh?limit=20")
        assert resp.status_code == 200
        body = resp.json()
        assert body["stopped_on_failures"] is True
        assert "提前中止剩余候选扫描" in body["message"]


@pytest.mark.asyncio
async def test_refresh_reports_index_backfill_failure_and_scan_error(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env

    async def failing_backfill() -> None:
        raise RuntimeError("index boom")

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", failing_backfill)
    result = await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=False)
    assert result.index_backfill_ok is False

    monkeypatch.setattr(emoji_manager_module, "emoji_manager", manager)
    app = FastAPI()
    app.include_router(emoji_routes.router, prefix="/api/webui")
    with TestClient(app) as client:
        resp = client.post("/api/webui/emoji/maintenance/refresh?limit=0")
        assert resp.status_code == 200
        body = resp.json()
        assert body["index_backfill_ok"] is False
        assert "向量索引补算失败" in body["message"]

    def failing_scan() -> tuple[dict[str, MaiEmoji], set[str], int, int, float, float]:
        raise RuntimeError("db scan exploded")

    monkeypatch.setattr(manager, "_scan_registered_emojis", failing_scan)
    with pytest.raises(RuntimeError, match="db scan exploded"):
        await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=True, raise_on_error=True)


@pytest.mark.asyncio
async def test_get_emoji_description_inplace_restore_updates_catalog(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    png_data = _png_bytes((30, 60, 90))
    missing_path = tmp_path / "gone.png"
    missing_path.write_bytes(png_data)
    restored_path = tmp_path / "restored.png"
    restored_path.write_bytes(png_data)

    emoji = MaiEmoji(full_path=missing_path)
    emoji.file_hash = "hash-restore"
    emoji.description = "开心"
    emoji.emotion = ["开心"]
    manager.publish_registered_emoji(emoji)
    missing_path.unlink()

    restored_emoji = MaiEmoji(full_path=restored_path)
    restored_emoji.file_hash = "hash-restore"

    async def fake_ensure_saved(*_args: object, **_kwargs: object) -> MaiEmoji:
        return restored_emoji

    monkeypatch.setattr(manager, "ensure_emoji_saved", fake_ensure_saved)
    await manager.get_emoji_description(emoji_bytes=png_data, emoji_hash="hash-restore")
    assert manager.get_emoji_by_hash("hash-restore").full_path == restored_path
