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
    original_emojis = list(manager.emojis)
    original_num = manager._emoji_num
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
    monkeypatch.setattr("src.emoji_system.emoji_manager.get_db_session_manual", lambda: _EmptySession())
    monkeypatch.setattr(manager, "build_emoji_description", build_description)
    monkeypatch.setattr(manager, "_mark_emoji_vlm_processed", lambda _emoji: None)
    monkeypatch.setattr(manager, "register_emoji_to_db", lambda _emoji, replace_hash=None: "registered")
    manager.emojis = []
    manager._emoji_num = 0
    manager._emoji_by_hash = {}
    lock_key = f"perf-lock-{file_hash}"
    try:
        status = await manager.register_emoji_by_filename(emoji_path)
        registered = manager.get_emoji_by_hash(file_hash)
        assert status == "registered"
        assert registered is not None
        assert registered.image_bytes is None
        assert manager._emoji_by_hash[file_hash] is registered
        manager.emojis = []
        assert manager.get_emoji_by_hash(file_hash) is registered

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
        manager.emojis = original_emojis
        manager._emoji_num = original_num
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
