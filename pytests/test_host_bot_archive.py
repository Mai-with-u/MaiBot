from pathlib import Path
from typing import Tuple

import asyncio
import errno
import shutil

import pytest

from src.common.process_lease import ProcessLease, instance_lock_path
from src.host.bot_operations import archive_bot, recover_archives
from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.registry import BotRecord, Registry
from src.host.supervisor import BotSupervisor


def _setup(tmp_path: Path) -> Tuple[Workspace, BotRecord]:
    registry = Registry(tmp_path)
    registry.create()
    bot_id = "0123456789abcdef0123456789abcdef"
    directory = tmp_path / "bots" / bot_id
    (directory / "config").mkdir(parents=True)
    (directory / "config" / "bot_config.toml").write_text("name = 'x'\n", encoding="utf-8")
    bot = registry.add_bot("Archived", directory, owned=True, initialization="initialized", bot_id=bot_id)
    return Workspace(tmp_path, registry, HostConfig()), bot


@pytest.mark.parametrize("cross_device", [False, True])
def test_archive_moves_bot_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross_device: bool) -> None:
    workspace, bot = _setup(tmp_path)
    original_rename = Path.rename
    target = workspace.host_directory / "archives" / bot.bot_id / "instance"

    def rename(self: Path, destination: Path) -> Path:
        # bots/ 与 host/ 位于不同挂载点时，os.rename 返回 EXDEV。
        if cross_device and self.parent == bot.directory.parent and destination == target:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(destination))
        return original_rename(self, destination)

    monkeypatch.setattr(Path, "rename", rename)

    result = archive_bot(workspace, bot)

    assert result["directory"] == str(target)
    assert (target / "config" / "bot_config.toml").read_text(encoding="utf-8") == "name = 'x'\n"
    assert not bot.directory.exists()
    assert not target.with_name("instance.tmp").exists()
    assert all(item.bot_id != bot.bot_id for item in workspace.registry.list_bots())


def test_archive_keeps_other_rename_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, bot = _setup(tmp_path)
    original_rename = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if self.resolve() == bot.directory.resolve():
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename)

    with pytest.raises(PermissionError):
        archive_bot(workspace, bot)
    assert bot.directory.is_dir()
    assert any(item.bot_id == bot.bot_id for item in workspace.registry.list_bots())


def test_archive_refuses_preexisting_isolation_directory(tmp_path: Path) -> None:
    workspace, bot = _setup(tmp_path)
    isolated = bot.directory.with_name(f".archive-{bot.bot_id}")
    isolated.mkdir()
    (isolated / "existing").touch()

    with pytest.raises(FileExistsError, match="已被占用"):
        archive_bot(workspace, bot)

    assert (isolated / "existing").is_file()
    assert bot.directory.is_dir()
    assert not workspace.archive_pending(bot.bot_id)


def test_recover_committed_archive_after_registry_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, bot = _setup(tmp_path)

    def fail_remove(_bot_id: str) -> None:
        raise OSError("registry unavailable")

    with monkeypatch.context() as registry_failure:
        registry_failure.setattr(workspace.registry, "remove_bot", fail_remove)
        with pytest.raises(OSError, match="registry unavailable"):
            archive_bot(workspace, bot)
    bot.directory.mkdir()
    replacement = bot.directory / "new"
    replacement.touch()

    recover_archives(workspace)

    assert not workspace.registry.list_bots()
    assert replacement.is_file()


@pytest.mark.asyncio
async def test_archive_retry_finishes_after_source_removal_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, bot = _setup(tmp_path)
    (bot.directory / "data").mkdir()
    (bot.directory / "data" / "memory.db").write_text("full", encoding="utf-8")
    original_rename = Path.rename
    original_rmtree = shutil.rmtree
    isolated = bot.directory.with_name(f".archive-{bot.bot_id}")
    target = workspace.host_directory / "archives" / bot.bot_id / "instance"

    def rename(self: Path, destination: Path) -> Path:
        if self == isolated and destination == target:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(destination))
        return original_rename(self, destination)

    def failing_rmtree(path, *args, **kwargs):
        # 删除源目录时只删掉一部分文件就失败。
        if Path(path) == isolated:
            (isolated / "data" / "memory.db").unlink()
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(shutil, "rmtree", failing_rmtree)
    with pytest.raises(PermissionError):
        archive_bot(workspace, bot)
    # 启动恢复应保留可重试的登记，直到提交副本后的清理完成。
    recover_archives(workspace)
    assert any(item.bot_id == bot.bot_id for item in workspace.registry.list_bots())

    # 模拟另一个宿主在原位置建起目录并写入新数据。
    (bot.directory / "data").mkdir(parents=True)
    replacement_file = bot.directory / "data" / "memory.db"
    replacement_file.write_text("new instance", encoding="utf-8")
    # 归档副本已提交，宿主传输不能再向待清理的源目录写数据。
    supervisor = BotSupervisor(workspace, public_base_url="http://127.0.0.1:0")
    imported_file = bot.directory / "data" / "imported.txt"
    with pytest.raises(RuntimeError, match="未完成的归档"):
        await supervisor.run_file_operation(bot.bot_id, imported_file.write_text, "new")
    assert not imported_file.exists()

    monkeypatch.setattr(shutil, "rmtree", original_rmtree)
    result = await supervisor.manage(bot.bot_id, "archive")
    assert result["archived"]

    # 完整副本没有被残缺的源目录覆盖。
    assert (target / "data" / "memory.db").read_text(encoding="utf-8") == "full"
    assert replacement_file.read_text(encoding="utf-8") == "new instance"
    assert not isolated.exists()
    assert all(item.bot_id != bot.bot_id for item in workspace.registry.list_bots())


def test_archive_retry_after_interrupted_copy_uses_isolated_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, bot = _setup(tmp_path)
    original_rename = Path.rename
    isolated = bot.directory.with_name(f".archive-{bot.bot_id}")
    target = workspace.host_directory / "archives" / bot.bot_id / "instance"

    def rename(self: Path, destination: Path) -> Path:
        if self == isolated and destination == target:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), str(destination))
        return original_rename(self, destination)

    def failing_copytree(src: Path, dst: Path, *, symlinks: bool) -> None:
        assert src == isolated and not bot.directory.exists()
        dst.mkdir()
        (dst / "partial").touch()
        raise OSError(errno.EIO, "copy failed")

    monkeypatch.setattr(Path, "rename", rename)
    with monkeypatch.context() as copy_failure:
        copy_failure.setattr(shutil, "copytree", failing_copytree)
        with pytest.raises(OSError, match="copy failed"):
            archive_bot(workspace, bot)
    # 原目录的新租约不应影响隔离目录恢复归档。
    with ProcessLease(instance_lock_path(bot.directory)):
        archive_bot(workspace, bot)
        assert (target / "config" / "bot_config.toml").is_file()
        assert not (target / "partial").exists()
        assert not isolated.exists()


@pytest.mark.asyncio
async def test_supervisor_blocks_start_when_archive_pending(tmp_path: Path) -> None:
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
            (archive / "record.json").write_text("{}", encoding="utf-8")
        elif change == "stopped":
            workspace.registry.set_desired_state(bot.bot_id, "stopped")
        else:
            workspace.registry.remove_bot(bot.bot_id)

    assert await task == []
    assert started == []
