from pathlib import Path

import errno
import shutil

import pytest

from src.host.bot_operations import archive_bot
from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.registry import Registry


def _setup(tmp_path: Path):
    registry = Registry(tmp_path)
    registry.create()
    bot_id = "0123456789abcdef0123456789abcdef"
    directory = tmp_path / "bots" / bot_id
    (directory / "config").mkdir(parents=True)
    (directory / "config" / "bot_config.toml").write_text("name = 'x'\n", encoding="utf-8")
    bot = registry.add_bot("Archived", directory, owned=True, initialization="initialized", bot_id=bot_id)
    return Workspace(tmp_path, registry, HostConfig()), bot


def test_archive_moves_bot_directory_across_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, bot = _setup(tmp_path)
    original_rename = Path.rename

    def rename(self: Path, target):
        # bots/ 与 host/ 位于不同挂载点时，os.rename 返回 EXDEV。
        if self.resolve() == bot.directory.resolve():
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)

    result = archive_bot(workspace, bot)

    target = tmp_path / "host" / "archives" / bot.bot_id / "instance"
    assert result["directory"] == str(target)
    assert (target / "config" / "bot_config.toml").read_text(encoding="utf-8") == "name = 'x'\n"
    assert not bot.directory.exists()
    assert not target.with_name("instance.tmp").exists()
    assert all(item.bot_id != bot.bot_id for item in workspace.registry.list_bots())


def test_archive_keeps_other_rename_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, bot = _setup(tmp_path)
    original_rename = Path.rename

    def rename(self: Path, target):
        if self.resolve() == bot.directory.resolve():
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)

    with pytest.raises(PermissionError):
        archive_bot(workspace, bot)
    assert bot.directory.is_dir()
    assert any(item.bot_id == bot.bot_id for item in workspace.registry.list_bots())


def test_archive_retry_finishes_after_source_removal_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, bot = _setup(tmp_path)
    (bot.directory / "data").mkdir()
    (bot.directory / "data" / "memory.db").write_text("full", encoding="utf-8")
    original_rename = Path.rename
    original_rmtree = shutil.rmtree

    def rename(self: Path, target):
        if self.resolve() == bot.directory.resolve():
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))
        return original_rename(self, target)

    def failing_rmtree(path, *args, **kwargs):
        # 删除源目录时只删掉一部分文件就失败。
        if Path(path).resolve() == bot.directory.resolve():
            (bot.directory / "data" / "memory.db").unlink()
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(shutil, "rmtree", failing_rmtree)
    with pytest.raises(PermissionError):
        archive_bot(workspace, bot)
    assert any(item.bot_id == bot.bot_id for item in workspace.registry.list_bots())

    monkeypatch.setattr(shutil, "rmtree", original_rmtree)
    archive_bot(workspace, bot)

    target = tmp_path / "host" / "archives" / bot.bot_id / "instance"
    # 完整副本没有被残缺的源目录覆盖。
    assert (target / "data" / "memory.db").read_text(encoding="utf-8") == "full"
    assert not bot.directory.exists()
    assert not target.with_name("instance.copied").exists()
    assert all(item.bot_id != bot.bot_id for item in workspace.registry.list_bots())
