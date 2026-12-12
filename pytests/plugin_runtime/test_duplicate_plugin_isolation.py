from collections import Counter
from pathlib import Path
from threading import get_ident
from typing import List, Optional
from unittest.mock import AsyncMock

import asyncio
import json

import pytest

from src.plugin_runtime.integration import PluginRuntimeManager
from src.plugin_runtime.runner.manifest_validator import ManifestValidator, PluginManifest
from src.plugin_runtime.runner.plugin_loader import PluginLoader


def _write_plugin(
    root: Path,
    directory_name: str,
    plugin_id: str,
    dependencies: List[str] | None = None,
    *,
    plugin_type: str = "extension",
) -> Path:
    plugin_dir = root / directory_name
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text("def create_plugin():\n    return object()\n", encoding="utf-8")
    (plugin_dir / "_manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "version": "1.0.0",
                "name": directory_name,
                "description": directory_name,
                "author": {"name": "MaiBot", "url": "https://example.com"},
                "license": "GPL-v3.0-or-later",
                "urls": {"repository": "https://example.com/repo"},
                "host_application": {"min_version": "1.0.0", "max_version": "9.9.9"},
                "sdk": {"min_version": "2.0.0", "max_version": "9.9.9"},
                "dependencies": [
                    {"type": "plugin", "id": dependency_id, "version_spec": ">=1.0.0"}
                    for dependency_id in dependencies or []
                ],
                "capabilities": [],
                "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
                "id": plugin_id,
                "plugin_type": plugin_type,
            }
        ),
        encoding="utf-8",
    )
    return plugin_dir


@pytest.mark.asyncio
async def test_adapter_depends_on_extension_in_same_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    builtin = tmp_path / "builtin"
    plugins = tmp_path / "plugins"
    builtin.mkdir()
    plugins.mkdir()
    core = _write_plugin(builtin, "core", "test.core")
    adapter = _write_plugin(plugins, "adapter", "test.adapter", ["test.core", "test.extension"], plugin_type="adapter")
    extension = _write_plugin(plugins, "extension", "test.extension")
    manager = PluginRuntimeManager()
    manager._build_supervisors([builtin], [plugins])
    builtin_runner, extension_runner = manager.supervisors
    for runner in manager.supervisors:
        monkeypatch.setattr(runner, "start", AsyncMock())
    monkeypatch.setattr(extension_runner, "get_loaded_plugin_versions", lambda: {"test.extension": "1.0.0"})

    loop_thread = get_ident()
    reads = Counter()
    original_load = ManifestValidator.load_from_plugin_path

    def record_load(
        self: ManifestValidator,
        plugin_path: Path,
        require_entrypoint: bool = True,
    ) -> Optional[PluginManifest]:
        assert get_ident() != loop_thread
        reads[plugin_path] += 1
        return original_load(self, plugin_path, require_entrypoint=require_entrypoint)

    monkeypatch.setattr(ManifestValidator, "load_from_plugin_path", record_load)
    started = await manager._start_supervisors([builtin], [plugins])
    assert started == [extension_runner, builtin_runner]
    assert builtin_runner._external_available_plugins == {"test.extension": "1.0.0"}
    assert reads == Counter([core, adapter, extension])


@pytest.mark.asyncio
async def test_cross_group_cycle_excludes_disabled_and_blocked_plugins(tmp_path: Path) -> None:
    adapter = _write_plugin(tmp_path, "adapter", "test.adapter", ["test.extension"], plugin_type="adapter")
    _write_plugin(tmp_path, "extension", "test.extension", ["test.adapter"])
    manager = PluginRuntimeManager()
    with pytest.raises(RuntimeError, match="跨 Supervisor 循环依赖"):
        await manager._start_supervisors([], [tmp_path])
    for plugin_id in ("test.adapter", "test.extension"):
        assert await asyncio.to_thread(manager._get_group_dependency_flags, [], [tmp_path], {plugin_id}) == (
            False,
            False,
        )
    (adapter / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")
    assert await asyncio.to_thread(manager._get_group_dependency_flags, [], [tmp_path]) == (False, False)


def test_extension_depends_on_third_party_adapter(tmp_path: Path) -> None:
    _write_plugin(tmp_path, "adapter", "test.adapter", plugin_type="adapter")
    _write_plugin(tmp_path, "extension", "test.extension", ["test.adapter"])
    assert PluginRuntimeManager._get_group_dependency_flags([], [tmp_path]) == (False, True)


def test_adapter_local_dependency_does_not_create_cross_group_cycle(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    plugins = tmp_path / "plugins"
    builtin.mkdir()
    plugins.mkdir()
    _write_plugin(builtin, "core", "test.core", ["test.extension"])
    _write_plugin(plugins, "adapter", "test.adapter", ["test.core"], plugin_type="adapter")
    _write_plugin(plugins, "extension", "test.extension")
    assert PluginRuntimeManager._get_group_dependency_flags([builtin], [plugins]) == (True, False)


@pytest.mark.asyncio
async def test_duplicate_plugin_ids_are_isolated_without_blocking_unrelated_plugins(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugins"
    plugin_root.mkdir()
    first_duplicate = _write_plugin(plugin_root, "duplicate_a", "test.duplicate")
    second_duplicate = _write_plugin(plugin_root, "duplicate_b", "test.duplicate")
    _write_plugin(plugin_root, "dependent", "test.dependent", dependencies=["test.duplicate"])
    _write_plugin(plugin_root, "unrelated", "test.unrelated")

    manager = PluginRuntimeManager()
    await manager._sync_plugin_dependencies([plugin_root])

    statuses = manager.get_plugin_load_statuses()
    failure_reasons = manager.get_plugin_load_failure_reasons()
    assert statuses["test.duplicate"] == "failed"
    assert "插件 ID 重复" in failure_reasons["test.duplicate"]
    assert str(first_duplicate) in failure_reasons["test.duplicate"]
    assert str(second_duplicate) in failure_reasons["test.duplicate"]

    loader = PluginLoader(plugin_type_filter="not_adapter")
    loader.set_blocked_plugin_reasons(failure_reasons)
    candidates, duplicate_candidates = loader.discover_candidates([str(plugin_root)])
    load_order, failed_dependencies = loader.resolve_dependencies(candidates)

    assert duplicate_candidates == {}
    assert set(load_order) == {"test.unrelated"}
    assert failed_dependencies["test.dependent"] == "依赖未满足: test.duplicate (未找到依赖插件)"
    assert loader.failed_plugins["test.duplicate"] == failure_reasons["test.duplicate"]


def test_startup_cleanup_removes_empty_plugin_directories_only(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugins"
    plugin_root.mkdir()
    empty_plugin_dir = plugin_root / "empty_plugin"
    empty_plugin_dir.mkdir()
    normal_plugin_dir = _write_plugin(plugin_root, "normal_plugin", "test.normal")

    removed_paths = PluginRuntimeManager._cleanup_plugin_load_residue_dirs([plugin_root])

    assert removed_paths == [empty_plugin_dir]
    assert not empty_plugin_dir.exists()
    assert normal_plugin_dir.is_dir()


@pytest.mark.asyncio
async def test_retired_desktop_pet_is_blocked_without_deleting_sources(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugins"
    plugin_root.mkdir()
    old_pet = _write_plugin(plugin_root, "desktop_pet", "sengokucola.desktop-pet")
    _write_plugin(plugin_root, "other", "test.other")
    manager = PluginRuntimeManager()
    await manager._sync_plugin_dependencies([plugin_root])
    reasons = manager.get_plugin_load_failure_reasons()
    assert "desktop_pet.enabled" in reasons["sengokucola.desktop-pet"]
    assert "test.other" not in reasons
    loader = PluginLoader(plugin_type_filter="not_adapter")
    loader.set_blocked_plugin_reasons(reasons)
    candidates, _ = loader.discover_candidates([str(plugin_root)])
    load_order, _ = loader.resolve_dependencies(candidates)
    assert set(load_order) == {"test.other"}
    assert (old_pet / "plugin.py").is_file()
