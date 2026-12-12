from fastapi import FastAPI
from functools import partial
from httpx import ASGITransport, AsyncClient
from pathlib import Path
from typing import Tuple
from unittest.mock import AsyncMock, Mock

import json
import pytest
import zipfile

from src.common.process_lease import ProcessLease, instance_lock_path
from src.host import transfer_storage
from src.host.config import HostConfig, save_host_config
from src.host.layout import Workspace, import_journal_path, open_workspace
from src.host.maintenance import HostMaintenance
from src.host.person_migration import register_person_migration
from src.host.registry import BotRecord, Registry
from src.host.supervisor import BotSupervisor
from src.host.transfer_service import TransferService


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[HostMaintenance, BotRecord, TransferService, AsyncMock]:
    save_host_config(tmp_path, HostConfig())
    registry = Registry(tmp_path)
    registry.create()
    bot = registry.add_bot("bot", tmp_path / "bot", owned=False, initialization="initialized")
    (bot.directory / "config").mkdir(parents=True)
    for filename in ("bot_config.toml", "model_config.toml"):
        (bot.directory / "config" / filename).write_text("[inner]\n", encoding="utf-8")
    (bot.directory / "data").mkdir()
    for name in ("a", "b"):
        (bot.directory / "data" / name).write_bytes(b"original")
    workspace = Workspace(tmp_path, registry, HostConfig())
    supervisor = BotSupervisor(workspace, public_base_url="http://localhost")
    maintenance = HostMaintenance(supervisor)
    spawn = AsyncMock()
    monkeypatch.setattr(supervisor, "_spawn", spawn)
    monkeypatch.setattr("src.host.maintenance._analyze_bot", Mock(return_value=[]))
    service = TransferService(
        bot.directory, workspace.host_directory / "transfers", "test",
        run_operation=partial(maintenance.transfer_data, bot.bot_id),
    )
    service.apply_import = partial(transfer_storage.import_archive, bot, workspace.host_directory, service)
    return maintenance, bot, service, spawn


async def _import(service: TransferService, names: Tuple[str, ...]) -> str:
    job = service._new_job("import")
    archive = service._TRANSFER_TEMP_DIR / f"{job.job_id}-upload.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("manifest.json", json.dumps({"format": "maibot-data-archive", "format_version": 1}))
        for name in names:
            output.writestr(f"data/{name}", b"imported")
    await service._execute(service._run_import_job, job.job_id, archive, {"data"})
    return job.status


@pytest.mark.asyncio
async def test_export_error_propagates_after_resuming_bot(host) -> None:
    maintenance, bot, _, spawn = host
    operation = Mock(side_effect=OSError("write failed"))
    with pytest.raises(OSError, match="write failed"):
        await maintenance.transfer_data(bot.bot_id, operation)
    operation.assert_called_once_with()
    spawn.assert_awaited_once()


@pytest.mark.asyncio
async def test_successful_import_rollback_resumes_bot(host, monkeypatch: pytest.MonkeyPatch) -> None:
    _, bot, service, spawn = host
    replace = transfer_storage._replace_file

    def fail_commit(source: Path, target: Path) -> None:
        if source.parent.name == "prepared" and source.name == "1":
            raise PermissionError("commit interrupted")
        replace(source, target)

    monkeypatch.setattr(transfer_storage, "_replace_file", fail_commit)
    assert await _import(service, ("a", "b")) == "failed"
    assert all((bot.directory / "data" / name).read_bytes() == b"original" for name in ("a", "b"))
    assert not import_journal_path(bot).exists()
    spawn.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_rollback_blocks_use_until_import_retry(host, monkeypatch: pytest.MonkeyPatch) -> None:
    maintenance, bot, service, spawn = host
    supervisor = maintenance.supervisor
    replace = transfer_storage._replace_file

    def locked(source: Path, target: Path) -> None:
        # 第二项在提交、回滚时均无法替换，第一项已经写入。
        if source.name == "1":
            raise PermissionError("file locked")
        replace(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(transfer_storage, "_replace_file", locked)
        assert await _import(service, ("a", "b")) == "failed"
    journal = import_journal_path(bot)
    assert journal.is_file()
    assert sorted(path.read_bytes() for path in (bot.directory / "data").iterdir()) == [b"imported", b"original"]
    for command in (supervisor.start, supervisor.restart):
        with pytest.raises(RuntimeError, match="未完成的数据导入"):
            await command(bot.bot_id)
    for action in ("archive", "clone"):
        with pytest.raises(RuntimeError, match="未完成的数据导入"):
            await supervisor.manage(bot.bot_id, action, "clone")
    operation = Mock()
    with pytest.raises(RuntimeError, match="未完成的数据导入"):
        await maintenance.transfer_data(bot.bot_id, operation)
    operation.assert_not_called()
    assert (await maintenance.analyze_plugin_dependencies())["bots"] == []
    assert await supervisor.start_desired() == []
    spawn.assert_not_awaited()

    assert await _import(service, ("c",)) == "completed"
    assert not journal.exists()
    assert [(bot.directory / "data" / name).read_bytes() for name in ("a", "b", "c")] == [
        b"original", b"original", b"imported",
    ]
    spawn.assert_awaited_once()


def test_workspace_recovers_only_with_both_leases(host) -> None:
    maintenance, bot, _, _ = host
    workspace = maintenance.supervisor.workspace
    journal = import_journal_path(bot)
    backup = journal.parent / "work" / "backup" / "0"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"backup")
    record = {"id": "work", "files": [{"name": "data/a", "existed": True}]}
    journal.write_text(json.dumps(record), encoding="utf-8")
    for path in (instance_lock_path(bot.directory), workspace.host_directory / "model-config.lock"):
        with ProcessLease(path), pytest.raises(RuntimeError, match="租约"):
            open_workspace(workspace.root)
        assert journal.is_file() and backup.is_file()
        assert (bot.directory / "data/a").read_bytes() == b"original"
    open_workspace(workspace.root)
    assert not journal.exists()
    assert (bot.directory / "data/a").read_bytes() == b"backup"


@pytest.mark.asyncio
async def test_pending_import_blocks_person_migration(host) -> None:
    maintenance, bot, _, _ = host
    journal = import_journal_path(bot)
    journal.parent.mkdir(parents=True)
    journal.write_text("{}", encoding="utf-8")
    app = FastAPI()
    register_person_migration(app, maintenance, lambda: None)
    url = f"/api/host/bots/{bot.bot_id}/proxy/api/webui/person-migrations/user-injection/execute"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(url, json={"preview_id": "a" * 32})
    assert response.status_code == 409, response.text
    assert "未完成的数据导入" in response.json()["detail"]
