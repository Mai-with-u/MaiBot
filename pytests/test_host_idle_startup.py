from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from src.host.config import HostConfig
from src.host.console import HostConsole
from src.host.layout import Workspace
from src.host.registry import Registry
from src.host.supervisor import BotSupervisor


def test_stopped_bots_skip_dependency_preparation(tmp_path: Path, capsys) -> None:
    registry = Registry(tmp_path)
    registry.create()
    bot = registry.add_bot("Test Bot", tmp_path, owned=False, initialization="initialized")
    registry.set_desired_state(bot.bot_id, "stopped")
    workspace = Workspace(tmp_path, registry, HostConfig())

    async def run() -> None:
        supervisor = BotSupervisor(workspace, public_base_url="http://localhost:8001")
        prepare = AsyncMock(side_effect=AssertionError("停止状态不应准备依赖"))
        supervisor.prepare_dependencies = prepare
        assert await supervisor.start_desired() == []
        prepare.assert_not_awaited()
        assert (await supervisor.status(bot.bot_id))["status"] == "stopped"

    asyncio.run(run())
    assert registry.get_bot(bot.bot_id).desired_state == "stopped"
    output = capsys.readouterr().out
    assert "没有待自动启动的 Bot" in output
    assert f"uv run maibot host start --bot-id {bot.bot_id}" in output


def test_host_only_mode_does_not_resume_previously_running_bots(tmp_path: Path) -> None:
    registry = Registry(tmp_path)
    registry.create()
    first = registry.add_bot("First", tmp_path / "first", owned=False, initialization="initialized")
    second = registry.add_bot("Second", tmp_path / "second", owned=False, initialization="initialized")
    for bot in (first, second):
        registry.set_desired_state(bot.bot_id, "running")
    workspace = Workspace(tmp_path, registry, HostConfig())

    async def run() -> None:
        supervisor = BotSupervisor(workspace, public_base_url="http://localhost:8001", host_only=True)
        started = []

        async def spawn(runtime) -> None:
            started.append(runtime.bot.bot_id)
            runtime.status = "running"
            runtime.settled.set()

        supervisor._spawn = spawn
        assert await supervisor.start_desired() == []
        assert started == []
        assert (await supervisor.start(second.bot_id))["status"] == "running"
        assert await supervisor.start_desired() == []
        assert started == [second.bot_id, second.bot_id]
        assert (await supervisor.status(first.bot_id))["status"] == "stopped"
        assert (await supervisor.stop(second.bot_id))["status"] == "stopped"

    asyncio.run(run())
    assert registry.get_bot(first.bot_id).desired_state == "running"
    assert registry.get_bot(second.bot_id).desired_state == "stopped"


@pytest.mark.asyncio
async def test_host_console_select_default_is_event_driven_without_registry_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = Registry(tmp_path)
    registry.create()
    bot = registry.add_bot("Only", tmp_path / "only", owned=False, initialization="initialized")
    workspace = Workspace(tmp_path, registry, HostConfig())
    supervisor = BotSupervisor(workspace, public_base_url="http://localhost:8001", host_only=True)
    stopping = asyncio.Event()
    console = HostConsole(supervisor, stopping)
    session = SimpleNamespace(app=SimpleNamespace(invalidate=Mock()))

    list_calls = 0
    original_list = registry.list_bots

    def counting_list():
        nonlocal list_calls
        list_calls += 1
        return original_list()

    monkeypatch.setattr(registry, "list_bots", counting_list)
    enabled = [{"bot_id": bot.bot_id, "name": bot.name}]
    task = asyncio.create_task(console._select_default(enabled, session))  # type: ignore[arg-type]
    await asyncio.sleep(0.35)
    assert list_calls == 0
    assert console.bot_id is None

    runtime = await supervisor._runtime(bot.bot_id)
    runtime.status = "running"
    supervisor._notify_state_changed()
    await asyncio.wait_for(task, timeout=1)
    assert console.bot_id == bot.bot_id
    assert list_calls == 0
    session.app.invalidate.assert_called_once_with()
