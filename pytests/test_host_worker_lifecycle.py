from pathlib import Path
from typing import Tuple
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.common.runtime_context import RESTART_EXIT_CODE
from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.maintenance import HostMaintenance
from src.host.process import ManagedProcess
from src.host.registry import BotRecord, Registry
from src.host.supervisor import BotShutdownError, BotSupervisor, _Runtime


@pytest.fixture
def host(tmp_path: Path) -> Tuple[BotSupervisor, BotRecord]:
    registry = Registry(tmp_path)
    registry.create()
    bot = registry.add_bot("first", tmp_path / "first", owned=False, initialization="initialized")
    workspace = Workspace(tmp_path, registry, HostConfig())
    return BotSupervisor(workspace, public_base_url="http://localhost"), bot


def _process(code: int) -> Mock:
    process = Mock(spec=ManagedProcess, pid=123, forced=False, stop_error=None)
    process.wait.return_value = code
    process.stop.return_value = code
    return process


@pytest.mark.asyncio
async def test_worker_stopping_during_startup_releases_next_bot(host, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, bot = host
    registry = supervisor.workspace.registry
    second = registry.add_bot("next", supervisor.workspace.root / "next", owned=False, initialization="initialized")
    released = Mock()
    monkeypatch.setattr("src.host.supervisor.release_endpoint", released)
    first = await supervisor._runtime(bot.bot_id)
    first.status_path.parent.mkdir(parents=True)
    first.status_path.write_text('{"phase":"stopping","detail":"shutdown"}', encoding="utf-8")

    async def spawn(runtime: _Runtime) -> None:
        if runtime is first:
            runtime.process = _process(1)
            runtime.status = "starting"
            runtime.endpoint = "first-endpoint"
            runtime.watcher = asyncio.create_task(supervisor._watch(runtime, runtime.process))
        else:
            runtime.status = "running"
            runtime.settled.set()

    monkeypatch.setattr(supervisor, "_spawn", spawn)
    failures = await asyncio.wait_for(supervisor.start_desired(), timeout=3)
    assert len(failures) == 1 and "退出码 1" in failures[0]
    assert first.status == "failed" and first.settled.is_set()
    assert first.exit_code == 1 and first.process is None and first.endpoint is None
    released.assert_called_once_with("first-endpoint")
    assert (await supervisor.status(second.bot_id))["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [0, 1, RESTART_EXIT_CODE])
async def test_worker_stopping_phase_preserves_exit_policy(host, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    supervisor, bot = host
    runtime = await supervisor._runtime(bot.bot_id)
    runtime.status, runtime.ready, runtime.process = "stopping", True, _process(code)
    spawn, retry = AsyncMock(), Mock()
    monkeypatch.setattr(supervisor, "_spawn", spawn)
    monkeypatch.setattr(supervisor, "_schedule_restart", retry)
    await supervisor._watch(runtime, runtime.process)
    assert runtime.process is None and runtime.exit_code == code
    assert runtime.status == ("failed" if code == 1 else "exited")
    assert spawn.await_count == int(code == RESTART_EXIT_CODE)
    assert retry.call_count == int(code == 1)


@pytest.mark.asyncio
async def test_explicit_stop_and_watcher_release_process_once(host, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, bot = host
    runtime = await supervisor._runtime(bot.bot_id)
    runtime.process = _process(0)
    runtime.endpoint = "first-endpoint"
    released = Mock()
    monkeypatch.setattr("src.host.supervisor.release_endpoint", released)
    async with runtime.lock:
        watcher = asyncio.create_task(supervisor._watch(runtime, runtime.process))
        assert await supervisor._stop_locked(runtime)
    await watcher
    released.assert_called_once_with("first-endpoint")
    assert runtime.status == "stopped" and runtime.exit_code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1, -9, RESTART_EXIT_CODE])
async def test_nonzero_exit_fails_host_stop(host, code: int) -> None:
    supervisor, bot = host
    runtime = await supervisor._runtime(bot.bot_id)
    runtime.process = _process(code)
    with pytest.raises(BotShutdownError, match=f"退出码 {code}"):
        await supervisor.stop(bot.bot_id)
    assert runtime.status == "failed" and runtime.exit_code == code
    assert runtime.process is None and runtime.settled.is_set()
    assert supervisor.workspace.registry.get_bot(bot.bot_id).desired_state == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["archive", "restart", "transfer", "shutdown"])
async def test_failed_shutdown_aborts_operation(host, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    supervisor, bot = host
    runtime = await supervisor._runtime(bot.bot_id)
    runtime.process = _process(1)
    operation, spawn = Mock(), AsyncMock()
    monkeypatch.setattr(supervisor, "_spawn", spawn)
    with pytest.raises(RuntimeError, match="未能正常停止|退出码 1"):
        if action == "transfer":
            await HostMaintenance(supervisor).transfer_data(bot.bot_id, operation)
        elif action == "archive":
            await supervisor.manage(bot.bot_id, "archive")
        elif action == "restart":
            await supervisor.restart(bot.bot_id)
        else:
            await supervisor.shutdown()
    operation.assert_not_called()
    spawn.assert_not_awaited()
    assert supervisor.workspace.registry.get_bot(bot.bot_id) == bot
    assert runtime.status == "failed" and runtime.exit_code == 1


@pytest.mark.asyncio
async def test_cancelled_maintenance_only_resumes_cleanly_stopped_bots(host, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, bot = host
    registry = supervisor.workspace.registry
    other = registry.add_bot("other", supervisor.workspace.root / "other", owned=False, initialization="initialized")
    first, second = await supervisor._runtime(bot.bot_id), await supervisor._runtime(other.bot_id)
    first.process = _process(1)
    second.process = _process(0)

    async def spawn(runtime: _Runtime) -> None:
        runtime.status = "running"
        runtime.settled.set()

    monkeypatch.setattr(supervisor, "_spawn", spawn)
    with pytest.raises(RuntimeError, match="已取消维护.*退出码 1"):
        await supervisor.enter_maintenance()
    assert await supervisor._resume_task == []
    assert not supervisor._maintenance
    assert first.status == "failed" and second.status == "running"
