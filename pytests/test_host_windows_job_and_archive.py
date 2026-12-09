from pathlib import Path
from typing import Any, List

import ctypes
import errno
import os

import pytest

from src.host.bot_operations import archive_bot, recover_archives
from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.registry import Registry
from src.host.windows_job import WindowsJob


class _Kernel:
    def __init__(self) -> None:
        self.process_ids: List[int] = []
        self.open_result = 0
        self.last_error = 0
        self.wait_result = 258
        self.query_image_result = 0
        self.in_job = True

    def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> int:
        return self.open_result

    def IsProcessInJob(self, _process: int, _job: int, result: Any) -> bool:
        from ctypes import wintypes

        ctypes.cast(result, ctypes.POINTER(wintypes.BOOL))[0] = self.in_job
        return True

    def CloseHandle(self, _handle: int) -> bool:
        return True

    def WaitForSingleObject(self, _process: int, _timeout: int) -> int:
        return self.wait_result

    def QueryFullProcessImageNameW(self, _process: int, _flags: int, _path: object, _size: object) -> int:
        return self.query_image_result


def _make_job(kernel: _Kernel) -> WindowsJob:
    job = object.__new__(WindowsJob)
    job._kernel = kernel
    job._handle = 1
    job._pending_processes = {}
    job._process_ids = lambda: list(kernel.process_ids)
    return job


def _patch_last_error(monkeypatch: pytest.MonkeyPatch, kernel: _Kernel) -> None:
    def get_last_error() -> int:
        return kernel.last_error

    monkeypatch.setattr(ctypes, "get_last_error", get_last_error, raising=False)
    if not hasattr(ctypes, "WinError"):
        def win_error(code: int | None = None, descr: str | None = None) -> OSError:
            if code is None:
                code = get_last_error()
            return OSError(code or 0, descr or f"Windows error {code}")

        monkeypatch.setattr(ctypes, "WinError", win_error, raising=False)


def _owned_bot(tmp_path: Path, bot_id: str):
    registry = Registry(tmp_path)
    registry.create()
    directory = tmp_path / "bots" / bot_id
    directory.mkdir(parents=True)
    bot = registry.add_bot("归档测试", directory, owned=True, initialization="initialized", bot_id=bot_id)
    return registry, Workspace(tmp_path, registry, HostConfig()), bot


def test_access_denied_does_not_block_job_shutdown_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = _Kernel()
    kernel.process_ids = [4242]
    kernel.open_result = 77
    kernel.wait_result = 258
    kernel.query_image_result = 0
    kernel.last_error = 5
    job = _make_job(kernel)
    _patch_last_error(monkeypatch, kernel)

    assert job.live_processes() == {4242: "<access denied>"}

    job._pending_processes.clear()
    kernel.open_result = 0
    kernel.last_error = 5
    job._retain_processes()
    assert job._pending_processes == {}

    kernel.last_error = 6
    with pytest.raises(OSError):
        job._retain_processes()


def test_archive_bot_copies_across_devices_when_rename_raises_exdev(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bot_id = "a" * 32
    registry, workspace, bot = _owned_bot(tmp_path, bot_id)
    (bot.directory / "marker.txt").write_text("keep-me", encoding="utf-8")
    target = workspace.host_directory / "archives" / bot.bot_id / "instance"
    isolated = bot.directory.with_name(f".archive-{bot.bot_id}")
    original_rename = Path.rename

    def rename(self: Path, destination: Path) -> Path:
        if self == isolated and destination == target:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return original_rename(self, destination)

    monkeypatch.setattr(Path, "rename", rename)

    result = archive_bot(workspace, bot)

    assert result["archived"] is True
    assert (target / "marker.txt").read_text(encoding="utf-8") == "keep-me"
    assert not bot.directory.exists()
    with pytest.raises(KeyError):
        registry.get_bot(bot_id)


def test_recover_committed_archive_preserves_unisolated_files(tmp_path: Path) -> None:
    bot_id = "b" * 32
    registry, workspace, bot = _owned_bot(tmp_path, bot_id)
    replacement = bot.directory / "new.txt"
    replacement.write_text("new instance", encoding="utf-8")
    archive = workspace.host_directory / "archives" / bot.bot_id
    instance = archive / "instance"
    instance.mkdir(parents=True)
    (instance / "marker.txt").write_text("archived", encoding="utf-8")
    (archive / "record.json").write_text("{}", encoding="utf-8")

    recover_archives(workspace)

    assert replacement.read_text(encoding="utf-8") == "new instance"
    assert (instance / "marker.txt").read_text(encoding="utf-8") == "archived"
    with pytest.raises(KeyError):
        registry.get_bot(bot_id)


def test_replace_file_copies_when_replace_raises_exdev(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from src.host.transfer_storage import _replace_file

    source = tmp_path / "source" / "payload.txt"
    target = tmp_path / "target" / "payload.txt"
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_text("hello", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    real_replace = os.replace

    def replace(src, dst):
        if Path(src).parent.resolve() != Path(dst).parent.resolve():
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)

    _replace_file(source, target)

    assert target.read_text(encoding="utf-8") == "hello"
    assert not source.exists()
    assert [path.name for path in target.parent.iterdir()] == ["payload.txt"]
