from io import BytesIO
from pathlib import Path
from typing import Dict, List, Tuple

from PIL import Image
import asyncio
import pytest

from src.chat.image_system import image_manager as image_manager_module
from src.common.data_models.image_data_model import MaiImage
from src.config.config import global_config


def _write_png(path: Path, size: Tuple[int, int], color: Tuple[int, int, int]) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    data = buffer.getvalue()
    path.write_bytes(data)
    return data


@pytest.mark.asyncio
async def test_vlm_concurrency_limit_one_handles_timeout_and_delays_disk_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(global_config.visual, "vlm_max_concurrency", 1)
    monkeypatch.setattr(image_manager_module.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(image_manager_module, "IMAGE_DIR", tmp_path / "images")
    monkeypatch.setattr(image_manager_module, "is_image_memory_enabled", lambda: False)

    manager = image_manager_module.ImageManager()
    monkeypatch.setattr(manager, "get_image_from_db", lambda _hash: None)

    saved_descriptions: Dict[str, str] = {}

    def record_update(mai_image: MaiImage) -> bool:
        saved_descriptions[mai_image.file_hash] = str(mai_image.description)
        return True

    monkeypatch.setattr(manager, "update_image_description", record_update)

    in_flight = 0
    max_in_flight = 0
    read_states: List[Tuple[str, int, int]] = []
    real_read_bytes = Path.read_bytes

    def tracking_read_bytes(self: Path) -> bytes:
        if self.parent == tmp_path:
            read_states.append((self.name, manager._vlm_semaphore._active, in_flight))
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", tracking_read_bytes)

    first_hash = "hash-0"
    payload_to_hash: Dict[bytes, str] = {}

    async def fake_describe(image_bytes: bytes, image_format: str, *, prompt_suffix: str = "") -> str:
        nonlocal in_flight, max_in_flight
        del image_format, prompt_suffix
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            image_hash = payload_to_hash[image_bytes]
            if image_hash == first_hash:
                raise TimeoutError("模拟 VLM 超时")
            return f"desc:{image_hash}"
        finally:
            in_flight -= 1

    monkeypatch.setattr(manager, "_describe_image_unlocked", fake_describe)

    for index in range(6):
        image_hash = f"hash-{index}"
        file_path = tmp_path / f"img-{index}.png"
        payload = _write_png(file_path, (32, 32), (index * 30, 100, 150))
        payload_to_hash[payload] = image_hash
        manager._schedule_description_build(image_hash, file_path)

    await manager.shutdown()

    assert max_in_flight == 1
    assert len(read_states) == 6
    assert all(gate_active == 1 and vlm_active == 0 for _name, gate_active, vlm_active in read_states)
    assert saved_descriptions == {f"hash-{index}": f"desc:hash-{index}" for index in range(1, 6)}


@pytest.mark.asyncio
async def test_vlm_background_deduplicates_same_hash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(global_config.visual, "vlm_max_concurrency", 2)
    monkeypatch.setattr(image_manager_module.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(image_manager_module, "IMAGE_DIR", tmp_path / "images")
    monkeypatch.setattr(image_manager_module, "is_image_memory_enabled", lambda: False)

    manager = image_manager_module.ImageManager()
    monkeypatch.setattr(manager, "get_image_from_db", lambda _hash: None)
    monkeypatch.setattr(manager, "update_image_description", lambda _img: True)

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_describe(image_bytes: bytes, image_format: str, *, prompt_suffix: str = "") -> str:
        nonlocal calls
        del image_bytes, image_format, prompt_suffix
        calls += 1
        entered.set()
        await release.wait()
        return "desc"

    monkeypatch.setattr(manager, "_describe_image_unlocked", fake_describe)

    file_path = tmp_path / "dup.png"
    _write_png(file_path, (32, 32), (10, 20, 30))
    manager._schedule_description_build("same-hash", file_path)
    manager._schedule_description_build("same-hash", file_path)
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    manager._schedule_description_build("same-hash", file_path)

    assert len(manager._pending_description_tasks) == 1
    release.set()
    await manager.shutdown()
    assert calls == 1


@pytest.mark.asyncio
async def test_vlm_concurrency_limit_updates_dynamically_and_recovers_from_cancel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(image_manager_module, "IMAGE_DIR", tmp_path / "images")
    monkeypatch.setattr(image_manager_module.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(global_config.visual, "vlm_max_concurrency", 1)

    manager = image_manager_module.ImageManager()
    first_entered = asyncio.Event()
    first_release = asyncio.Event()
    both_entered = asyncio.Event()
    in_flight = 0
    max_in_flight = 0
    mode = "single"

    async def fake_describe(image_bytes: bytes, image_format: str, *, prompt_suffix: str = "") -> str:
        nonlocal in_flight, max_in_flight
        del image_bytes, image_format, prompt_suffix
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            if mode == "single":
                first_entered.set()
                await first_release.wait()
            else:
                if in_flight >= 2:
                    both_entered.set()
                await asyncio.wait_for(both_entered.wait(), timeout=2.0)
            return "ok"
        finally:
            in_flight -= 1

    monkeypatch.setattr(manager, "_describe_image_unlocked", fake_describe)

    task1 = asyncio.create_task(manager.describe_image(b"1", "png"))
    await asyncio.wait_for(first_entered.wait(), timeout=2.0)
    task2 = asyncio.create_task(manager.describe_image(b"2", "png"))
    await asyncio.sleep(0)
    assert not task2.done()

    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2

    first_release.set()
    assert await task1 == "ok"
    assert manager._vlm_semaphore._active == 0

    mode = "double"
    max_in_flight = 0
    monkeypatch.setattr(global_config.visual, "vlm_max_concurrency", 2)
    results = await asyncio.gather(
        manager.describe_image(b"a", "png"),
        manager.describe_image(b"b", "png"),
    )
    assert results == ["ok", "ok"]
    assert max_in_flight == 2
    assert manager._vlm_semaphore._active == 0
