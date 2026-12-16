from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Tuple
from unittest.mock import AsyncMock, Mock

import asyncio
import subprocess
import sys

import pytest

from src.common.runtime_context import RESTART_EXIT_CODE
from src.host import control as host_control
from src.host.config import HostConfig, save_host_config
from src.host.layout import Workspace
from src.host.maintenance import HostMaintenance
from src.host.process import ManagedProcess
from src.host.proxy import BotProxy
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


@pytest.mark.asyncio
async def test_managed_process_request_stop_skips_closed_tree_without_value_error() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    managed = ManagedProcess(process, None)
    try:
        assert process.stdin is not None
        process.stdin.close()
        managed._cleanup_tree()
        managed._request_stop()
        assert await asyncio.wait_for(managed.wait(), timeout=5) is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.asyncio
async def test_relay_console_flushes_over_64kb_and_handles_missing_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "worker.log"
    payload = ("A" * 70_000) + "\n" + ("B" * 30_000) + "\n"
    log_path.write_bytes(payload.encode("utf-8"))
    captured = StringIO()
    monkeypatch.setattr(sys, "stdout", captured)

    fake_proc = SimpleNamespace(returncode=None, pid=999, poll=lambda: fake_proc.returncode)
    managed = object.__new__(ManagedProcess)
    managed._process = fake_proc  # type: ignore[assignment]

    async def stop_later() -> None:
        await asyncio.sleep(0.15)
        fake_proc.returncode = 0

    stopper = asyncio.create_task(stop_later())
    await asyncio.wait_for(managed._relay_console(log_path, 0, "[b] "), timeout=3)
    await stopper
    output = captured.getvalue()
    assert output.count("[b] ") == 2
    assert "A" * 70_000 in output
    assert "B" * 30_000 in output

    missing_proc = SimpleNamespace(returncode=0, pid=1000, poll=lambda: 0)
    missing_managed = object.__new__(ManagedProcess)
    missing_managed._process = missing_proc  # type: ignore[assignment]
    await asyncio.wait_for(missing_managed._relay_console(tmp_path / "missing.log", 0, "[m] "), timeout=2)


@pytest.mark.asyncio
async def test_supervisor_releases_proxy_sessions_on_stop_crash_and_archive(host, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, bot = host
    proxy = BotProxy(supervisor, sessions=None)
    supervisor.add_endpoint_release_listener(proxy.close_bot)
    fake_session = SimpleNamespace(closed=False, close=AsyncMock())
    proxy._clients[(bot.bot_id, "ep-1")] = fake_session  # type: ignore[assignment]

    runtime = await supervisor._runtime(bot.bot_id)
    runtime.process = _process(0)
    runtime.endpoint = "ep-1"
    monkeypatch.setattr("src.host.supervisor.release_endpoint", Mock())
    await supervisor.stop(bot.bot_id)
    fake_session.close.assert_awaited_once_with()
    assert not proxy._clients

    fake_session_2 = SimpleNamespace(closed=False, close=AsyncMock())
    proxy._clients[(bot.bot_id, "ep-2")] = fake_session_2  # type: ignore[assignment]
    runtime.process = _process(1)
    runtime.endpoint = "ep-2"
    runtime.status = "running"
    await supervisor._watch(runtime, runtime.process)
    fake_session_2.close.assert_awaited_once_with()

    fake_session_3 = SimpleNamespace(closed=False, close=AsyncMock())
    proxy._clients[(bot.bot_id, "ep-3")] = fake_session_3  # type: ignore[assignment]
    monkeypatch.setattr("src.host.bot_operations.archive_bot", lambda *_args: {"archived": True})
    await supervisor.manage(bot.bot_id, "archive")
    fake_session_3.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_run_host_begins_closing_before_maintenance_finish_and_awaits_starter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_host_config(tmp_path, HostConfig(webui_enabled=False, anti_crawler_mode="false"))
    registry = Registry(tmp_path)
    registry.create()
    bot = registry.add_bot("starter-bot", tmp_path / "bot", owned=False, initialization="initialized")
    registry.set_desired_state(bot.bot_id, "running")
    workspace = Workspace(tmp_path, registry, HostConfig(webui_enabled=False, anti_crawler_mode="false"))

    starter_started = asyncio.Event()
    starter_cancelled_and_cleaned = False
    closing_seen_in_finish = None

    async def fake_start_desired(self, *, exclude=None):
        nonlocal starter_cancelled_and_cleaned
        starter_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            starter_cancelled_and_cleaned = True
            raise
        return []

    class FakeWebUI:
        def __init__(self, *_args, **_kwargs) -> None:
            self.management = False
            self.credentials = None
            self.task = None

        async def start(self) -> None:
            self.task = asyncio.create_task(asyncio.sleep(10))

        async def close(self) -> None:
            if self.task is not None and not self.task.done():
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)

    class FakeServer:
        async def start(self, _handler) -> None:
            return None

        async def stop(self) -> None:
            return None

    observed_controls = []
    original_init = host_control.HostControl.__init__

    def capture_control(self, supervisor) -> None:
        original_init(self, supervisor)
        observed_controls.append(self)

        async def fake_finish() -> None:
            nonlocal closing_seen_in_finish
            closing_seen_in_finish = supervisor._closing
            assert starter_cancelled_and_cleaned is True

        self.maintenance.finish = fake_finish  # type: ignore[method-assign]

    monkeypatch.setattr(BotSupervisor, "start_desired", fake_start_desired)
    monkeypatch.setattr(host_control, "HostWebUI", FakeWebUI)
    monkeypatch.setattr(host_control, "create_transport_server", lambda _ep: FakeServer())
    monkeypatch.setattr(host_control, "allocate_endpoint", lambda _name: "fake-endpoint")
    monkeypatch.setattr(host_control.HostControl, "__init__", capture_control)

    async def trigger_stop() -> None:
        await starter_started.wait()
        observed_controls[0].stopping.set()

    stop_trigger = asyncio.create_task(trigger_stop())
    assert await host_control.run_host(workspace, upgrade_confirmed=set(), host_only=False) is False
    await stop_trigger
    assert closing_seen_in_finish is True
    assert starter_cancelled_and_cleaned is True
