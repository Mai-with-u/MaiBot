"""受管插件文件更新后跳过重复全量 Supervisor 重启的回归测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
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
from src.plugin_runtime.runner.manifest_validator import PluginManifest
from src.webui.routers.plugin import release_install, support, zip_install


def _build_manifest(plugin_id: str, version: str = "1.0.0", **overrides: Any) -> Dict[str, Any]:
    manifest: Dict[str, Any] = {
        "manifest_version": 2,
        "id": plugin_id,
        "version": version,
        "name": f"Plugin {plugin_id}",
        "description": "Managed plugin reload dedup test",
        "author": {"name": "Example", "url": "https://github.com/example"},
        "license": "MIT",
        "urls": {"repository": "https://github.com/example/demo"},
        "host_application": {"min_version": "0.1.0", "max_version": "99.99.99"},
        "sdk": {"min_version": "0.1.0", "max_version": "99.99.99"},
        "dependencies": [],
        "capabilities": [],
        "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    manifest.update(overrides)
    return manifest


def _setup_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    plugin_id: str,
    loaded: bool = True,
    builtin_dir: Optional[Path] = None,
) -> tuple[integration.PluginRuntimeManager, PluginRunnerSupervisor, AsyncMock]:
    manager = integration.PluginRuntimeManager()
    manager._started = True
    supervisor = PluginRunnerSupervisor(plugin_dirs=[tmp_path])
    manager._third_party_supervisor = supervisor
    if builtin_dir is not None:
        manager._builtin_supervisor = PluginRunnerSupervisor(plugin_dirs=[builtin_dir], group_name="builtin")
    if loaded:
        supervisor._registered_plugins[plugin_id] = RegisterPluginPayload(plugin_id=plugin_id)
    restart = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_restart_supervisors", restart)
    monkeypatch.setattr(integration, "get_plugin_runtime_manager", lambda: manager)
    return manager, supervisor, restart


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "restart_reason"),
    [
        ("duplicate", None),
        ("forced_update", None),
        ("fresh_install", None),
        ("manual_edit_same_size_same_mtime", "file_watcher"),
        ("other_source", "file_watcher"),
        ("dependent", "file_watcher"),
        ("changed_dependencies", "file_watcher"),
        ("changed_plugin_type", "file_watcher"),
        ("changed_llm_providers", "file_watcher"),
        ("dependency_preparation", "file_watcher_blocklist_changed"),
        ("dependency_unblocked", "file_watcher_blocklist_changed"),
        ("disabled", "file_watcher"),
        ("reload_failed", "file_watcher"),
        ("rolled_back", "file_watcher"),
    ],
)
async def test_managed_release_update_dedup_and_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    restart_reason: Optional[str],
) -> None:
    plugin_id = "example.demo"
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()
    target = plugins_root / "demo"
    package_dependency = {"type": "python_package", "name": "missing-test-release-package", "version_spec": ">=1"}

    manifest = _build_manifest(plugin_id, version="1.0.0")
    if scenario == "dependency_unblocked":
        manifest["dependencies"] = [package_dependency]

    removed_source = target / "removed.py"
    source = target / "plugin.py"
    is_fresh = scenario == "fresh_install"
    if not is_fresh:
        target.mkdir()
        (target / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        source.write_text("VALUE = 'old'\n", encoding="utf-8")
        removed_source.touch()

    new_manifest = _build_manifest(plugin_id, version="1.1.0")
    core_root = tmp_path / "core"
    if scenario in {"changed_dependencies", "dependent", "other_source"}:
        other = (core_root if scenario == "dependent" else plugins_root) / "other"
        other.mkdir(parents=True)
        other_manifest = _build_manifest("example.other", version="1.0.0")
        (other / "plugin.py").touch()
        if scenario == "dependent":
            other_manifest["dependencies"] = [{"type": "plugin", "id": plugin_id, "version_spec": ">=1"}]
        if scenario == "changed_dependencies":
            new_manifest["dependencies"] = [{"type": "plugin", "id": "example.other", "version_spec": ">=1"}]
        (other / "_manifest.json").write_text(json.dumps(other_manifest), encoding="utf-8")

    if scenario == "changed_plugin_type":
        new_manifest["plugin_type"] = "adapter"
    if scenario == "changed_llm_providers":
        new_manifest["llm_providers"] = [{"client_type": "demo_llm"}]
    if scenario == "dependency_preparation":
        new_manifest["dependencies"] = [package_dependency]
    if scenario == "disabled":
        (target / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")

    prepare_dependencies = AsyncMock()
    monkeypatch.setattr("src.plugin_runtime.dependency_pipeline.request_dependency_preparation", prepare_dependencies)

    release = PluginRelease(version="1.1.0", tag="v1.1.0", commit="a" * 40, prerelease=False, manifest=new_manifest)
    entry = PluginReleaseEntry(
        id=plugin_id,
        manifest_id=plugin_id,
        mode="releases",
        versions=[release],
        repositoryUrl="https://github.com/example/demo",
    )
    monkeypatch.setattr(support, "get_plugins_dir", lambda: plugins_root)
    monkeypatch.setattr(release_install, "_git", lambda *args: release.commit)
    monkeypatch.setattr(release_install, "update_progress", AsyncMock())
    monkeypatch.setattr(release_install, "check_existing_code", lambda *args, **kwargs: None)

    async def fake_clone_repository(*, target_path: Path, **kwargs: Any) -> Dict[str, Any]:
        del kwargs
        target_path.mkdir(parents=True, exist_ok=True)
        (target_path / "_manifest.json").write_text(json.dumps(release.manifest), encoding="utf-8")
        (target_path / "plugin.py").write_text("VALUE = 'new'\n", encoding="utf-8")
        return {"success": True}

    monkeypatch.setattr(release_install, "clone_repository", fake_clone_repository)
    if scenario == "forced_update":

        def fake_replace_existing_code(directory: Path, candidate: Path, backup: Path) -> None:
            files = backup / "files"
            files.mkdir(parents=True)
            for name in ("_manifest.json", "plugin.py", "removed.py"):
                shutil.copy2(directory / name, files / name)
            for name in ("_manifest.json", "plugin.py"):
                shutil.copy2(candidate / name, directory / name)
            removed_source.unlink()

        monkeypatch.setattr(release_install, "replace_existing_code", fake_replace_existing_code)

    manager, supervisor, restart = _setup_manager(
        plugins_root,
        monkeypatch,
        plugin_id=plugin_id,
        loaded=scenario not in {"disabled", "fresh_install", "dependency_unblocked"},
        builtin_dir=core_root if scenario == "dependent" else None,
    )
    if scenario == "dependency_unblocked":
        manager._blocked_plugin_reasons[plugin_id] = "missing-test-release-package"
    manager._applied_plugin_configs[plugin_id] = {"plugin": {"enabled": True, "old": 1}}
    manager._applied_plugin_configs["example.unrelated"] = {"plugin": {"enabled": True}}

    if scenario == "rolled_back":
        rename = Path.rename

        def fail_swap(path: Path, destination: Path) -> Path:
            if path.parent.name == ".update_tmp" and destination == target:
                raise OSError("candidate rename failed")
            return rename(path, destination)

        monkeypatch.setattr(Path, "rename", fail_swap)

    async def fake_unload_plugins(plugin_ids: List[str], *, reason: str) -> Any:
        assert plugin_ids == [plugin_id] and reason == "release_update"
        supervisor._registered_plugins.pop(plugin_id, None)
        return SimpleNamespace(success=True, unloaded_plugins=plugin_ids, failed_plugins=[])

    async def fake_reload_plugins(
        *,
        plugin_ids: List[str],
        reason: str,
        external_available_plugins: Any,
    ) -> bool:
        del external_available_plugins
        expected_reason = "release_install" if is_fresh else "release_update"
        assert plugin_ids == [plugin_id] and reason == expected_reason
        expected_value = "old" if scenario == "rolled_back" else "new"
        assert source.read_text(encoding="utf-8") == f"VALUE = '{expected_value}'\n"
        assert manager._plugin_file_update_lock.locked()

        # 模拟更新锁持有期间文件监听已将变更入队。
        changes = [FileChange(Change.modified, source)]
        if scenario == "other_source":
            changes.append(FileChange(Change.modified, plugins_root / "other" / "plugin.py"))
        await manager._handle_plugin_source_changes(changes)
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

    monkeypatch.setattr(supervisor, "unload_plugins", fake_unload_plugins)
    monkeypatch.setattr(supervisor, "reload_plugins", fake_reload_plugins)

    async def run_update() -> Dict[str, Any]:
        return await release_install.install_release(
            plugin_id,
            entry,
            release,
            existing=None if is_fresh else target,
            plugin_paths=[target],
            updating=not is_fresh,
            automatic=False,
            force=scenario == "forced_update",
            expected_commit=release.commit if scenario == "forced_update" else None,
        )

    if scenario == "rolled_back":
        with pytest.raises(OSError, match="candidate rename failed"):
            await run_update()
        assert source.read_text(encoding="utf-8") == "VALUE = 'old'\n"
    elif scenario == "reload_failed":
        with pytest.raises(HTTPException, match="重新加载失败"):
            await run_update()
    else:
        assert (await run_update())["success"] is True

    if scenario in {"disabled", "dependency_unblocked"}:
        assert supervisor.get_loaded_plugin_ids() == []
        await manager._handle_plugin_source_changes([FileChange(Change.modified, source)])

    assert manager._plugin_change_task is not None
    await manager._plugin_change_task

    if scenario == "manual_edit_same_size_same_mtime":
        # 首波市场变更跳过后，人工写入等长内容且伪造同 mtime 仍应由哈希校验发现并重启。
        restart.assert_not_awaited()
        previous = source.stat()
        source.write_text("VALUE = 'bad'\n", encoding="utf-8")
        assert len("VALUE = 'bad'\n") == len("VALUE = 'new'\n")
        os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        await manager._handle_plugin_source_changes([FileChange(Change.modified, source)])
        assert manager._plugin_change_task is not None
        await manager._plugin_change_task

    if restart_reason is not None:
        restart.assert_awaited_once_with(restart_reason)
    else:
        assert plugin_id not in manager._applied_plugin_configs
        assert "example.unrelated" in manager._applied_plugin_configs
        # 延迟到达的同次清单变更与已删除文件通知同样跳过重复重启。
        await manager._handle_plugin_source_changes(
            [
                FileChange(Change.modified, target / "_manifest.json"),
                FileChange(Change.deleted, removed_source),
            ]
        )
        assert manager._plugin_change_task is not None
        await manager._plugin_change_task
        assert restart.await_args_list == []

    if scenario == "dependency_preparation":
        assert prepare_dependencies.await_count == 1
    else:
        assert prepare_dependencies.await_count == 0


@pytest.mark.asyncio
async def test_zip_update_skips_redundant_supervisor_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_id = "example.demo"
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()
    target = plugins_root / "example_demo"
    target.mkdir()
    (target / "_manifest.json").write_text(json.dumps(_build_manifest(plugin_id, version="1.0.0")), encoding="utf-8")
    (target / "plugin.py").write_text("VALUE = 'old'\n", encoding="utf-8")

    candidate = tmp_path / "candidate"
    candidate.mkdir()
    new_manifest_dict = _build_manifest(plugin_id, version="1.2.0")
    (candidate / "_manifest.json").write_text(json.dumps(new_manifest_dict), encoding="utf-8")
    (candidate / "plugin.py").write_text("VALUE = 'zip_new'\n", encoding="utf-8")
    new_manifest = PluginManifest.model_validate(new_manifest_dict)

    manager, supervisor, restart = _setup_manager(plugins_root, monkeypatch, plugin_id=plugin_id)
    monkeypatch.setattr(zip_install, "get_plugin_runtime_manager", lambda: manager)
    monkeypatch.setattr(zip_install, "get_plugin_candidate_paths", lambda _pid: [target, plugins_root / "example.demo"])
    monkeypatch.setattr(support, "get_plugins_dir", lambda: plugins_root)
    monkeypatch.setattr(manager._plugin_catalog, "refresh", AsyncMock())

    async def fake_unload_plugins(plugin_ids: List[str], *, reason: str) -> Any:
        assert plugin_ids == [plugin_id] and reason == "zip_update"
        supervisor._registered_plugins.pop(plugin_id, None)
        return SimpleNamespace(success=True, unloaded_plugins=plugin_ids, failed_plugins=[])

    async def fake_reload_plugins(
        *,
        plugin_ids: List[str],
        reason: str,
        external_available_plugins: Any,
    ) -> bool:
        del external_available_plugins
        assert plugin_ids == [plugin_id] and reason == "zip_update"
        assert (target / "plugin.py").read_text(encoding="utf-8") == "VALUE = 'zip_new'\n"
        await manager._handle_plugin_source_changes([FileChange(Change.modified, target / "plugin.py")])
        supervisor._registered_plugins[plugin_id] = RegisterPluginPayload(plugin_id=plugin_id)
        supervisor._apply_plugin_reload_result(
            reloaded_plugins=[plugin_id],
            inactive_plugins=[],
            explicitly_disabled_plugins=[],
            failed_plugins={},
        )
        return True

    monkeypatch.setattr(supervisor, "unload_plugins", fake_unload_plugins)
    monkeypatch.setattr(supervisor, "reload_plugins", fake_reload_plugins)

    result = await zip_install._commit_zip_archive(candidate, new_manifest, plugins_root, overwrite=True)
    assert result["success"] is True and result["updated"] is True
    assert manager._plugin_change_task is not None
    await manager._plugin_change_task
    restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_symlink_plugin_root_resolves_consistently_with_file_watcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_root = tmp_path / "real_plugins"
    real_root.mkdir()
    alias_root = tmp_path / "alias_plugins"
    try:
        alias_root.symlink_to(real_root, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"当前环境不支持创建目录符号链接: {exc}")

    plugin_id = "example.demo"
    alias_target = alias_root / "demo"
    real_target = real_root / "demo"
    real_target.mkdir()
    (real_target / "_manifest.json").write_text(json.dumps(_build_manifest(plugin_id)), encoding="utf-8")
    (real_target / "plugin.py").write_text("VALUE = 'old'\n", encoding="utf-8")

    manager, supervisor, restart = _setup_manager(alias_root, monkeypatch, plugin_id=plugin_id)

    async def fake_reload_plugins(
        *,
        plugin_ids: List[str],
        reason: str,
        external_available_plugins: Any,
    ) -> bool:
        del reason, external_available_plugins
        supervisor._registered_plugins[plugin_id] = RegisterPluginPayload(plugin_id=plugin_id)
        supervisor._apply_plugin_reload_result(
            reloaded_plugins=plugin_ids,
            inactive_plugins=[],
            explicitly_disabled_plugins=[],
            failed_plugins={},
        )
        return True

    monkeypatch.setattr(supervisor, "reload_plugins", fake_reload_plugins)

    async def update_operation() -> None:
        (alias_target / "plugin.py").write_text("VALUE = 'updated'\n", encoding="utf-8")
        assert await manager.reload_plugins_globally([plugin_id], reason="release_update")

    await manager.run_plugin_file_update(update_operation, plugin_paths=[alias_target])
    # FileWatcher 上报的路径已 resolve 到真实目录，仍应与未 resolve 的更新路径匹配。
    await manager._handle_plugin_source_changes([FileChange(Change.modified, real_target / "plugin.py")])
    assert manager._plugin_change_task is not None
    await manager._plugin_change_task
    restart.assert_not_awaited()
