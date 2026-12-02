from pathlib import Path

import asyncio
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


def test_archive_holds_lease_during_copy_and_releases_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.common.process_lease import ProcessLease, instance_lock_path

    workspace, bot = _setup(tmp_path)
    original_rename = Path.rename
    original_copytree = shutil.copytree
    lease_held_during_copy = False

    def rename(self: Path, target):
        if self.resolve() == bot.directory.resolve():
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(target))
        return original_rename(self, target)

    def failing_copytree(src, dst, *args, **kwargs):
        nonlocal lease_held_during_copy
        try:
            with ProcessLease(instance_lock_path(bot.directory)):
                lease_held_during_copy = False
        except RuntimeError:
            lease_held_during_copy = True
        raise OSError(errno.EIO, "copy failed")

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(shutil, "copytree", failing_copytree)
    with pytest.raises(OSError):
        archive_bot(workspace, bot)
    import os
    if os.name != "nt":
        assert lease_held_during_copy
    # 异常退出后租约已释放，可以重新获取。
    with ProcessLease(instance_lock_path(bot.directory)):
        pass


@pytest.mark.asyncio
async def test_supervisor_blocks_start_when_archive_pending(tmp_path: Path) -> None:
    from src.host.supervisor import BotSupervisor

    workspace, bot = _setup(tmp_path)
    workspace.registry.set_desired_state(bot.bot_id, "running")
    archive = workspace.host_directory / "archives" / bot.bot_id
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "record.json").write_text("{}", encoding="utf-8")

    supervisor = BotSupervisor(workspace, public_base_url="http://127.0.0.1:0", command_factory=lambda _bot: ["python", "-V"])
    with pytest.raises(RuntimeError, match="未完成的归档"):
        await supervisor.start(bot.bot_id)
    with pytest.raises(RuntimeError, match="未完成的归档"):
        await supervisor.restart(bot.bot_id)
    assert await supervisor.start_desired() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["archive_pending", "stopped", "removed"])
async def test_start_desired_rechecks_state_after_acquiring_lock(tmp_path: Path, change: str) -> None:
    from src.host.supervisor import BotSupervisor

    workspace, bot = _setup(tmp_path)
    workspace.registry.set_desired_state(bot.bot_id, "running")
    supervisor = BotSupervisor(workspace, public_base_url="http://127.0.0.1:0")
    started = []

    async def spawn(runtime) -> None:
        started.append(runtime.bot.bot_id)
        runtime.status = "running"
        runtime.settled.set()

    supervisor._spawn = spawn
    runtime = await supervisor._runtime(bot.bot_id)
    async with runtime.lock:
        task = asyncio.create_task(supervisor.start_desired())
        # 等批量启动通过预检并停在实例锁上，再改变状态。
        async with asyncio.timeout(5):
            while not runtime.lock._waiters:
                await asyncio.sleep(0.01)
        if change == "archive_pending":
            archive = workspace.host_directory / "archives" / bot.bot_id
            archive.mkdir(parents=True)
            (archive / "instance.copied").touch()
        elif change == "stopped":
            workspace.registry.set_desired_state(bot.bot_id, "stopped")
        else:
            workspace.registry.remove_bot(bot.bot_id)

    assert await task == []
    assert started == []
