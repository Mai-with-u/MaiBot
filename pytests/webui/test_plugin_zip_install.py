from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import asyncio
import json
import stat

import pytest

from src.plugin_runtime.runner.manifest_validator import ManifestValidator
from src.plugin_runtime.integration import PluginRuntimeManager
from src.webui.routers.plugin import support, zip_install


@pytest.fixture
def client(tmp_path, monkeypatch):
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setattr(support, "get_plugins_dir", lambda: root)
    monkeypatch.setattr(zip_install, "get_plugins_dir", lambda: root)
    manager = PluginRuntimeManager()
    manager._plugin_catalog._roots = {root: False}
    asyncio.run(manager._plugin_catalog.refresh())
    monkeypatch.setattr(zip_install, "get_plugin_runtime_manager", lambda: manager)
    monkeypatch.setattr(
        zip_install,
        "ManifestValidator",
        lambda **kwargs: ManifestValidator(
            host_version="1.3.0",
            sdk_version="2.8.1",
            **kwargs,
        ),
    )
    app = FastAPI()
    app.include_router(zip_install.router)
    return TestClient(app), root


def archive(prefix="", manifest_changes=None, extra=None, plugin_py=None):
    manifest = {
        "manifest_version": 2,
        "id": "example.demo",
        "version": "1.0.0",
        "name": "ZIP 插件",
        "description": "测试 ZIP 安装",
        "author": {"name": "作者", "url": "https://github.com/example"},
        "license": "MIT",
        "urls": {"repository": "https://github.com/example/demo"},
        "host_application": {"min_version": "1.0.0", "max_version": "9.99.99"},
        "sdk": {"min_version": "2.0.0", "max_version": "2.99.99"},
        "dependencies": [],
        "capabilities": [],
        "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    manifest.update(manifest_changes or {})
    buffer = BytesIO()
    with ZipFile(buffer, "w") as output:
        output.writestr(prefix + "_manifest.json", json.dumps(manifest))
        output.writestr(
            prefix + "plugin.py",
            "raise RuntimeError('安装时不应执行插件')" if plugin_py is None else plugin_py,
        )
        if extra is not None:
            if isinstance(extra, str) and "\\" in extra:
                # Windows 的 ZipInfo 构造器会自动替换反斜杠，手动保留以模拟外部 ZIP。
                raw_entry = ZipInfo(extra)
                raw_entry.filename = extra
                extra = raw_entry
            output.writestr(extra, "unsafe")
    return buffer.getvalue()


@pytest.mark.parametrize("prefix", ["", "demo-main/"])
def test_install_valid_archive_and_refuse_overwrite(client, prefix):
    api, root = client
    data = archive(prefix)
    response = api.post("/install-zip", files={"file": ("plugin.zip", data)})
    assert response.status_code == 200, response.text
    assert [entry.plugin_id for entry in zip_install.get_plugin_runtime_manager()._plugin_catalog.entries] == ["example.demo"]
    assert (root / "example_demo" / "plugin.py").is_file()
    original = (root / "example_demo" / "_manifest.json").read_bytes()
    assert api.post("/install-zip", files={"file": ("plugin.zip", data)}).status_code == 409
    assert (root / "example_demo" / "_manifest.json").read_bytes() == original
    assert sorted(path.name for path in root.iterdir()) == ["example_demo"]


@pytest.mark.parametrize("changes", [{"manifest_version": 1}, {"id": "../escape"}, {"sdk": {"min_version": "99.0.0"}}])
def test_invalid_manifest_leaves_plugins_untouched(client, changes):
    api, root = client
    response = api.post("/install-zip", files={"file": ("plugin.zip", archive(manifest_changes=changes))})
    assert response.status_code == 400
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    "extra",
    [
        "../escape",
        "/absolute",
        "C:/escape",
        "demo\\escape",
        "file:stream",
        "CON.txt",
        "_manifest.json",
        ".maibot-release.json",
    ],
)
def test_reject_unsafe_archive_entries(client, extra):
    api, root = client
    response = api.post("/install-zip", files={"file": ("plugin.zip", archive(extra=extra))})
    assert response.status_code == 400
    assert list(root.iterdir()) == []


def test_reject_links_corruption_and_size_limit(client, monkeypatch):
    api, root = client
    link = ZipInfo("link")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    for data in (archive(extra=link), b"not a zip"):
        assert api.post("/install-zip", files={"file": ("plugin.zip", data)}).status_code == 400
    monkeypatch.setattr(zip_install, "MAX_EXTRACTED_BYTES", 1)
    assert api.post("/install-zip", files={"file": ("plugin.zip", archive())}).status_code == 400
    monkeypatch.setattr(zip_install, "MAX_ZIP_BYTES", 1)
    assert api.post("/install-zip", files={"file": ("plugin.zip", archive())}).status_code == 413
    assert list(root.iterdir()) == []


def test_file_extension_rejected_before_install(client, monkeypatch):
    api, root = client
    assert api.post("/install-zip", files={"file": ("plugin.txt", archive())}).status_code == 400
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    "files",
    [
        {"plugin.py": ""},
        {"_manifest.json": "{}"},
        {"_manifest.json": "invalid JSON", "plugin.py": ""},
        {"a/_manifest.json": "{}", "b/_manifest.json": "{}"},
    ],
)
def test_reject_missing_entrypoint_manifest_or_multiple_plugins(client, files):
    api, root = client
    buffer = BytesIO()
    with ZipFile(buffer, "w") as output:
        for name, content in files.items():
            output.writestr(name, content)
    assert api.post("/install-zip", files={"file": ("plugin.zip", buffer.getvalue())}).status_code == 400
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("sdk", [
    {"min_version": "9.0.0", "max_version": "9.99.99"},
    {"min_version": "1.0.0", "max_version": "1.99.99"},
])
def test_offline_install_allows_sdk_range_mismatch(client, sdk):
    api, root = client
    response = api.post("/install-zip", files={"file": ("plugin.zip", archive(manifest_changes={"sdk": sdk}))})
    assert response.status_code == 200, response.text
    assert json.loads((root / "example_demo" / "_manifest.json").read_text(encoding="utf-8"))["sdk"] == sdk


def test_overwrite_false_still_rejects_installed_plugin(client):
    api, root = client
    installed = api.post("/install-zip", files={"file": ("plugin.zip", archive())})
    assert installed.status_code == 200, installed.text
    plugin_dir = root / "example_demo"
    (plugin_dir / "legacy.txt").write_text("keep me", encoding="utf-8")
    original_manifest = (plugin_dir / "_manifest.json").read_bytes()

    response = api.post(
        "/install-zip",
        files={"file": ("plugin.zip", archive(manifest_changes={"version": "2.0.0"}, plugin_py="updated = True\n"))},
        data={"overwrite": "false"},
    )

    assert response.status_code == 409, response.text
    assert (plugin_dir / "_manifest.json").read_bytes() == original_manifest
    assert (plugin_dir / "legacy.txt").read_text(encoding="utf-8") == "keep me"
    assert json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))["version"] == "1.0.0"


def test_overwrite_true_replaces_installed_plugin(client):
    api, root = client
    installed = api.post("/install-zip", files={"file": ("plugin.zip", archive())})
    assert installed.status_code == 200, installed.text
    plugin_dir = root / "example_demo"
    (plugin_dir / "legacy.txt").write_text("old residue", encoding="utf-8")
    updated_source = "updated = True\n"

    response = api.post(
        "/install-zip",
        files={
            "file": (
                "plugin.zip",
                archive(manifest_changes={"version": "2.0.0"}, plugin_py=updated_source),
            )
        },
        data={"overwrite": "true"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["updated"] is True
    assert body["plugin_id"] == "example.demo"
    assert Path(body["path"]).resolve() == plugin_dir.resolve()
    assert body["message"] == "ZIP 插件 更新成功，请重启麦麦使其生效"
    manifest = json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "2.0.0"
    assert (plugin_dir / "plugin.py").read_text(encoding="utf-8") == updated_source
    assert not (plugin_dir / "legacy.txt").exists()
    assert [path.name for path in root.iterdir() if path.name.startswith(".zip-")] == []


def test_overwrite_rename_failure_restores_original_plugin(client, monkeypatch):
    api, root = client
    installed = api.post("/install-zip", files={"file": ("plugin.zip", archive())})
    assert installed.status_code == 200, installed.text
    plugin_dir = root / "example_demo"
    (plugin_dir / "legacy.txt").write_text("keep me", encoding="utf-8")
    original_manifest = (plugin_dir / "_manifest.json").read_bytes()
    original_plugin = (plugin_dir / "plugin.py").read_bytes()
    original_rename = Path.rename

    def flaky_rename(self, target):
        destination = Path(target)
        if self.name.startswith(".zip-install-") and destination.resolve() == plugin_dir.resolve():
            raise OSError("simulated rename failure")
        return original_rename(self, destination)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    with pytest.raises(OSError, match="simulated rename failure"):
        api.post(
            "/install-zip",
            files={
                "file": (
                    "plugin.zip",
                    archive(manifest_changes={"version": "9.9.9"}, plugin_py="updated = True\n"),
                )
            },
            data={"overwrite": "true"},
        )

    assert plugin_dir.is_dir()
    assert (plugin_dir / "_manifest.json").read_bytes() == original_manifest
    assert (plugin_dir / "plugin.py").read_bytes() == original_plugin
    assert (plugin_dir / "legacy.txt").read_text(encoding="utf-8") == "keep me"
    assert [path.name for path in root.iterdir() if path.name.startswith(".zip-")] == []


def test_zip_overwrite_prepares_unlocked_then_stops_and_reloads_inside_file_update(client, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    api, root = client
    installed = api.post("/install-zip", files={"file": ("plugin.zip", archive())})
    assert installed.status_code == 200, installed.text
    plugin_dir = root / "example_demo"
    manager = zip_install.get_plugin_runtime_manager()

    events: list[str] = []
    original_prepare = zip_install._prepare_zip_archive

    def checked_prepare(file_obj, working_root):
        assert not manager._plugin_file_update_lock.locked()
        events.append("prepare:unlocked")
        return original_prepare(file_obj, working_root)

    class _FakeSupervisor:
        def get_loaded_plugin_ids(self):
            return {"example.demo"}

        async def unload_plugins(self, plugin_ids, *, reason):
            assert manager._plugin_file_update_lock.locked()
            events.append(f"unload:{','.join(plugin_ids)}:{reason}")
            return SimpleNamespace(success=True, unloaded_plugins=list(plugin_ids), failed_plugins=[])

    original_run_update = manager.run_plugin_file_update

    async def checked_run_update(operation, *, plugin_paths=()):
        paths = list(plugin_paths)
        assert plugin_dir.resolve() in {path.resolve() for path in paths}
        events.append("file_update")
        return await original_run_update(operation, plugin_paths=paths)

    async def fake_reload(plugin_ids, *, reason):
        assert manager._plugin_file_update_lock.locked()
        events.append(f"reload:{','.join(plugin_ids)}:{reason}")
        return True

    original_swap = zip_install._swap_zip_directory

    def checked_swap(candidate, target, existing_paths, plugins_root):
        assert manager._plugin_file_update_lock.locked()
        events.append("swap")
        return original_swap(candidate, target, existing_paths, plugins_root)

    monkeypatch.setattr(zip_install, "_prepare_zip_archive", checked_prepare)
    monkeypatch.setattr(zip_install, "_swap_zip_directory", checked_swap)
    monkeypatch.setattr(manager, "_third_party_supervisor", _FakeSupervisor())
    monkeypatch.setattr(manager, "run_plugin_file_update", checked_run_update)
    monkeypatch.setattr(manager, "reload_plugins_globally", AsyncMock(side_effect=fake_reload))

    response = api.post(
        "/install-zip",
        files={"file": ("plugin.zip", archive(manifest_changes={"version": "2.1.0"}, plugin_py="v = 2\n"))},
        data={"overwrite": "true"},
    )
    assert response.status_code == 200, response.text
    assert events == [
        "prepare:unlocked",
        "file_update",
        "unload:example.demo:zip_update",
        "swap",
        "reload:example.demo:zip_update",
    ]
    assert json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))["version"] == "2.1.0"


def _archive_with_files(prefix: str = "", manifest_changes=None, extra_files=None) -> bytes:
    manifest = {
        "manifest_version": 2,
        "id": "example.demo",
        "version": "2.0.0",
        "name": "ZIP 插件",
        "description": "测试 ZIP 保留配置",
        "author": {"name": "作者", "url": "https://github.com/example"},
        "license": "MIT",
        "urls": {"repository": "https://github.com/example/demo"},
        "host_application": {"min_version": "1.0.0", "max_version": "9.99.99"},
        "sdk": {"min_version": "2.0.0", "max_version": "2.99.99"},
        "dependencies": [],
        "capabilities": [],
        "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    manifest.update(manifest_changes or {})
    buffer = BytesIO()
    with ZipFile(buffer, "w") as output:
        output.writestr(prefix + "_manifest.json", json.dumps(manifest))
        output.writestr(prefix + "plugin.py", "updated = True\n")
        for rel_path, content in (extra_files or {}).items():
            output.writestr(prefix + rel_path, content)
    return buffer.getvalue()


def test_overwrite_true_preserves_user_config_backup_and_data(client):
    api, root = client
    installed = api.post("/install-zip", files={"file": ("plugin.zip", archive())})
    assert installed.status_code == 200, installed.text
    plugin_dir = root / "example_demo"
    (plugin_dir / "config.toml").write_text("custom = 1\n", encoding="utf-8")
    (plugin_dir / "config_back").mkdir()
    (plugin_dir / "config_back" / "old.toml").write_text("bak = 1\n", encoding="utf-8")
    (plugin_dir / "data" / "sub").mkdir(parents=True)
    (plugin_dir / "data" / "sub" / "state.json").write_text('{"ok": true}', encoding="utf-8")
    (plugin_dir / "legacy.txt").write_text("old code", encoding="utf-8")

    updated_zip = _archive_with_files(
        prefix="demo-v2/",
        manifest_changes={"version": "2.0.0"},
        extra_files={"config.toml": "default = 0\n"},
    )
    response = api.post(
        "/install-zip",
        files={"file": ("plugin.zip", updated_zip)},
        data={"overwrite": "true"},
    )

    assert response.status_code == 200, response.text
    assert json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (plugin_dir / "config.toml").read_text(encoding="utf-8") == "custom = 1\n"
    assert (plugin_dir / "config_back" / "old.toml").read_text(encoding="utf-8") == "bak = 1\n"
    assert (plugin_dir / "data" / "sub" / "state.json").read_text(encoding="utf-8") == '{"ok": true}'
    assert not (plugin_dir / "legacy.txt").exists()


def test_overwrite_rejects_symlink_config_and_data_collision(client, tmp_path):
    api, root = client
    installed = api.post("/install-zip", files={"file": ("plugin.zip", archive())})
    assert installed.status_code == 200, installed.text
    plugin_dir = root / "example_demo"

    outside = tmp_path / "secret.toml"
    outside.write_text("secret = true\n", encoding="utf-8")
    config_link = plugin_dir / "config.toml"
    try:
        config_link.symlink_to(outside)
    except OSError:
        pytest.skip("当前环境不允许创建符号链接")

    symlink_resp = api.post(
        "/install-zip",
        files={"file": ("plugin.zip", archive(manifest_changes={"version": "2.0.0"}))},
        data={"overwrite": "true"},
    )
    assert symlink_resp.status_code == 400
    assert json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))["version"] == "1.0.0"

    config_link.unlink()
    (plugin_dir / "data").mkdir()
    (plugin_dir / "data" / "user.txt").write_text("keep", encoding="utf-8")
    conflict_zip = _archive_with_files(extra_files={"data/default.txt": "repo data"})
    conflict_resp = api.post(
        "/install-zip",
        files={"file": ("plugin.zip", conflict_zip)},
        data={"overwrite": "true"},
    )
    assert conflict_resp.status_code == 409
    assert (plugin_dir / "data" / "user.txt").read_text(encoding="utf-8") == "keep"
