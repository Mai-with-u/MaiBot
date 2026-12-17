from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
import asyncio
import json

from PIL import Image, UnidentifiedImageError
import pytest

from src.platform_io import avatar
from src.plugin_runtime import avatar_provider


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(avatar, "AVATAR_CACHE_ROOT", tmp_path)
    query = AsyncMock(
        return_value={"status": "available", "url": "https://example.com/avatar.png", "expires_in": 86400}
    )
    monkeypatch.setattr(avatar_provider, "query_adapter_avatar", query)
    output = BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format="PNG")
    download = AsyncMock(return_value=output.getvalue())
    instance = avatar.AvatarService()
    monkeypatch.setattr(instance, "_download", download)
    return instance, query, download


@pytest.mark.asyncio
async def test_cache_expiry_force_refresh_and_format_change(service, monkeypatch: pytest.MonkeyPatch):
    instance, query, download = service
    clock = 1000.0
    monkeypatch.setattr(avatar.time, "time", lambda: clock)
    first = await instance.get_avatar("qq", "1026294844")
    assert first.path.read_bytes() == download.return_value
    assert (await instance.get_avatar("qq", "1026294844")) == first
    assert query.await_count == 1
    assert set(first.to_dict()) == {"status", "url", "expires_at"}

    clock += 86401
    output = BytesIO()
    Image.new("RGB", (2, 2), "blue").save(output, format="JPEG")
    download.return_value = output.getvalue()
    refreshed = await instance.get_avatar("qq", "1026294844")
    assert refreshed.path.suffix == ".jpg"
    assert not first.path.exists()
    assert refreshed.expires_at > first.expires_at
    await instance.get_avatar("qq", "1026294844", force_refresh=True)
    assert query.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["unsupported", "missing"])
async def test_absent_avatars_have_short_expiring_cache(service, monkeypatch: pytest.MonkeyPatch, status: str):
    instance, query, download = service
    query.return_value = {"status": status}
    clock = 1000.0
    monkeypatch.setattr(avatar.time, "time", lambda: clock)
    result = await instance.get_avatar("custom", "person")
    assert result.status == status and result.path is None and result.url is None
    await instance.get_avatar("custom", "person")
    assert query.await_count == 1
    download.assert_not_awaited()
    clock += avatar.AVATAR_NEGATIVE_TTL + 1
    await instance.get_avatar("custom", "person")
    assert query.await_count == 2


@pytest.mark.asyncio
async def test_failure_does_not_serve_stale_image_or_hide_error(service):
    instance, query, download = service
    first = await instance.get_avatar("qq", "1")
    query.side_effect = RuntimeError("adapter disconnected")
    with pytest.raises(RuntimeError, match="adapter disconnected"):
        await instance.get_avatar("qq", "1", force_refresh=True)
    assert first.path.is_file()
    query.side_effect = None
    download.return_value = b"not an image"
    with pytest.raises(UnidentifiedImageError):
        await instance.get_avatar("qq", "1", force_refresh=True)
    assert first.path.is_file()


@pytest.mark.asyncio
async def test_concurrent_requests_share_refresh_and_keys_are_isolated(service):
    instance, query, download = service
    results = await asyncio.gather(*(instance.get_avatar("qq", "1") for _ in range(8)))
    assert len({result.path for result in results}) == 1
    assert download.await_count == 1
    group = await instance.get_avatar("qq", "1", "group")
    account = await instance.get_avatar("qq", "1", account_id="2", scope="connection")
    assert len({results[0].path, group.path, account.path}) == 3


@pytest.mark.asyncio
async def test_expired_cache_failure_is_exposed(service, monkeypatch: pytest.MonkeyPatch):
    instance, _query, download = service
    await instance.get_avatar("qq", "1")
    metadata_path = next(avatar.AVATAR_CACHE_ROOT.glob("remote/*.json"))
    metadata = json.loads(metadata_path.read_text())
    metadata["expires_at"] = 0
    metadata_path.write_text(json.dumps(metadata))
    download.side_effect = RuntimeError("download failed")
    cold_instance = avatar.AvatarService()
    monkeypatch.setattr(cold_instance, "_download", download)
    with pytest.raises(RuntimeError, match="download failed"):
        await cold_instance.get_avatar("qq", "1")


@pytest.mark.asyncio
async def test_cleanup_handles_bad_json_and_toctou_and_aclose_cancels_pending(
    service, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _query, _download = service
    remote_dir = avatar.AVATAR_CACHE_ROOT / "remote"
    remote_dir.mkdir(parents=True, exist_ok=True)
    bad_json = remote_dir / "corrupt.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    bad_img = remote_dir / "corrupt.png"
    bad_img.write_bytes(b"img")
    non_dict_json = remote_dir / "nondict.json"
    non_dict_json.write_text("[1, 2, 3]", encoding="utf-8")

    warnings: list[str] = []
    monkeypatch.setattr(avatar.logger, "warning", warnings.append)

    evicted = instance._cleanup_remote_cache()
    assert set(evicted) == {"corrupt", "nondict"}
    assert not bad_json.exists()
    assert not bad_img.exists()
    assert not non_dict_json.exists()
    assert len(warnings) == 2

    # 锁占用时非阻塞直接跳过，不阻塞也不更新清理时间戳。
    instance._remote_cleanup_at = None
    assert instance._cleanup_lock.acquire(blocking=False)
    try:
        assert instance._cleanup_remote_cache() == []
        assert instance._remote_cleanup_at is None
    finally:
        instance._cleanup_lock.release()

    # _read_cache 遇到不存在文件返回 None（防止清理删除引发 TOCTOU 报错）。
    assert instance._read_cache("missing-key") is None

    # aclose 先取消并等待 _pending 再关闭 client。
    started = asyncio.Event()
    gate = asyncio.Event()
    cancelled = False

    async def slow_resolve(*_args, **_kwargs):
        nonlocal cancelled
        started.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        return avatar.AvatarResult(status="missing", expires_at=9999999999.0)

    monkeypatch.setattr(instance, "_resolve", slow_resolve)
    fake_client = AsyncMock(is_closed=False)
    instance._client = fake_client

    req_task = asyncio.create_task(instance.get_avatar("qq", "slow-user"))
    await started.wait()
    await instance.aclose()
    assert cancelled is True
    assert not instance._pending
    fake_client.aclose.assert_awaited_once()
    with pytest.raises(asyncio.CancelledError):
        await req_task


def test_cleanup_runs_on_first_call_with_low_monotonic_uptime(service, monkeypatch: pytest.MonkeyPatch) -> None:
    instance, _query, _download = service
    remote_dir = avatar.AVATAR_CACHE_ROOT / "remote"
    remote_dir.mkdir(parents=True, exist_ok=True)
    first_bad = remote_dir / "cold_boot.json"
    first_bad.write_text("{broken", encoding="utf-8")

    monkeypatch.setattr(avatar.time, "monotonic", lambda: 10.0)

    assert instance._remote_cleanup_at is None
    assert instance._cleanup_remote_cache() == ["cold_boot"]
    assert not first_bad.exists()
    assert instance._remote_cleanup_at == 10.0

    second_bad = remote_dir / "within_cooldown.json"
    second_bad.write_text("{broken", encoding="utf-8")
    assert instance._cleanup_remote_cache() == []
    assert second_bad.exists()
    assert instance._remote_cleanup_at == 10.0
