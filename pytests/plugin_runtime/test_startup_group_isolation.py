from types import SimpleNamespace
from typing import Optional, cast
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from src.plugin_runtime import integration
from src.plugin_runtime.host.supervisor import PluginSupervisor
from src.plugin_runtime.integration import PluginRuntimeManager


def _group(name, *, error=None):
    return SimpleNamespace(
        group_name=name,
        start=AsyncMock(side_effect=error),
        stop=AsyncMock(),
        set_external_available_plugins=Mock(),
        set_blocked_plugin_reasons=Mock(),
        get_loaded_plugin_versions=lambda: {f"test.{name}": "1.0.0"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dependent_groups", [False, True])
@pytest.mark.parametrize("failed_group", ["builtin", "third_party"])
async def test_failed_group_does_not_stop_other_group(monkeypatch, dependent_groups, failed_group):
    manager = PluginRuntimeManager()
    groups = {
        name: _group(name, error=TimeoutError("startup timed out") if name == failed_group else None)
        for name in ("builtin", "third_party")
    }
    manager._builtin_supervisor = cast(Optional[PluginSupervisor], groups["builtin"])
    manager._third_party_supervisor = cast(Optional[PluginSupervisor], groups["third_party"])
    monkeypatch.setattr(manager, "_build_group_start_order", lambda *args, **kwargs: ["builtin", "third_party"])
    monkeypatch.setattr(manager, "_get_group_dependency_flags", lambda *args, **kwargs: (False, dependent_groups))

    started = await manager._start_supervisors([], [])
    healthy_name = "third_party" if failed_group == "builtin" else "builtin"
    assert started == [groups[healthy_name]]
    groups[healthy_name].stop.assert_not_awaited()
    groups[healthy_name].start.assert_awaited_once()
    if dependent_groups:
        # 不把失败分组曾注册的插件当成已经可用的跨组依赖。
        expected_versions = {"test.builtin": "1.0.0"} if failed_group == "third_party" else {}
        groups["third_party"].set_external_available_plugins.assert_called_once_with(expected_versions)


@pytest.mark.asyncio
async def test_all_failed_groups_do_not_report_runtime_started(monkeypatch):
    manager = PluginRuntimeManager()
    manager._builtin_supervisor = cast(Optional[PluginSupervisor], _group("builtin", error=TimeoutError()))
    manager._third_party_supervisor = cast(Optional[PluginSupervisor], _group("third_party", error=RuntimeError()))
    monkeypatch.setattr(manager, "_build_group_start_order", lambda *args, **kwargs: ["builtin", "third_party"])
    monkeypatch.setattr(manager, "_get_group_dependency_flags", lambda *args, **kwargs: (False, False))
    with pytest.raises(RuntimeError, match="所有插件运行时分组均启动失败"):
        await manager._start_supervisors([], [])


@pytest.mark.asyncio
async def test_cancelled_group_start_cleans_all_groups(monkeypatch):
    manager = PluginRuntimeManager()
    entered = asyncio.Event()

    async def wait_for_ready():
        entered.set()
        await asyncio.Event().wait()

    groups = [_group("builtin"), _group("third_party")]
    groups[0].start = wait_for_ready
    manager._builtin_supervisor = cast(Optional[PluginSupervisor], groups[0])
    manager._third_party_supervisor = cast(Optional[PluginSupervisor], groups[1])
    monkeypatch.setattr(manager, "_build_group_start_order", lambda *args, **kwargs: ["builtin", "third_party"])
    monkeypatch.setattr(manager, "_get_group_dependency_flags", lambda *args, **kwargs: (False, False))
    task = asyncio.create_task(manager._start_supervisors([], []))
    await asyncio.wait_for(entered.wait(), 1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for group in groups:
        group.stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("runner busy"), asyncio.CancelledError()])
async def test_shutdown_reports_failed_group_and_retries_it(monkeypatch, failure):
    manager = PluginRuntimeManager()
    manager._started = True
    builtin, third_party = _group("builtin"), _group("third_party")
    manager._builtin_supervisor = cast(PluginSupervisor, builtin)
    manager._third_party_supervisor = cast(PluginSupervisor, third_party)
    builtin.stop.side_effect = [failure, None]
    platform_io = SimpleNamespace(clear_inbound_dispatcher=Mock(), stop=AsyncMock())
    monkeypatch.setattr(integration, "get_platform_io_manager", lambda: platform_io)
    with pytest.raises(ExceptionGroup, match="builtin") as caught:
        await manager.stop()
    if isinstance(failure, asyncio.CancelledError):
        assert isinstance(caught.value.exceptions[0].__cause__, asyncio.CancelledError)
    else:
        assert caught.value.exceptions[0] is failure
    assert not manager.is_running
    assert manager.supervisors == [builtin]
    third_party.stop.assert_awaited_once()
    platform_io.stop.assert_awaited_once()
    await manager.stop()
    assert not manager.supervisors
    assert builtin.stop.await_count == 2
    third_party.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_platform_stop_failure_reaches_host_and_is_retryable(monkeypatch):
    manager = PluginRuntimeManager()
    manager._started = True
    plugin = _group("builtin")
    manager._builtin_supervisor = cast(PluginSupervisor, plugin)
    platform_io = SimpleNamespace(clear_inbound_dispatcher=Mock(), stop=AsyncMock(side_effect=[OSError("I/O"), None]))
    monkeypatch.setattr(integration, "get_platform_io_manager", lambda: platform_io)
    with pytest.raises(OSError, match="I/O"):
        await manager.stop()
    assert not manager.is_running
    await manager.stop()
    assert platform_io.stop.await_count == 2
    plugin.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_during_installer_restart_never_spawns_a_new_group(monkeypatch):
    manager = PluginRuntimeManager()
    manager._started = True
    entered, release = asyncio.Event(), asyncio.Event()

    async def drain():
        entered.set()
        await release.wait()

    group = _group("builtin")
    group.stop.side_effect = drain
    manager._builtin_supervisor = cast(PluginSupervisor, group)
    platform_io = SimpleNamespace(clear_inbound_dispatcher=Mock(), stop=AsyncMock())
    monkeypatch.setattr(integration, "get_platform_io_manager", lambda: platform_io)
    monkeypatch.setattr(manager, "_resolve_runtime_plugin_dirs", lambda: ([], []))
    build = Mock()
    monkeypatch.setattr(manager, "_build_supervisors", build)
    monkeypatch.setattr(manager, "_start_supervisors", AsyncMock())
    monkeypatch.setattr(manager, "_refresh_plugin_config_watch_subscriptions", AsyncMock())

    async def install():
        assert not await manager._restart_supervisors("release_install")

    update = asyncio.create_task(manager.run_plugin_file_update(install))
    await asyncio.wait_for(entered.wait(), 1.0)
    shutdown = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(update, shutdown), 1.0)
    build.assert_not_called()
    group.stop.assert_awaited_once()
