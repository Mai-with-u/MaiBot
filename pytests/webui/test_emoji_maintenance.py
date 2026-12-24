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

    async def fake_run_once(*, max_candidates: int = 1, raise_on_error: bool = False) -> EmojiMaintenanceResult:
        assert raise_on_error is True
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
        }
        assert captured_limits == [12]


@pytest.mark.asyncio
async def test_run_emoji_maintenance_once_retries_when_catalog_changes_during_scan(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    new_emoji_path = tmp_path / "b.png"
    new_emoji_path.write_bytes(_png_bytes((10, 20, 30)))
    new_emoji = MaiEmoji(full_path=new_emoji_path)
    new_emoji.file_hash = "hash-b"
    new_emoji.description = "开心"
    new_emoji.emotion = ["开心"]

    scan_calls = 0

    def fake_scan() -> tuple[dict[str, MaiEmoji], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        if scan_calls == 1:
            # 模拟工作线程刚读完旧快照时，主循环并发发布了新表情 B
            manager.publish_registered_emoji(new_emoji)
            return {}, 0, 0, 0.0, 0.0
        return {"hash-b": new_emoji}, 0, 1, 0.0, 0.0

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(manager, "_scan_registered_emojis", fake_scan)

    result = await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=True)

    assert scan_calls == 2
    assert result.available_count == 1
    assert manager.get_emoji_by_hash("hash-b") is not None


@pytest.mark.asyncio
async def test_periodic_maintenance_skips_when_disabled_while_waiting_for_lock(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    scan_calls = 0

    def fake_scan() -> tuple[dict[str, MaiEmoji], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        return {}, 0, 0, 0.0, 0.0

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
async def test_run_emoji_maintenance_once_raises_when_catalog_retries_exhausted(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, manager = isolated_emoji_env
    scan_calls = 0

    def always_conflicting_scan() -> tuple[dict[str, MaiEmoji], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        manager._catalog_version += 1
        return {}, 0, 0, 0.0, 0.0

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(manager, "_scan_registered_emojis", always_conflicting_scan)

    with pytest.raises(RuntimeError, match="持续变更"):
        await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=True, raise_on_error=True)

    assert scan_calls == 3


@pytest.mark.asyncio
async def test_run_emoji_maintenance_once_reconciles_deletions_without_dropping_republished_entries(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, manager = isolated_emoji_env

    def make_emoji(name: str, file_hash: str) -> MaiEmoji:
        path = tmp_path / name
        path.write_bytes(_png_bytes((10, 20, 30)))
        emoji = MaiEmoji(full_path=path)
        emoji.file_hash = file_hash
        emoji.description = "开心"
        emoji.emotion = ["开心"]
        return emoji

    stale_emoji = make_emoji("stale.png", "hash-stale")
    missing_file_emoji = make_emoji("missing-disk.png", "hash-missing-disk")
    missing_file_emoji.full_path.unlink()
    republished_before_check = make_emoji("repub-before.png", "hash-repub-before")
    republished_during_check = make_emoji("repub-during.png", "hash-repub-during")
    concurrent_new = make_emoji("new.png", "hash-new")
    valid_existing = make_emoji("valid.png", "hash-valid")

    manager.publish_registered_emojis(
        [stale_emoji, missing_file_emoji, republished_before_check, republished_during_check, valid_existing]
    )

    # DB 保留 valid、republished_before_check 与 missing_file_emoji（文件已从磁盘删除）；
    # stale 和 republished_during_check 在 DB 中均视为已被删除。
    with Session(engine) as session:
        for emoji in (republished_before_check, valid_existing, missing_file_emoji):
            session.add(
                Images(
                    image_hash=emoji.file_hash,
                    description=emoji.description,
                    full_path=str(emoji.full_path),
                    image_type=ImageType.EMOJI,
                    is_registered=True,
                    is_banned=False,
                    no_file_flag=False,
                )
            )
        session.commit()

    scan_calls = 0

    def always_conflicting_scan() -> tuple[dict[str, MaiEmoji], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        with Session(engine) as session:
            exists = session.exec(select(Images).filter_by(image_hash=concurrent_new.file_hash)).first()
            if exists is None:
                session.add(
                    Images(
                        image_hash=concurrent_new.file_hash,
                        description=concurrent_new.description,
                        full_path=str(concurrent_new.full_path),
                        image_type=ImageType.EMOJI,
                        is_registered=True,
                        is_banned=False,
                        no_file_flag=False,
                    )
                )
                session.commit()
        manager.publish_registered_emoji(concurrent_new)
        return {}, 1, 1, 0.0, 0.0

    real_load_active = manager._load_active_registered_hashes

    def load_active_with_concurrent_republish() -> set[str]:
        active = real_load_active()
        # 模拟核对 DB 期间主循环重新发布了同哈希表情（甚至是同一对象实例）。
        manager.publish_registered_emoji(republished_during_check)
        return active

    async def fake_backfill() -> None:
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.backfill_emoji_index", fake_backfill)
    monkeypatch.setattr(manager, "_scan_registered_emojis", always_conflicting_scan)
    monkeypatch.setattr(manager, "_load_active_registered_hashes", load_active_with_concurrent_republish)

    result = await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=True, raise_on_error=False)

    assert scan_calls == 3
    assert manager.get_emoji_by_hash("hash-stale") is None
    assert manager.get_emoji_by_hash("hash-missing-disk") is None
    assert manager.get_emoji_by_hash("hash-valid") is not None
    assert manager.get_emoji_by_hash("hash-repub-before") is not None
    assert manager.get_emoji_by_hash("hash-repub-during") is not None
    assert manager.get_emoji_by_hash("hash-new") is not None
    assert result.available_count == 4


@pytest.mark.asyncio
async def test_load_active_registered_hashes_skips_unresolvable_row(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, manager = isolated_emoji_env
    valid_path = tmp_path / "ok.png"
    valid_path.write_bytes(_png_bytes((10, 20, 30)))

    with Session(engine) as session:
        session.add(
            Images(
                image_hash="hash-bad-path",
                description="bad",
                full_path="bad://path",
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=False,
                no_file_flag=False,
            )
        )
        session.add(
            Images(
                image_hash="hash-ok",
                description="ok",
                full_path=str(valid_path),
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=False,
                no_file_flag=False,
            )
        )
        session.commit()

    def fake_resolve(raw_path: object) -> Path | None:
        if str(raw_path) == "bad://path":
            raise OSError("invalid path")
        return valid_path

    monkeypatch.setattr(emoji_manager_module, "_resolve_existing_emoji_path", fake_resolve)
    assert manager._load_active_registered_hashes() == {"hash-ok"}


def test_remove_emojis_by_hash_clears_publish_version(
    isolated_emoji_env: tuple[Engine, EmojiManager],
    tmp_path: Path,
) -> None:
    _engine, manager = isolated_emoji_env
    path = tmp_path / "drop.png"
    path.write_bytes(_png_bytes((10, 20, 30)))
    emoji = MaiEmoji(full_path=path)
    emoji.file_hash = "hash-drop"
    emoji.description = "drop"
    emoji.emotion = ["drop"]

    manager.publish_registered_emoji(emoji)
    assert "hash-drop" in manager._hash_publish_versions

    manager.remove_emojis_by_hash(["hash-drop"])
    assert manager.get_emoji_by_hash("hash-drop") is None
    assert "hash-drop" not in manager._hash_publish_versions


@pytest.mark.asyncio
async def test_refresh_reports_index_backfill_failure_and_committed_counts_on_error(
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

    scan_calls = 0

    def always_conflicting_scan() -> tuple[dict[str, MaiEmoji], int, int, float, float]:
        nonlocal scan_calls
        scan_calls += 1
        manager._catalog_version += 1
        return {}, 2, 0, 0.0, 0.0

    monkeypatch.setattr(manager, "_scan_registered_emojis", always_conflicting_scan)
    with pytest.raises(RuntimeError, match="已提交：新注册 0 个，清理失效记录 6 条"):
        await manager.run_emoji_maintenance_once(scan_new=False, check_integrity=True, raise_on_error=True)


@pytest.mark.asyncio
async def test_get_emoji_description_inplace_restore_bumps_publish_version(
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
    version_before = manager._hash_publish_versions["hash-restore"]

    restored_emoji = MaiEmoji(full_path=restored_path)
    restored_emoji.file_hash = "hash-restore"

    async def fake_ensure_saved(*_args: object, **_kwargs: object) -> MaiEmoji:
        return restored_emoji

    monkeypatch.setattr(manager, "ensure_emoji_saved", fake_ensure_saved)
    await manager.get_emoji_description(emoji_bytes=png_data, emoji_hash="hash-restore")
    assert manager._hash_publish_versions["hash-restore"] > version_before
    assert manager.get_emoji_by_hash("hash-restore").full_path == restored_path
