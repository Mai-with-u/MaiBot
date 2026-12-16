"""表情语义索引、表情驻留字节与图片 VLM 并发的性能回归。"""

from collections import deque
from pathlib import Path
from types import SimpleNamespace

import asyncio
import gc
import hashlib
import io
import json
import re
import sqlite3

from PIL import Image as PILImage
import numpy as np
import pytest

from src.common.data_models.image_data_model import MaiEmoji
from src.common.utils.utils_image import ImageUtils
from src.emoji_system import semantic_match
from src.emoji_system.emoji_manager import emoji_manager
from src.emoji_system.semantic_match import EmojiTags


def _png_bytes(color: tuple[int, int, int] = (12, 34, 56)) -> bytes:
    buffer = io.BytesIO()
    PILImage.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _vector_selects(sql: str) -> bool:
    normalized = " ".join(sql.split())
    return (
        normalized.upper().startswith("SELECT")
        and "FROM vectors" in normalized
        and re.search(r"\bvector\b", normalized) is not None
    )


@pytest.mark.asyncio
async def test_semantic_index_reads_legacy_json_and_float32_blob_without_rescanning(monkeypatch, tmp_path):
    """老 JSON TEXT 与新 float32 BLOB 都能打分，连续查询只全表读取一次向量。"""
    database_path = tmp_path / "emoji_semantic_index.sqlite3"
    monkeypatch.setattr(semantic_match, "_index_path", database_path)
    monkeypatch.setattr(semantic_match, "_config_key", lambda: "cfg")
    monkeypatch.setattr(semantic_match, "_model_key", lambda _result: "space-a")
    axis = semantic_match._axis_key("cfg", "emotion")
    scans: list[str] = []
    real_connect = semantic_match.sqlite3.connect

    class _TrackingConnection:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql, parameters=()):
            if isinstance(sql, str) and _vector_selects(sql):
                scans.append(sql)
            return self._inner.execute(sql, parameters)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, traceback):
            return self._inner.__exit__(exc_type, exc, traceback)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def tracking_connect(*args, **kwargs):
        return _TrackingConnection(real_connect(*args, **kwargs))

    monkeypatch.setattr(semantic_match.sqlite3, "connect", tracking_connect)

    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS vectors ("
            "config TEXT, description TEXT, space TEXT, vector TEXT, "
            "PRIMARY KEY (config, description, space))"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS emoji_tags (image_hash TEXT PRIMARY KEY, tags TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO vectors VALUES (?, ?, ?, ?)",
            (axis, "平静", "space-a", np.asarray([1.0, 0.0], dtype=np.float32).tobytes()),
        )
        connection.execute(
            "INSERT INTO vectors VALUES (?, ?, ?, ?)",
            (axis, "兴奋", "space-a", json.dumps([3.0, 4.0])),
        )

    semantic_match.save_emoji_tags("calm", EmojiTags(emotion_tags=["平静"], content_tags=[]))
    semantic_match.save_emoji_tags("excited", EmojiTags(emotion_tags=["兴奋"], content_tags=[]))
    emojis = [
        SimpleNamespace(file_hash="calm", description="平静", last_used_time=None),
        SimpleNamespace(file_hash="excited", description="兴奋", last_used_time=None),
    ]
    monkeypatch.setattr(
        semantic_match,
        "emoji_manager",
        SimpleNamespace(emojis=emojis, recent_emoji_hashes=deque()),
    )

    async def embed_text(_text: str):
        return SimpleNamespace(embedding=[0.6, 0.8])

    monkeypatch.setattr(
        semantic_match,
        "EmbeddingServiceClient",
        lambda **_kwargs: SimpleNamespace(embed_text=embed_text),
    )

    matches = [await semantic_match.match_emoji_description("想兴奋", "session") for _ in range(10)]

    assert matches == ["excited"] * 10
    assert len(scans) == 1

    semantic_match._save_vector(axis, "新标签", "space-a", [0.0, 1.0])
    with real_connect(database_path) as connection:
        stored_type, stored_value = connection.execute(
            "SELECT typeof(vector), vector FROM vectors WHERE description = ?",
            ("新标签",),
        ).fetchone()
    assert stored_type == "blob"
    assert np.frombuffer(stored_value, dtype=np.float32).shape == (2,)
    assert len(scans) == 1


@pytest.mark.asyncio
async def test_registered_emoji_drops_bytes_and_save_lock_is_weak(monkeypatch, tmp_path):
    """注册后的表情不保留图片字节，哈希索引可直接命中，保存锁释放后可回收。"""
    payload = _png_bytes()
    emoji_path = tmp_path / "sticker.png"
    emoji_path.write_bytes(payload)
    file_hash = hashlib.sha256(payload).hexdigest()
    manager = emoji_manager
    original_index = dict(manager._emoji_by_hash)

    class _EmptyResult:
        @staticmethod
        def first():
            return None

    class _EmptySession:
        def exec(self, _statement):
            return _EmptyResult()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    async def build_description(target_emoji: MaiEmoji, session_id: str = ""):
        del session_id
        target_emoji.description = "开心"
        target_emoji.emotion = ["开心"]
        return True, target_emoji

    monkeypatch.setattr(semantic_match, "schedule_emoji_index", lambda _emoji_hash: None)
    monkeypatch.setattr("src.emoji_system.emoji_manager.global_config.emoji.content_filtration", False)
    monkeypatch.setattr("src.emoji_system.emoji_manager.global_config.emoji.do_replace", False)
    monkeypatch.setattr("src.emoji_system.emoji_manager.global_config.emoji.max_reg_num", 10**9)
    monkeypatch.setattr("src.emoji_system.emoji_manager.get_db_session", lambda auto_commit=True: _EmptySession())
    monkeypatch.setattr(manager, "build_emoji_description", build_description)
    monkeypatch.setattr(manager, "_mark_emoji_vlm_processed", lambda _emoji: None)
    monkeypatch.setattr(manager, "register_emoji_to_db", lambda _emoji, replace_hash=None: "registered")
    manager._emoji_by_hash = {}
    lock_key = f"perf-lock-{file_hash}"
    try:
        status = await manager.register_emoji_by_filename(emoji_path)
        registered = manager.get_emoji_by_hash(file_hash)
        assert status == "registered"
        assert registered is not None
        assert registered.image_bytes is None
        assert manager._emoji_by_hash[file_hash] is registered
        assert manager.emojis == [registered]
        assert manager._emoji_num == 1

        async def use_save_lock() -> None:
            save_lock = manager._emoji_save_locks.get(lock_key)
            if save_lock is None:
                save_lock = asyncio.Lock()
                manager._emoji_save_locks[lock_key] = save_lock
            async with save_lock:
                assert lock_key in manager._emoji_save_locks

        await use_save_lock()
        gc.collect()
        assert lock_key not in manager._emoji_save_locks
    finally:
        manager._emoji_by_hash = original_index
        manager._emoji_save_locks.pop(lock_key, None)


@pytest.mark.asyncio
async def test_image_builds_limit_vlm_and_drop_saved_bytes(monkeypatch, tmp_path):
    """12 个描述构建任务同时最多 4 个 VLM 调用，落盘后不保留图片字节。"""
    from src.chat.image_system import image_manager as image_module

    payload = _png_bytes((9, 8, 7))
    manager = image_module.image_manager
    monkeypatch.setattr(image_module, "IMAGE_DIR", tmp_path)
    monkeypatch.setattr(image_module.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(manager, "get_image_from_db", lambda _image_hash: None)
    monkeypatch.setattr(manager, "update_image_description", lambda _image: True)
    monkeypatch.setattr(image_module.prompt_manager, "get_prompt", lambda _name: SimpleNamespace())

    async def render_prompt(_template):
        return "describe"

    monkeypatch.setattr(image_module.prompt_manager, "render_prompt", render_prompt)
    active = 0
    peak = 0

    async def generate_response_for_image(*_args, **_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            return SimpleNamespace(response="一张图片")
        finally:
            active -= 1

    monkeypatch.setattr(image_module.vlm, "generate_response_for_image", generate_response_for_image)

    paths: list[Path] = []
    for index in range(12):
        path = tmp_path / f"frame-{index}.png"
        path.write_bytes(payload)
        paths.append(path)
        manager._schedule_description_build(f"hash-{index}", path)

    pending = list(manager._pending_description_tasks.values())
    assert len(pending) == 12
    await asyncio.gather(*pending)
    assert 1 < peak <= 4

    class _EmptyResult:
        @staticmethod
        def first():
            return None

    class _EmptySession:
        def __init__(self) -> None:
            self.record = None

        def exec(self, _statement):
            return _EmptyResult()

        def add(self, record) -> None:
            self.record = record

        def flush(self) -> None:
            if self.record is not None and self.record.id is None:
                self.record.id = 1

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(image_module, "get_db_session", lambda *_args, **_kwargs: _EmptySession())
    monkeypatch.setattr(
        "src.common.data_models.image_data_model.serialize_stored_image_path",
        lambda path: str(path),
    )
    saved = await manager.ensure_image_saved(payload)
    assert saved.image_bytes == b""


def test_gif_2_static_image_keeps_distinct_frames_at_target_height():
    """相似帧被跳过，选中的关键帧拼成高度 200 的静态图。"""
    red = PILImage.new("RGB", (100, 50), (255, 0, 0))
    similar = PILImage.new("RGB", (100, 50), (250, 0, 0))
    blue = PILImage.new("RGB", (100, 50), (0, 0, 255))
    buffer = io.BytesIO()
    red.save(buffer, format="GIF", save_all=True, append_images=[similar, blue], duration=80, loop=0)
    for frame in (red, similar, blue):
        frame.close()

    rendered = ImageUtils.gif_2_static_image(buffer.getvalue())
    with PILImage.open(io.BytesIO(rendered)) as image:
        assert image.format == "JPEG"
        assert image.size == (800, 200)
        left = image.crop((0, 0, 400, 200)).resize((1, 1)).getpixel((0, 0))
        right = image.crop((400, 0, 800, 200)).resize((1, 1)).getpixel((0, 0))
    assert isinstance(left, tuple)
    assert isinstance(right, tuple)
    assert left[0] > left[2]
    assert right[2] > right[0]


@pytest.mark.asyncio
async def test_ensure_image_saved_offloads_format_naming_and_model_to_single_worker(monkeypatch, tmp_path):
    import threading
    from src.chat.image_system import image_manager as image_module
    from src.common.data_models.image_data_model import BaseImageDataModel

    image_dir = tmp_path / "images"
    image_dir.mkdir()
    monkeypatch.setattr(image_module, "IMAGE_DIR", image_dir)

    main_tid = threading.get_ident()
    save_threads: list[int] = []
    manager = image_module.ImageManager()

    class _EmptyResult:
        @staticmethod
        def first():
            return None

    class _EmptySession:
        def __init__(self) -> None:
            self.record = None

        def exec(self, _statement):
            return _EmptyResult()

        def add(self, record) -> None:
            self.record = record

        def flush(self) -> None:
            if self.record is not None and self.record.id is None:
                self.record.id = 1

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(image_module, "get_db_session", lambda *_args, **_kwargs: _EmptySession())
    monkeypatch.setattr(
        "src.common.data_models.image_data_model.serialize_stored_image_path",
        lambda path: str(path),
    )

    async def fail_calc(_self):
        raise AssertionError("ensure_image_saved 不应在事件循环调用 calculate_hash_format")

    monkeypatch.setattr(BaseImageDataModel, "calculate_hash_format", fail_calc)
    original_save_sync = manager._save_image_sync

    def tracked_save_sync(hash_str: str, image_bytes: bytes):
        save_threads.append(threading.get_ident())
        return original_save_sync(hash_str, image_bytes)

    monkeypatch.setattr(manager, "_save_image_sync", tracked_save_sync)

    payload = _png_bytes((22, 44, 66))
    expected_hash = hashlib.sha256(payload).hexdigest()
    saved = await manager.ensure_image_saved(payload)
    assert len(save_threads) == 1
    assert save_threads[0] != main_tid
    assert saved.file_hash == expected_hash
    assert saved.image_format == "png"
    assert saved.full_path.name == f"{expected_hash}.png"
    assert saved.full_path.exists()
    assert saved.image_bytes == b""


def test_image_cache_cleanup_uses_short_projection_off_pool_and_ignores_emoji(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from sqlalchemy import create_engine
    from sqlmodel import SQLModel, Session
    from src.chat.image_system import image_cache_cleanup as cleanup_module
    from src.common.database.database_model import ImageType, Images

    image_dir = tmp_path / "images"
    emoji_dir = tmp_path / "emojis"
    image_dir.mkdir()
    emoji_dir.mkdir()

    now = datetime.now()
    old_ts = now - timedelta(days=20)
    fresh_ts = now - timedelta(days=1)

    expired_img = image_dir / "expired.png"
    expired_img.write_bytes(b"123456")
    fresh_img = image_dir / "fresh.png"
    fresh_img.write_bytes(b"abcdef")
    restored_img = image_dir / "restored.png"
    restored_img.write_bytes(b"restored")
    orphan_img = image_dir / "orphan.png"
    orphan_img.write_bytes(b"orphan")
    emoji_img = emoji_dir / "emoji.png"
    emoji_img.write_bytes(b"emoji")

    import os
    old_epoch = old_ts.timestamp()
    os.utime(orphan_img, (old_epoch, old_epoch))

    engine = create_engine(f"sqlite:///{tmp_path / 'cleanup.db'}")
    SQLModel.metadata.tables["images"].create(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Images(
                    image_hash="h_expired",
                    description="",
                    image_type=ImageType.IMAGE,
                    full_path=str(expired_img),
                    no_file_flag=False,
                    last_used_time=old_ts,
                ),
                Images(
                    image_hash="h_fresh",
                    description="",
                    image_type=ImageType.IMAGE,
                    full_path=str(fresh_img),
                    no_file_flag=False,
                    last_used_time=fresh_ts,
                ),
                Images(
                    image_hash="h_restored",
                    description="",
                    image_type=ImageType.IMAGE,
                    full_path=str(restored_img),
                    no_file_flag=True,
                    last_used_time=fresh_ts,
                ),
                Images(
                    image_hash="h_delete_rec",
                    description="",
                    image_type=ImageType.IMAGE,
                    full_path=str(image_dir / "gone.png"),
                    no_file_flag=True,
                    last_used_time=old_ts,
                ),
                Images(
                    image_hash="h_emoji",
                    description="",
                    image_type=ImageType.EMOJI,
                    full_path=str(emoji_img),
                    no_file_flag=False,
                    last_used_time=old_ts,
                ),
            ]
        )
        session.commit()

    open_sessions = 0
    session_opens = 0
    resolve_calls = 0

    class _TrackedSession:
        def __init__(self, *, auto_commit: bool = True) -> None:
            self._auto_commit = auto_commit
            self._session = Session(engine)

        def __enter__(self):
            nonlocal open_sessions, session_opens
            open_sessions += 1
            session_opens += 1
            return self._session.__enter__()

        def __exit__(self, exc_type, exc, tb):
            nonlocal open_sessions
            try:
                if exc_type is None and self._auto_commit:
                    self._session.commit()
            finally:
                open_sessions -= 1
                self._session.__exit__(exc_type, exc, tb)
            return False

    def tracked_resolve(path_text: str):
        nonlocal resolve_calls
        assert open_sessions == 0
        resolve_calls += 1
        return Path(path_text).resolve()

    monkeypatch.setattr(cleanup_module, "IMAGE_DIR", image_dir)
    monkeypatch.setattr(cleanup_module, "get_db_session", lambda auto_commit=True: _TrackedSession(auto_commit=auto_commit))
    monkeypatch.setattr(cleanup_module, "resolve_stored_image_path", tracked_resolve)

    config = SimpleNamespace(
        enabled=True,
        check_interval_hours=1.0,
        image_file_retention_days=7,
        no_file_result_retention_days=7,
    )
    result = cleanup_module.run_image_cache_cleanup(config)
    engine.dispose()

    assert result.removed_files == 1
    assert result.removed_bytes == 6
    assert result.marked_no_file_records == 1
    assert result.restored_file_flags == 1
    assert result.removed_records == 1
    assert result.removed_orphan_files == 1
    assert result.removed_orphan_bytes == 6
    assert session_opens == 2  # 1 短投影查询 + 1 短批写提交
    assert resolve_calls == 4  # 每条 IMAGE 记录仅 1 次 resolve
    assert not expired_img.exists()
    assert not orphan_img.exists()
    assert fresh_img.exists()
    assert restored_img.exists()
    assert emoji_img.exists()


def test_scan_registered_emojis_preserves_records_on_non_missing_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from contextlib import contextmanager
    from sqlalchemy import create_engine
    from sqlmodel import SQLModel, Session, select
    from src.common.database.database_model import ImageType, Images
    from src.emoji_system import emoji_manager as emoji_mod

    emoji_dir = tmp_path / "data" / "emoji"
    emoji_dir.mkdir(parents=True)
    valid_path = emoji_dir / "valid.png"
    valid_path.write_bytes(_png_bytes((1, 2, 3)))
    locked_path = emoji_dir / "locked.png"
    locked_path.write_bytes(_png_bytes((4, 5, 6)))
    missing_path = emoji_dir / "missing.png"

    engine = create_engine(f"sqlite:///{tmp_path / 'scan.db'}")
    SQLModel.metadata.tables["images"].create(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Images(
                    image_hash="h_valid",
                    description="正常",
                    image_type=ImageType.EMOJI,
                    full_path="data/emoji/valid.png",
                    is_registered=True,
                    is_banned=False,
                ),
                Images(
                    image_hash="h_missing",
                    description="缺失",
                    image_type=ImageType.EMOJI,
                    full_path="data/emoji/missing.png",
                    is_registered=True,
                    is_banned=False,
                ),
                Images(
                    image_hash="h_locked",
                    description="权限错误",
                    image_type=ImageType.EMOJI,
                    full_path="data/emoji/locked.png",
                    is_registered=True,
                    is_banned=False,
                ),
                Images(
                    image_hash="h_outside",
                    description="越界路径",
                    image_type=ImageType.EMOJI,
                    full_path="../outside.png",
                    is_registered=True,
                    is_banned=False,
                ),
            ]
        )
        session.commit()

    @contextmanager
    def db(auto_commit: bool = True):
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    original_stat = Path.stat

    def failing_stat(self: Path, *, follow_symlinks: bool = True):
        if self.name == "locked.png":
            raise PermissionError(f"permission denied: {self}")
        return original_stat(self, follow_symlinks=follow_symlinks)

    logged_exceptions: list[tuple[object, ...]] = []
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(emoji_mod, "EMOJI_DIR", emoji_dir)
    monkeypatch.setattr(emoji_mod, "get_db_session", db)
    monkeypatch.setattr(Path, "stat", failing_stat)
    monkeypatch.setattr(emoji_mod.logger, "exception", lambda *args, **_kw: logged_exceptions.append(args))

    manager = emoji_mod.EmojiManager()
    try:
        catalog, removed_count, candidate_count, _, _ = manager._scan_registered_emojis()
        assert set(catalog) == {"h_valid"}
        assert removed_count == 1
        assert candidate_count == 4
        assert len(logged_exceptions) == 2

        with Session(engine) as session:
            remaining = {row.image_hash for row in session.exec(select(Images)).all()}
        # 仅明确缺失文件的 h_missing 被清理；权限异常与越界路径记录必须保留。
        assert remaining == {"h_valid", "h_locked", "h_outside"}
        assert not missing_path.exists()
    finally:
        manager.shutdown()
        engine.dispose()


def test_collect_maintenance_known_paths_resolves_off_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sqlalchemy import create_engine
    from sqlmodel import SQLModel, Session
    from src.common.database.database_model import ImageType, Images
    from src.emoji_system import emoji_manager as emoji_mod

    emoji_dir = tmp_path / "data" / "emoji"
    emoji_dir.mkdir(parents=True)
    reg_file = emoji_dir / "reg.png"
    reg_file.write_bytes(_png_bytes())
    vlm_file = emoji_dir / "vlm.png"
    vlm_file.write_bytes(_png_bytes())
    raw_file = emoji_dir / "raw.png"
    raw_file.write_bytes(_png_bytes())

    engine = create_engine(f"sqlite:///{tmp_path / 'known.db'}")
    SQLModel.metadata.tables["images"].create(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Images(
                    image_hash="reg",
                    description="d",
                    image_type=ImageType.EMOJI,
                    full_path="data/emoji/reg.png",
                    is_registered=True,
                ),
                Images(
                    image_hash="vlm",
                    description="d",
                    image_type=ImageType.EMOJI,
                    full_path="data/emoji/vlm.png",
                    vlm_processed=True,
                ),
                Images(
                    image_hash="untracked",
                    description="",
                    image_type=ImageType.EMOJI,
                    full_path="data/emoji/raw.png",
                    is_registered=False,
                    is_banned=False,
                    vlm_processed=False,
                ),
            ]
        )
        session.commit()

    open_sessions = 0
    resolve_calls = 0

    class _TrackedSession:
        def __enter__(self):
            nonlocal open_sessions
            open_sessions += 1
            self._session = Session(engine)
            return self._session.__enter__()

        def __exit__(self, exc_type, exc, tb):
            nonlocal open_sessions
            open_sessions -= 1
            return self._session.__exit__(exc_type, exc, tb)

    original_resolve = emoji_mod._resolve_existing_emoji_path

    def tracked_resolve(raw_path):
        nonlocal resolve_calls
        assert open_sessions == 0
        resolve_calls += 1
        return original_resolve(raw_path)

    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(emoji_mod, "EMOJI_DIR", emoji_dir)
    monkeypatch.setattr(emoji_mod, "get_db_session", lambda auto_commit=False: _TrackedSession())
    monkeypatch.setattr(emoji_mod, "_resolve_existing_emoji_path", tracked_resolve)

    manager = emoji_mod.EmojiManager()
    try:
        known = manager._collect_maintenance_known_paths()
        assert known == {reg_file.resolve(), vlm_file.resolve()}
        assert resolve_calls == 2
    finally:
        manager.shutdown()
        engine.dispose()


@pytest.mark.asyncio
async def test_periodic_maintenance_skips_overwrite_when_catalog_version_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from src.emoji_system import emoji_manager as emoji_mod
    from src.emoji_system import semantic_match

    emoji_dir = tmp_path / "emoji"
    emoji_dir.mkdir()
    old_path = emoji_dir / "old.png"
    old_path.write_bytes(_png_bytes((10, 10, 10)))
    new_path = emoji_dir / "new.png"
    new_path.write_bytes(_png_bytes((20, 20, 20)))
    old_emoji = MaiEmoji(full_path=old_path)
    old_emoji.file_hash = "old-hash"
    new_emoji = MaiEmoji(full_path=new_path)
    new_emoji.file_hash = "new-hash"

    manager = emoji_mod.EmojiManager()
    monkeypatch.setattr(emoji_mod, "EMOJI_DIR", emoji_dir)
    monkeypatch.setattr(emoji_mod.global_config.emoji, "steal_emoji", False)
    monkeypatch.setattr(semantic_match, "backfill_emoji_index", lambda: asyncio.sleep(0))

    wait_calls = {"n": 0}

    async def fake_wait_for(awaitable, timeout):
        del timeout
        wait_calls["n"] += 1
        if wait_calls["n"] == 1:
            awaitable.close()
            raise asyncio.TimeoutError()
        awaitable.close()
        raise asyncio.CancelledError()

    monkeypatch.setattr(emoji_mod.asyncio, "wait_for", fake_wait_for)

    def scan_with_concurrent_publish():
        # 模拟扫描期间主循环并发发布新表情，递增 _catalog_version。
        manager.publish_registered_emoji(new_emoji)
        return {"old-hash": old_emoji}, 0, 1, 0.0, 0.0

    monkeypatch.setattr(manager, "_scan_registered_emojis", scan_with_concurrent_publish)

    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.periodic_emoji_maintenance()
        assert "new-hash" in manager._emoji_by_hash
        assert "old-hash" not in manager._emoji_by_hash

        # 版本未变化时允许原子替换。
        wait_calls["n"] = 0
        monkeypatch.setattr(manager, "_scan_registered_emojis", lambda: ({"old-hash": old_emoji}, 0, 1, 0.0, 0.0))
        with pytest.raises(asyncio.CancelledError):
            await manager.periodic_emoji_maintenance()
        assert list(manager._emoji_by_hash) == ["old-hash"]
    finally:
        manager.shutdown()


@pytest.mark.asyncio
async def test_review_emoji_for_registration_uses_get_prompt_async(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from unittest.mock import AsyncMock
    from src.emoji_system import emoji_manager as emoji_mod

    emoji_path = tmp_path / "review.png"
    emoji_path.write_bytes(_png_bytes())
    target_emoji = MaiEmoji(full_path=emoji_path)
    target_emoji.image_format = "png"

    manager = emoji_mod.EmojiManager()
    monkeypatch.setattr(emoji_mod.global_config.emoji, "content_filtration", True)
    monkeypatch.setattr(emoji_mod.config_manager, "is_vlm_task_configured", lambda: True)
    get_prompt_async = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(
        emoji_mod,
        "prompt_manager",
        SimpleNamespace(
            get_prompt=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("不应在事件循环直调同步 get_prompt")),
            get_prompt_async=get_prompt_async,
            render_prompt=AsyncMock(return_value="review"),
        ),
    )
    monkeypatch.setattr(
        emoji_mod.emoji_manager_vlm,
        "generate_response_for_image",
        AsyncMock(return_value=SimpleNamespace(response="是")),
    )
    try:
        assert await manager.review_emoji_for_registration(target_emoji, session_id="s1") is True
        get_prompt_async.assert_awaited_once_with("emoji_content_filtration")
    finally:
        manager.shutdown()
