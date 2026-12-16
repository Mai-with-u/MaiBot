from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.maintenance import HostMaintenance, _analyze_bot
from src.host.registry import Registry
from src.host.supervisor import BotSupervisor
from src.plugin_runtime.dependency_pipeline import PluginDependencyPipeline


def _dependency(package: str, installed: Optional[str], *, satisfied: bool = False) -> Dict[str, Any]:
    return {
        "requirement": f"{package}>=2", "package": package, "plugin_ids": [f"test.{package}"],
        "installed_version": installed, "satisfied": satisfied,
    }


@pytest.fixture
def host(tmp_path, monkeypatch):
    registry = Registry(tmp_path)
    registry.create()
    bots = {
        name: registry.add_bot(name, tmp_path / name, owned=False, initialization="initialized")
        for name in ("healthy", "missing", "other")
    }
    declarations: Dict[str, List[Dict[str, Any]]] = {
        "healthy": [_dependency("shared", "2", satisfied=True)],
        "missing": [_dependency("extension", None)],
        "other": [_dependency("other", "2", satisfied=True)],
    }

    def analyze(directory: Path, *, shared_catalog: Path) -> List[Dict[str, Any]]:
        return declarations[directory.name]

    monkeypatch.setattr("src.host.maintenance._analyze_bot", analyze)
    supervisor = BotSupervisor(Workspace(tmp_path, registry, HostConfig()), public_base_url="http://localhost")
    return HostMaintenance(supervisor), bots, declarations


@pytest.mark.asyncio
async def test_dependency_scan_skips_instance_being_archived(host):
    maintenance, bots, declarations = host
    workspace = maintenance.supervisor.workspace
    journal = workspace.host_directory / "archives" / bots["other"].bot_id / "record.json"
    journal.parent.mkdir(parents=True)
    journal.write_text("{}", encoding="utf-8")
    del declarations["other"]  # 归档中的目录不可再用作依赖分析子进程的工作目录。

    report = await maintenance.analyze_plugin_dependencies()
    assert {bot["name"] for bot in report["bots"]} == {"healthy", "missing"}


def test_dependency_scan_does_not_recreate_moved_instance_directory(tmp_path: Path) -> None:
    directory = tmp_path / "archived"
    with pytest.raises(OSError):
        _analyze_bot(directory)
    assert not directory.exists()


@pytest.mark.asyncio
async def test_conflict_does_not_block_unrelated_start_restart_or_batch(host, monkeypatch):
    maintenance, bots, declarations = host
    supervisor = maintenance.supervisor
    declarations["other"] = [_dependency("incompatible", "1")]
    healthy = bots["healthy"].bot_id
    missing = bots["missing"].bot_id
    other = bots["other"].bot_id

    async def spawn(runtime):
        runtime.status = "running"
        runtime.settled.set()

    monkeypatch.setattr(supervisor, "_spawn", spawn)
    assert (await supervisor.start(healthy))["status"] == "running"
    assert (await supervisor.restart(healthy))["status"] == "running"
    with pytest.raises(RuntimeError, match="test.incompatible"):
        await supervisor.start(other)
    with pytest.raises(RuntimeError, match="test.incompatible"):
        await maintenance.prepare_plugin_dependencies()

    for bot_id in (healthy, missing, other):
        supervisor.workspace.registry.set_desired_state(bot_id, "running")
    scan = AsyncMock(wraps=maintenance.analyze_plugin_dependencies)
    monkeypatch.setattr(maintenance, "analyze_plugin_dependencies", scan)
    failures = await supervisor.start_desired()
    scan.assert_awaited_once()
    assert len(failures) == 2
    assert (await supervisor.status(healthy))["status"] == "running"
    for bot_id in (missing, other):
        status = await supervisor.status(bot_id)
        assert status["status"] == "failed"
        assert "test.incompatible" in status["error"]


@pytest.mark.asyncio
async def test_missing_target_installs_with_all_instances_constraints(host, monkeypatch):
    maintenance, bots, declarations = host
    expected = {"shared>=2", "extension>=2", "other>=2"}
    resolve = AsyncMock(return_value=(True, ""))

    async def install(_, requirements):
        assert {item.requirement_text for item in requirements} == expected
        declarations["missing"] = [_dependency("extension", "2", satisfied=True)]
        return True, ""

    enter = AsyncMock()
    leave = Mock()
    monkeypatch.setattr(PluginDependencyPipeline, "resolve_requirements", resolve)
    monkeypatch.setattr(PluginDependencyPipeline, "install_requirements", install)
    monkeypatch.setattr(maintenance.supervisor, "enter_maintenance", enter)
    monkeypatch.setattr(maintenance.supervisor, "leave_maintenance", leave)
    assert await maintenance.prepare_start_dependencies([bots["healthy"].bot_id]) == {}
    resolve.assert_not_awaited()
    assert await maintenance.prepare_start_dependencies([bots["missing"].bot_id]) == {}
    resolve.assert_awaited_once()
    assert {item.requirement_text for item in resolve.await_args_list[0].args[0]} == expected
    enter.assert_awaited_once()
    leave.assert_called_once()


@pytest.mark.asyncio
async def test_failed_resolution_only_blocks_targets_needing_packages(host, monkeypatch):
    maintenance, bots, _ = host
    resolve = AsyncMock(return_value=(False, "transitive constraint failed"))
    enter = AsyncMock()
    monkeypatch.setattr(PluginDependencyPipeline, "resolve_requirements", resolve)
    monkeypatch.setattr(maintenance.supervisor, "enter_maintenance", enter)
    targets = [bot.bot_id for bot in bots.values()]
    for _ in range(2):
        errors = await maintenance.prepare_start_dependencies(targets)
        assert set(errors) == {bots["missing"].bot_id}
        assert "transitive constraint failed" in errors[bots["missing"].bot_id]
    assert await maintenance.prepare_start_dependencies([bots["healthy"].bot_id]) == {}
    resolve.assert_awaited_once()
    enter.assert_not_awaited()
    with pytest.raises(RuntimeError, match="transitive constraint failed"):
        await maintenance.install_plugin_dependencies()
    assert resolve.await_count == 2


@pytest.mark.asyncio
async def test_failure_after_entering_maintenance_is_propagated(host, monkeypatch):
    maintenance, bots, _ = host
    install = AsyncMock(return_value=(False, "installer failed"))
    monkeypatch.setattr(PluginDependencyPipeline, "resolve_requirements", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(PluginDependencyPipeline, "install_requirements", install)
    monkeypatch.setattr(maintenance.supervisor, "enter_maintenance", AsyncMock())
    monkeypatch.setattr(maintenance.supervisor, "leave_maintenance", Mock())
    targets = [bot.bot_id for bot in bots.values()]
    for _ in range(2):
        with pytest.raises(RuntimeError, match="installer failed"):
            await maintenance.prepare_start_dependencies(targets)
    assert await maintenance.prepare_start_dependencies([bots["healthy"].bot_id]) == {}
    with pytest.raises(RuntimeError, match="installer failed"):
        await maintenance.prepare_start_dependencies([bots["missing"].bot_id])
    install.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_desired_disables_nested_resume_and_serializes_concurrent_calls(host, monkeypatch):
    maintenance, bots, declarations = host
    supervisor = maintenance.supervisor
    declarations["missing"] = [_dependency("extension", None)]
    for bot in bots.values():
        supervisor.workspace.registry.set_desired_state(bot.bot_id, "running")

    async def install(_, requirements):
        declarations["missing"] = [_dependency("extension", "2", satisfied=True)]
        return True, ""

    monkeypatch.setattr(PluginDependencyPipeline, "resolve_requirements", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(PluginDependencyPipeline, "install_requirements", install)
    leave_calls = []
    original_leave = supervisor.leave_maintenance

    def spy_leave(*, exclude=None, resume=True):
        leave_calls.append(resume)
        return original_leave(exclude=exclude, resume=resume)

    monkeypatch.setattr(supervisor, "leave_maintenance", spy_leave)
    scan = AsyncMock(wraps=maintenance.analyze_plugin_dependencies)
    monkeypatch.setattr(maintenance, "analyze_plugin_dependencies", scan)

    started_order = []
    first_bot_started = asyncio.Event()
    release_first_bot = asyncio.Event()

    async def spawn(runtime):
        started_order.append(runtime.bot.bot_id)
        runtime.status = "running"
        if len(started_order) == 1:
            first_bot_started.set()
            await release_first_bot.wait()
        runtime.settled.set()

    monkeypatch.setattr(supervisor, "_spawn", spawn)

    first_task = asyncio.create_task(supervisor.start_desired())
    await first_bot_started.wait()
    second_task = asyncio.create_task(supervisor.start_desired())
    await asyncio.sleep(0.05)
    assert len(started_order) == 1
    release_first_bot.set()

    assert await first_task == []
    assert await second_task == []
    assert leave_calls == [False]
    assert supervisor._resume_task is None
    assert scan.await_count >= 1
