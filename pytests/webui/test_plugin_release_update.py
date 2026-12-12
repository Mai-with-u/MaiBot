from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from watchfiles import Change
import asyncio
import json
import os
import pytest
import shutil

from src.config.file_watcher import FileChange
from src.plugin_market.releases import PluginRelease, PluginReleaseEntry
from src.plugin_runtime import integration
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
from src.plugin_runtime.protocol.envelope import RegisterPluginPayload
from src.webui.routers.plugin import release_install, support


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "restart_reason"),
    [
        ("duplicate", None),
        ("forced_update", None),
        ("manual_edit", "file_watcher"),
        ("other_source", "file_watcher"),
        ("dependent", "file_watcher"),
        ("changed_dependencies", "file_watcher"),
        ("dependency_preparation", "file_watcher_blocklist_changed"),
        ("newly_missing_dependency", "file_watcher_blocklist_changed"),
        ("disabled", "file_watcher"),
        ("reload_failed", "file_watcher"),
        ("rolled_back", "file_watcher"),
    ],
)
async def test_managed_release_update_does_not_restart_supervisors(tmp_path, monkeypatch, scenario, restart_reason):
    plugin_id = "example.demo"
    target = tmp_path / "demo"
    target.mkdir()
    manifest = {
        "manifest_version": 2,
        "id": plugin_id,
        "version": "1.0.0",
        "name": "Demo",
        "description": "Managed release update test",
        "author": {"name": "Example", "url": "https://github.com/example"},
        "license": "MIT",
        "urls": {"repository": "https://github.com/example/demo"},
        "host_application": {"min_version": "1.0.0", "max_version": "9.99.99"},
        "sdk": {"min_version": "2.0.0", "max_version": "9.99.99"},
        "dependencies": [],
        "capabilities": [],
        "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    package_dependency = {"type": "python_package", "name": "missing-test-release-package", "version_spec": ">=1"}
    if scenario == "newly_missing_dependency":
        manifest["dependencies"] = [package_dependency]
    (target / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    source = target / "plugin.py"
    source.write_text("VALUE = 'old'\n", encoding="utf-8")
    removed_source = target / "removed.py"
    removed_source.touch()
    new_manifest = {**manifest, "version": "1.1.0"}
    core_root = tmp_path / "core"
    if scenario in {"changed_dependencies", "dependent", "other_source"}:
        other = (core_root if scenario == "dependent" else tmp_path) / "other"
        other.mkdir(parents=True)
        other_manifest = {**manifest, "id": "example.other"}
        (other / source.name).touch()
        if scenario == "dependent":
            other_manifest["dependencies"] = [{"type": "plugin", "id": plugin_id, "version_spec": ">=1"}]
        if scenario == "changed_dependencies":
            new_manifest["dependencies"] = [{"type": "plugin", "id": "example.other", "version_spec": ">=1"}]
        (other / "_manifest.json").write_text(json.dumps(other_manifest), encoding="utf-8")
    prepare_dependencies = AsyncMock()
    monkeypatch.setattr("src.plugin_runtime.dependency_pipeline.request_dependency_preparation", prepare_dependencies)
    if scenario == "dependency_preparation":
        new_manifest["dependencies"] = [package_dependency]
    if scenario == "disabled":
        (target / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")
    release = PluginRelease(version="1.1.0", tag="v1.1.0", commit="a" * 40, prerelease=False, manifest=new_manifest)
    entry = PluginReleaseEntry(
        id=plugin_id,
        manifest_id=plugin_id,
        mode="releases",
        versions=[release],
        repositoryUrl="https://github.com/example/demo",
    )
    monkeypatch.setattr(support, "get_plugins_dir", lambda: tmp_path)
    monkeypatch.setattr(release_install, "_git", lambda *args: release.commit)

    async def report_progress(*, progress, **kwargs):
        if scenario == "manual_edit" and progress == 98:
            previous = source.stat()
            source.write_text("VALUE = 'edit'\n", encoding="utf-8")
            os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))

    monkeypatch.setattr(release_install, "update_progress", report_progress)

    async def clone_repository(*, target_path, **kwargs):
        target_path.mkdir()
        (target_path / "_manifest.json").write_text(json.dumps(release.manifest), encoding="utf-8")
        (target_path / source.name).write_text("VALUE = 'new'\n", encoding="utf-8")
        return {"success": True}

    monkeypatch.setattr(
        release_install, "get_git_mirror_service", lambda: SimpleNamespace(clone_repository=clone_repository)
    )
    if scenario == "forced_update":

        def replace_existing_code(directory, candidate, backup):
            files = backup / "files"
            files.mkdir(parents=True)
            for name in ("_manifest.json", source.name, removed_source.name):
                shutil.copy2(directory / name, files / name)
            for name in ("_manifest.json", source.name):
                shutil.copy2(candidate / name, directory / name)
            removed_source.unlink()

        monkeypatch.setattr(release_install, "replace_existing_code", replace_existing_code)
    manager = integration.PluginRuntimeManager()
    manager._started = True
    supervisor = PluginRunnerSupervisor(plugin_dirs=[tmp_path])
    manager._third_party_supervisor = supervisor
    if scenario == "dependent":
        manager._builtin_supervisor = PluginRunnerSupervisor(plugin_dirs=[core_root], group_name="builtin")
    if scenario != "disabled":
        supervisor._registered_plugins[plugin_id] = RegisterPluginPayload(plugin_id=plugin_id)
    monkeypatch.setattr(integration, "get_plugin_runtime_manager", lambda: manager)
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_restart_supervisors", restart)

    if scenario == "rolled_back":
        rename = Path.rename

        def fail_swap(path, destination):
            if path.parent.name == ".update_tmp" and destination == target:
                raise OSError("candidate rename failed")
            return rename(path, destination)

        monkeypatch.setattr(Path, "rename", fail_swap)

    async def unload_plugins(plugin_ids, *, reason):
        assert plugin_ids == [plugin_id] and reason == "release_update"
        del supervisor._registered_plugins[plugin_id]
        return SimpleNamespace(success=True, unloaded_plugins=plugin_ids)

    async def reload_plugins(*, plugin_ids, reason, external_available_plugins):
        assert plugin_ids == [plugin_id] and reason == "release_update"
        expected_value = {"manual_edit": "edit", "rolled_back": "old"}.get(scenario, "new")
        assert source.read_text(encoding="utf-8") == f"VALUE = '{expected_value}'\n"
        assert manager._plugin_file_update_lock.locked()
        changes = [FileChange(Change.modified, source)]
        if scenario == "other_source":
            changes.append(FileChange(Change.modified, tmp_path / "other" / source.name))
        await manager._handle_plugin_source_changes(changes)
        # 让监听任务先尝试获取更新锁，再结束显式重载。
        await asyncio.sleep(0)
        restart.assert_not_awaited()
        if scenario == "reload_failed":
            return False
        supervisor._registered_plugins[plugin_id] = RegisterPluginPayload(plugin_id=plugin_id)
        supervisor._apply_plugin_reload_result(
            reloaded_plugins=[plugin_id],
            inactive_plugins=[],
            explicitly_disabled_plugins=[],
            failed_plugins={},
        )
        return True

    monkeypatch.setattr(supervisor, "unload_plugins", unload_plugins)
    monkeypatch.setattr(supervisor, "reload_plugins", reload_plugins)

    async def update():
        return await release_install.install_release(
            plugin_id,
            entry,
            release,
            updating=True,
            automatic=False,
            mirror_id=None,
            force=scenario == "forced_update",
            expected_commit=release.commit if scenario == "forced_update" else None,
        )

    if scenario == "rolled_back":
        with pytest.raises(OSError, match="candidate rename failed"):
            await update()
        assert source.read_text(encoding="utf-8") == "VALUE = 'old'\n"
    elif scenario == "reload_failed":
        with pytest.raises(HTTPException, match="重新加载失败"):
            await update()
    else:
        assert (await update())["success"]
    if scenario == "disabled":
        assert supervisor.get_loaded_plugin_ids() == []
        assert (target / "config.toml").read_text(encoding="utf-8") == "[plugin]\nenabled = false\n"
        await manager._handle_plugin_source_changes([FileChange(Change.modified, source)])
    assert manager._plugin_change_task is not None
    await manager._plugin_change_task
    if restart_reason is not None:
        restart.assert_awaited_once_with(restart_reason)
    else:
        # 另一个批次晚于更新事务到达，包含清单和已删除的源码。
        await manager._handle_plugin_source_changes(
            [
                FileChange(Change.modified, target / "_manifest.json"),
                FileChange(Change.deleted, removed_source),
            ]
        )
        assert manager._plugin_change_task is not None
        await manager._plugin_change_task
        assert restart.await_args_list == []
    assert prepare_dependencies.await_count == int(scenario in {"dependency_preparation", "newly_missing_dependency"})
