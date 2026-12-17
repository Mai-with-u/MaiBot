from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Generator, List, Optional, Tuple, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import json
import sys
import tomllib

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from src.plugin_runtime import integration as integration_module
from src.plugin_runtime.protocol.envelope import (
    Envelope,
    InspectPluginConfigPayload,
    InspectPluginConfigResultPayload,
    MessageType,
    UnloadPluginsResultPayload,
    ValidatePluginConfigPayload,
    ValidatePluginConfigResultPayload,
)
from src.plugin_runtime.runner.runner_main import PluginRunner
from src.webui.services import git_mirror_service as mirror_service_module
from src.webui.routers.plugin import config_routes as config_routes_module
from src.webui.routers.plugin import icon_routes as icon_routes_module
from src.webui.routers.plugin import management as management_module
from src.webui.routers.plugin import release_install as release_module
from src.webui.routers.plugin import support as support_module


@pytest.mark.parametrize("contents", [b"{invalid json", b"\xff", b"[]"])
def test_invalid_manifest_preserves_diagnostics(tmp_path: Path, monkeypatch, contents: bytes) -> None:
    manifest_path = tmp_path / "_manifest.json"
    manifest_path.write_bytes(contents)
    logger = Mock()
    monkeypatch.setattr(support_module, "logger", logger)

    assert support_module.load_manifest_json(manifest_path) is None
    logger.warning.assert_called_once()
    assert str(manifest_path) in logger.warning.call_args.args[0]
    if contents != b"[]":
        assert logger.warning.call_args.kwargs["exc_info"] is True


def test_manifest_loader_does_not_hide_unexpected_errors(tmp_path: Path, monkeypatch) -> None:
    manifest_path = tmp_path / "_manifest.json"
    manifest_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(support_module.json, "load", Mock(side_effect=RuntimeError("unexpected loader failure")))

    with pytest.raises(RuntimeError, match="unexpected loader failure"):
        support_module.load_manifest_json(manifest_path)


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    manager = integration_module.PluginRuntimeManager()
    monkeypatch.setattr(integration_module, "get_plugin_runtime_manager", lambda: manager)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)

    demo_dir = plugins_dir / "demo_plugin"
    demo_dir.mkdir()
    (demo_dir / "_manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "id": "test.demo",
                "name": "Demo Plugin",
                "version": "1.0.0",
                "description": "demo plugin",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(support_module, "get_plugins_dir", lambda: plugins_dir)

    manager._plugin_catalog._roots = {plugins_dir: False}
    asyncio.run(manager._plugin_catalog.refresh())

    app = FastAPI()
    app.include_router(management_module.router, prefix="/api/webui/plugins")
    app.include_router(icon_routes_module.router, prefix="/api/webui/plugins")
    return TestClient(app)


async def _catalog_entries():
    # 在测试中显式模拟文件变更已同步，运行状态仍由每个用例独立提供。
    catalog = integration_module.get_plugin_runtime_manager()._plugin_catalog
    await catalog.refresh()
    return catalog.entries


def test_installed_plugins_only_scan_plugins_dir_and_exclude_a_memorix(client: TestClient):
    response = client.get("/api/webui/plugins/installed")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True

    ids = [plugin["id"] for plugin in payload["plugins"]]
    assert ids == ["test.demo"]
    assert "a-dawn.a-memorix" not in ids
    assert all("/src/plugins/built_in/" not in plugin["path"] for plugin in payload["plugins"])


def test_installed_plugins_expose_actual_usage_seconds(client: TestClient, monkeypatch) -> None:
    async def snapshot():
        return {"statuses": {"test.demo": "success"}, "failure_reasons": {},
                "circuit_statuses": {}, "running": True, "usage_seconds": {"test.demo": 259_200.5},
                "plugins": await _catalog_entries()}

    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "get_plugin_state_snapshot", snapshot)
    response = client.get("/api/webui/plugins/installed")

    assert response.status_code == 200
    assert response.json()["plugins"][0]["usage_seconds"] == 259_200.5


def test_plugin_usage_is_available_after_corrupt_record_recovery(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(integration_module, "get_instance_root", lambda: tmp_path)
    usage_path = tmp_path / "data" / "plugin_runtime" / "plugin_usage.json"
    usage_path.parent.mkdir(parents=True)
    usage_path.write_bytes(bytes(968))
    asyncio.run(integration_module.get_plugin_runtime_manager()._start_plugin_usage_tracking())

    installed = client.get("/api/webui/plugins/installed")
    assert installed.status_code == 200
    plugin, = installed.json()["plugins"]
    assert plugin["id"] == "test.demo"
    assert plugin["usage_seconds"] == 0.0

    usage = client.get("/api/webui/plugins/usage")
    assert usage.status_code == 200
    assert usage.json() == {"usage_seconds": {}}


@pytest.mark.parametrize("status", ["timed_out", "failed"])
def test_installed_plugins_keep_startup_diagnostics_before_runtime_ready(client: TestClient, monkeypatch, status) -> None:
    reason = "加载仍在等待" if status == "timed_out" else "on_load failed: invalid endpoint"

    async def snapshot():
        return {"statuses": {"test.demo": status}, "failure_reasons": {"test.demo": reason},
                "circuit_statuses": {}, "running": False, "usage_seconds": {}, "plugins": await _catalog_entries()}

    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "get_plugin_state_snapshot", snapshot)
    plugin = client.get("/api/webui/plugins/installed").json()["plugins"][0]
    assert plugin["load_status"] == status
    assert plugin["load_error"] == reason
    assert not plugin["loaded"]


def test_plugin_usage_reads_runtime_without_scanning_directories(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(
        integration_module.get_plugin_runtime_manager(), "get_plugin_usage_seconds", lambda: {"test.demo": 123.5}
    )
    scan = Mock(side_effect=AssertionError("usage endpoint must not scan plugin directories"))
    monkeypatch.setattr(integration_module.get_plugin_runtime_manager()._plugin_catalog, "_read_entries", scan)

    response = client.get("/api/webui/plugins/usage")

    assert response.status_code == 200
    assert response.json() == {"usage_seconds": {"test.demo": 123.5}}
    scan.assert_not_called()


def test_installed_plugins_expose_duplicate_id_failure_reason(client: TestClient, monkeypatch) -> None:
    plugins_dir = support_module.get_plugins_dir()
    (plugins_dir / "demo_plugin" / "config.toml").write_text("[plugin]\nenabled = true\n", encoding="utf-8")
    duplicate_dir = plugins_dir / "demo_plugin_copy"
    duplicate_dir.mkdir()
    duplicate_manifest = json.loads((plugins_dir / "demo_plugin" / "_manifest.json").read_text(encoding="utf-8"))
    (duplicate_dir / "_manifest.json").write_text(json.dumps(duplicate_manifest), encoding="utf-8")
    failure_reason = (
        "插件 ID 重复，已阻止加载；冲突目录: "
        f"{plugins_dir / 'demo_plugin'}, {duplicate_dir}"
    )
    async def snapshot():
        return {"statuses": {"test.demo": "failed"}, "failure_reasons": {"test.demo": failure_reason},
                "circuit_statuses": {}, "running": True, "usage_seconds": {}, "plugins": await _catalog_entries()}
    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "get_plugin_state_snapshot", snapshot)
    response = client.get("/api/webui/plugins/installed")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["plugins"][0]["load_status"] == "failed"
    assert payload["plugins"][0]["load_error"] == failure_reason


@pytest.mark.parametrize(
    "operation, plugin_id", [("uninstall", "test.demo"), ("uninstall", "TEST.DEMO"), ("update", "test.demo")]
)
def test_duplicate_manifests_block_file_changes(client: TestClient, monkeypatch, operation: str, plugin_id: str) -> None:
    root = support_module.get_plugins_dir()
    original = root / "demo_plugin"
    duplicate = root / "another_copy"
    duplicate.mkdir()
    manifest = (original / "_manifest.json").read_bytes()
    (duplicate / "_manifest.json").write_bytes(manifest)
    monkeypatch.setattr(management_module, "clone_repository", AsyncMock(side_effect=AssertionError("重复插件不应下载")))
    monkeypatch.setattr(management_module, "fetch_repository_updates", AsyncMock(side_effect=AssertionError("重复插件不应下载")))
    monkeypatch.setattr(management_module, "apply_fetched_plugin_update", AsyncMock(side_effect=AssertionError("重复插件不应应用")))
    response = client.post(
        f"/api/webui/plugins/{operation}",
        json={"plugin_id": plugin_id, "repository_url": "https://github.com/test/demo"},
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "插件 ID 重复" in detail
    for path in (original, duplicate):
        assert path.name in detail
        assert (path / "_manifest.json").read_bytes() == manifest


def test_branch_install_rejects_custom_existing_directory_before_cleanup(client: TestClient, monkeypatch) -> None:
    root = support_module.get_plugins_dir()
    target, _ = support_module.get_plugin_candidate_paths("test.demo")
    target.mkdir()
    (target / "config.toml").write_text("value = 1\n", encoding="utf-8")
    scan = Mock(wraps=support_module.iter_plugin_directories)
    monkeypatch.setattr(support_module, "iter_plugin_directories", scan)
    monkeypatch.setattr(management_module, "clone_repository", AsyncMock(side_effect=AssertionError("已安装插件不应下载")))
    response = client.post(
        "/api/webui/plugins/install",
        json={"plugin_id": "test.demo", "repository_url": "https://github.com/test/demo"},
    )
    assert response.status_code == 409
    assert "已安装" in response.json()["detail"]
    assert (root / "demo_plugin" / "_manifest.json").is_file()
    assert (target / "config.toml").read_text(encoding="utf-8") == "value = 1\n"
    scan.assert_called_once_with()


@pytest.mark.parametrize("runtime_status, expected", [
    ("failed", "disabled"), ("offline", "disabled"),
    ("success", "success"), ("loading", "loading"), ("timed_out", "timed_out"), ("stopping", "stopping"),
])
def test_disabled_plugin_ignores_scan_failures_but_preserves_live_state(
    client: TestClient, monkeypatch, runtime_status: str, expected: str,
) -> None:
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    (plugin_path / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")

    async def snapshot():
        return {"statuses": {"test.demo": runtime_status},
                "failure_reasons": {"test.demo": "Host 版本不兼容"},
                "circuit_statuses": {}, "running": True, "usage_seconds": {}, "plugins": await _catalog_entries()}

    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "get_plugin_state_snapshot", snapshot)
    response = client.get("/api/webui/plugins/installed")
    assert response.status_code == 200
    plugin = response.json()["plugins"][0]
    assert plugin["enabled"] is False
    assert plugin["load_status"] == expected
    assert plugin["load_error"] == ("Host 版本不兼容" if expected == "timed_out" else "")


def test_installed_plugins_expose_offline_adapter_status(client: TestClient, monkeypatch) -> None:
    async def snapshot():
        return {"statuses": {"test.demo": "offline"}, "failure_reasons": {},
                "circuit_statuses": {}, "running": True, "usage_seconds": {}, "plugins": await _catalog_entries()}
    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "get_plugin_state_snapshot", snapshot)

    response = client.get("/api/webui/plugins/installed")

    assert response.status_code == 200
    plugin = response.json()["plugins"][0]
    assert plugin["load_status"] == "offline"
    assert plugin["load_error"] == ""


def test_toggle_plugin_applies_enabled_state_before_returning(client: TestClient, monkeypatch) -> None:
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    (plugin_path / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")
    waited_states: List[Tuple[str, bool]] = []

    # 缺包插件无法冷导入；切换开关必须先保存 enabled，再交给运行时安装依赖。
    inspect_config = AsyncMock(side_effect=AssertionError("toggle imported plugin before installing dependencies"))

    async def fake_apply_config(plugin_id: str, write_config) -> str:
        await write_config()
        waited_states.append((plugin_id, True))
        assert "enabled = true" in (plugin_path / "config.toml").read_text(encoding="utf-8")
        return "success"

    monkeypatch.setattr(config_routes_module, "_inspect_plugin_config_via_runtime", inspect_config)
    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "apply_plugin_config", fake_apply_config)

    app = FastAPI()
    app.include_router(config_routes_module.router, prefix="/api/webui/plugins")

    response = TestClient(app).post("/api/webui/plugins/config/test.demo/toggle")

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "enabled": True,
        "runtime_status": "success",
        "message": "插件已启用",
        "note": "状态更改已同步到插件运行时",
    }
    assert waited_states == [("test.demo", True)]
    inspect_config.assert_not_awaited()


def test_toggle_exposes_runtime_failure_instead_of_reporting_success(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(
        config_routes_module,
        "_inspect_plugin_config_via_runtime",
        AsyncMock(return_value=InspectPluginConfigResultPayload(success=True)),
    )

    async def fail(plugin_id, write_config):
        await write_config()
        raise RuntimeError("模拟插件加载失败")
    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "apply_plugin_config", fail)
    app = FastAPI()
    app.include_router(config_routes_module.router, prefix="/api/webui/plugins")
    response = TestClient(app).post("/api/webui/plugins/config/test.demo/toggle")
    assert response.status_code == 409
    assert "模拟插件加载失败" in response.json()["detail"]


_CONFIG_MODEL_PLUGIN_ID = "test.config_model"

# 真实 SDK 插件：[plugin] 节只声明 SDK 要求的 config_version，未声明 enabled（#2080）
_CONFIG_MODEL_PLUGIN_SOURCE = """
from maibot_sdk import Field, MaiBotPlugin, PluginConfigBase


class PluginSection(PluginConfigBase):
    config_version: str = Field(default="1.0.0")


class GreetingSection(PluginConfigBase):
    message: str = Field(default="hi")


class DemoConfig(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)
    greeting: GreetingSection = Field(default_factory=GreetingSection)


class DemoPlugin(MaiBotPlugin):
    config_model = DemoConfig

    async def on_load(self):
        pass

    async def on_unload(self):
        pass

    async def on_config_update(self, scope, config_data, version):
        pass


def create_plugin():
    return DemoPlugin()
"""


def _write_config_model_plugin_config(plugin_path: Path, *, enabled: bool) -> None:
    (plugin_path / "config.toml").write_text(
        "[plugin]\n"
        'config_version = "1.0.0"\n'
        f"enabled = {'true' if enabled else 'false'}\n"
        "\n"
        "[greeting]\n"
        'message = "hi"\n',
        encoding="utf-8",
    )


def _read_plugin_config(plugin_path: Path) -> Dict[str, Any]:
    with (plugin_path / "config.toml").open("rb") as file_obj:
        return tomllib.load(file_obj)


@pytest.fixture
def config_model_plugin(client: TestClient, monkeypatch) -> Generator[Tuple[TestClient, Path], None, None]:
    """安装一个声明 config_model 的真实 SDK 插件，并把配置路由接到真实 Runner 的配置解析。"""

    plugins_dir = support_module.get_plugins_dir()
    plugin_path = plugins_dir / "config_model_plugin"
    plugin_path.mkdir()
    (plugin_path / "plugin.py").write_text(_CONFIG_MODEL_PLUGIN_SOURCE, encoding="utf-8")
    (plugin_path / "_manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "version": "1.0.0",
                "name": _CONFIG_MODEL_PLUGIN_ID,
                "description": _CONFIG_MODEL_PLUGIN_ID,
                "author": {"name": "MaiBot", "url": "https://example.com"},
                "license": "GPL-v3.0-or-later",
                "urls": {"repository": "https://example.com/repo"},
                "host_application": {"min_version": "0.0.0", "max_version": "9999.9999.9999"},
                "sdk": {"min_version": "0.0.0", "max_version": "9999.9999.9999"},
                "dependencies": [],
                "capabilities": [],
                "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
                "id": _CONFIG_MODEL_PLUGIN_ID,
                "plugin_type": "extension",
            }
        ),
        encoding="utf-8",
    )
    runner = PluginRunner(host_address="unused", session_token="test", plugin_dirs=[str(plugins_dir)])
    # 加载 SDK 插件可能安装旧版导入钩子，限制在本测试内
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))

    def runner_request(method: str, plugin_id: str, payload: Dict[str, Any]) -> Envelope:
        return Envelope(
            request_id=1,
            message_type=MessageType.REQUEST,
            method=method,
            plugin_id=plugin_id,
            payload=payload,
        )

    async def inspect_via_runner(
        plugin_id: str,
        config_data: Optional[Dict[str, Any]] = None,
        *,
        use_provided_config: bool = False,
    ) -> InspectPluginConfigResultPayload:
        payload = InspectPluginConfigPayload(config_data=config_data or {}, use_provided_config=use_provided_config)
        response = await runner._handle_inspect_plugin_config(
            runner_request("plugin.inspect_config", plugin_id, payload.model_dump())
        )
        assert response.error is None
        return InspectPluginConfigResultPayload.model_validate(response.payload)

    async def validate_via_runner(plugin_id: str, config_data: Dict[str, Any]) -> Dict[str, Any]:
        payload = ValidatePluginConfigPayload(config_data=config_data)
        response = await runner._handle_validate_plugin_config(
            runner_request("plugin.validate_config", plugin_id, payload.model_dump())
        )
        assert response.error is None
        return dict(ValidatePluginConfigResultPayload.model_validate(response.payload).normalized_config)

    monkeypatch.setattr(config_routes_module, "_inspect_plugin_config_via_runtime", inspect_via_runner)
    monkeypatch.setattr(config_routes_module, "_validate_plugin_config_via_runtime", validate_via_runner)

    app = FastAPI()
    app.include_router(config_routes_module.router, prefix="/api/webui/plugins")
    try:
        yield TestClient(app), plugin_path
    finally:
        runner._loader.purge_plugin_modules(_CONFIG_MODEL_PLUGIN_ID, str(plugin_path))


def test_toggle_round_trips_config_model_plugin_without_declared_enabled(
    config_model_plugin: Tuple[TestClient, Path], monkeypatch
) -> None:
    config_client, plugin_path = config_model_plugin
    _write_config_model_plugin_config(plugin_path, enabled=True)
    waited_states: List[bool] = []

    async def fake_apply_config(plugin_id: str, write_config) -> str:
        await write_config()
        enabled = _read_plugin_config(plugin_path)["plugin"]["enabled"]
        waited_states.append(enabled)
        return "success" if enabled else "inactive"

    monkeypatch.setattr(integration_module.get_plugin_runtime_manager(), "apply_plugin_config", fake_apply_config)

    toggled_states: List[bool] = []
    for _ in range(3):
        response = config_client.post(f"/api/webui/plugins/config/{_CONFIG_MODEL_PLUGIN_ID}/toggle")
        assert response.status_code == 200
        toggled_states.append(response.json()["enabled"])
        assert _read_plugin_config(plugin_path)["plugin"]["enabled"] is toggled_states[-1]

    assert toggled_states == [False, True, False]
    assert waited_states == [False, True, False]


def test_saving_config_keeps_config_model_plugin_disabled(config_model_plugin: Tuple[TestClient, Path]) -> None:
    config_client, plugin_path = config_model_plugin
    _write_config_model_plugin_config(plugin_path, enabled=False)

    bundle = config_client.get(f"/api/webui/plugins/config/{_CONFIG_MODEL_PLUGIN_ID}/bundle").json()
    # 配置页的启用开关读取 config.plugin.enabled
    assert bundle["config"]["plugin"]["enabled"] is False

    form_config = bundle["config"]
    form_config["greeting"]["message"] = "hello"
    response = config_client.put(
        f"/api/webui/plugins/config/{_CONFIG_MODEL_PLUGIN_ID}",
        json={"config": form_config},
    )

    assert response.status_code == 200
    saved_config = _read_plugin_config(plugin_path)
    assert saved_config["plugin"] == {"config_version": "1.0.0", "enabled": False}
    assert saved_config["greeting"] == {"message": "hello"}


def test_get_plugin_icon_serves_manifest_declared_local_icon(client: TestClient):
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    assets_dir = plugin_path / "assets"
    assets_dir.mkdir()
    (assets_dir / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"></svg>',
        encoding="utf-8",
    )
    manifest = json.loads((plugin_path / "_manifest.json").read_text(encoding="utf-8"))
    manifest["display"] = {
        "icon": {
            "type": "local",
            "value": "assets/icon.svg",
        }
    }
    (plugin_path / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    response = client.get("/api/webui/plugins/icon/test.demo")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg")
    assert b"<svg" in response.content


def test_get_plugin_icon_rejects_manifest_declared_parent_path(client: TestClient):
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    manifest = json.loads((plugin_path / "_manifest.json").read_text(encoding="utf-8"))
    manifest["display"] = {
        "icon": {
            "type": "local",
            "value": "../icon.svg",
        }
    }
    (plugin_path / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    response = client.get("/api/webui/plugins/icon/test.demo")

    assert response.status_code == 400


def test_install_plugin_rejects_mismatching_manifest_id(client: TestClient, monkeypatch):
    manager = integration_module.get_plugin_runtime_manager()
    refresh = AsyncMock(side_effect=RuntimeError("不应刷新目录"))
    monkeypatch.setattr(manager._plugin_catalog, "refresh", refresh)

    async def fake_clone_repository(**kwargs):
        target_path = kwargs["target_path"]
        target_path.mkdir(parents=True, exist_ok=True)
        (target_path / "_manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "id": "author.declared",
                    "name": "Declared Plugin",
                    "version": "1.0.0",
                    "author": {"name": "author"},
                }
            ),
            encoding="utf-8",
        )
        return {"success": True}

    monkeypatch.setattr(management_module, "clone_repository", fake_clone_repository)

    response = client.post(
        "/api/webui/plugins/install",
        json={
            "plugin_id": "market.plugin",
            "repository_url": "https://github.com/author/declared",
            "branch": "main",
        },
    )

    assert response.status_code == 400
    assert "插件 ID 不匹配" in response.json()["detail"]
    refresh.assert_not_awaited()
    assert not support_module.get_plugin_candidate_paths("market.plugin")[0].exists()
    assert not list((support_module.get_plugins_dir() / ".update_tmp").iterdir())


def test_install_plugin_rejects_missing_manifest_id(client: TestClient, monkeypatch):
    async def fake_clone_repository(**kwargs):
        target_path = kwargs["target_path"]
        target_path.mkdir(parents=True, exist_ok=True)
        (target_path / "_manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "name": "Legacy Plugin",
                    "version": "1.0.0",
                    "author": {"name": "author"},
                }
            ),
            encoding="utf-8",
        )
        return {"success": True}

    monkeypatch.setattr(management_module, "clone_repository", fake_clone_repository)

    response = client.post(
        "/api/webui/plugins/install",
        json={
            "plugin_id": "market.legacy",
            "repository_url": "https://github.com/author/legacy",
            "branch": "main",
        },
    )

    assert response.status_code == 400
    assert "缺少必需字段: id" in response.json()["detail"]
    assert not support_module.get_plugin_candidate_paths("market.legacy")[0].exists()


@pytest.mark.parametrize("old_format", [True, False])
def test_install_plugin_preserves_config_only_residue(client: TestClient, monkeypatch, old_format: bool):
    target, old = support_module.get_plugin_candidate_paths("market.residue")
    residue_path = old if old_format else target
    residue_path.mkdir(parents=True)
    original = "[plugin]\nenabled = false\n"
    (residue_path / "config.toml").write_text(original, encoding="utf-8")

    async def fake_clone_repository(**kwargs):
        target_path = kwargs["target_path"]
        assert target_path != residue_path
        assert (residue_path / "config.toml").read_text(encoding="utf-8") == original
        target_path.mkdir()
        (target_path / "config.toml").write_text("[plugin]\nenabled = true\n", encoding="utf-8")
        (target_path / "_manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "id": "market.residue",
                    "name": "Residue Plugin",
                    "version": "1.0.0",
                    "author": {"name": "market"},
                }
            ),
            encoding="utf-8",
        )
        return {"success": True}

    monkeypatch.setattr(management_module, "clone_repository", fake_clone_repository)

    response = client.post(
        "/api/webui/plugins/install",
        json={
            "plugin_id": "market.residue",
            "repository_url": "https://github.com/market/residue",
            "branch": "main",
        },
    )

    assert response.status_code == 200
    assert (target / "_manifest.json").exists()
    assert (target / "config.toml").read_text(encoding="utf-8") == original
    assert not old.exists()


@pytest.mark.parametrize("mode", ["install", "update", "release"])
def test_clone_conflict_preserves_existing_directories(client: TestClient, monkeypatch, mode: str) -> None:
    plugin_id = "test.demo" if mode == "update" else "market.residue"
    target = support_module.get_plugin_candidate_paths(plugin_id)[0]
    if mode == "install":
        target.mkdir()
        (target / "config.toml").write_text("enabled = false", encoding="utf-8")
    payload = {"plugin_id": plugin_id, "repository_url": "https://github.com/test/demo"}
    if mode == "release":
        payload["version"] = "latest"
        entry = SimpleNamespace(manifest_id=plugin_id, repositoryUrl=payload["repository_url"])
        release = SimpleNamespace(version="1.0.0", tag="v1.0.0")
        monkeypatch.setattr(management_module, "resolve_release", AsyncMock(return_value=(entry, release)))

    async def refuse_clone(target_path, **kwargs):
        target_path.mkdir()
        (target_path / "foreign.txt").write_text("existing", encoding="utf-8")
        raise HTTPException(status_code=409, detail="克隆目标已存在")

    monkeypatch.setattr(management_module, "clone_repository", refuse_clone)
    monkeypatch.setattr(release_module, "clone_repository", refuse_clone)
    progress = AsyncMock()
    monkeypatch.setattr(management_module, "update_progress", progress)
    operation = "update" if mode == "update" else "install"
    response = client.post(f"/api/webui/plugins/{operation}", json=payload)
    assert response.status_code == 409 and response.json()["detail"] == "克隆目标已存在"
    assert progress.await_args_list[-1].kwargs["stage"] == "error"
    (candidate,) = (target.parent / ".update_tmp").iterdir()
    assert (candidate / "foreign.txt").read_text(encoding="utf-8") == "existing"
    if mode == "install":
        assert (target / "config.toml").read_text(encoding="utf-8") == "enabled = false"


def test_failed_candidate_move_restores_original_plugin(tmp_path: Path) -> None:
    existing = tmp_path / "plugin"
    existing.mkdir()
    config = existing / "config.toml"
    config.write_text("enabled = false", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        release_module.replace_plugin_directory(tmp_path / "missing", existing, existing, tmp_path / "backup")
    assert config.read_text(encoding="utf-8") == "enabled = false"


def test_branch_install_preserves_success_when_catalog_refresh_fails(client: TestClient, monkeypatch) -> None:
    async def clone(target_path, **kwargs):
        target_path.mkdir()
        manifest = {
            "manifest_version": 2, "id": "market.new", "name": "New", "version": "1.0.0", "author": {"name": "a"},
        }
        (target_path / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return {"success": True}

    manager = integration_module.get_plugin_runtime_manager()
    progress = AsyncMock()
    monkeypatch.setattr(management_module, "update_progress", progress)
    monkeypatch.setattr(management_module, "clone_repository", clone)
    monkeypatch.setattr(manager._plugin_catalog, "refresh", AsyncMock(side_effect=RuntimeError("索引不可用")))
    response = client.post(
        "/api/webui/plugins/install",
        json={"plugin_id": "market.new", "repository_url": "https://github.com/market/new"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] and (Path(payload["path"]) / "_manifest.json").is_file()
    assert payload["warnings"] == ["插件目录索引刷新失败：索引不可用"]
    last = progress.await_args_list[-1].kwargs
    assert last["stage"] == "success" and payload["warnings"][0] in last["message"]


def test_clone_repository_reports_plugin_and_mirror_progress(tmp_path, monkeypatch):
    from src.common.git_source import GitSource
    from src.plugin_market import sources as market_sources

    monkeypatch.setattr(market_sources, "download_source", lambda: GitSource.select("cnb"))
    progress = AsyncMock()
    monkeypatch.setattr(mirror_service_module, "_update_progress", progress)
    run = AsyncMock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(mirror_service_module, "_run_git_process", run)

    target = tmp_path / "repo"
    result = asyncio.run(
        mirror_service_module.clone_repository("owner", "repo", target, depth=1, plugin_id="market.plugin")
    )

    assert result["success"] is True and target.is_dir()
    assert run.call_args.args[0][:4] == ["git", "clone", "--depth", "1"]
    events = [call.kwargs for call in progress.await_args_list]
    assert [event["progress"] for event in events] == [20, 82]
    assert all(event["plugin_id"] == "market.plugin" and event["mirror_name"] == "CNB 镜像" for event in events)


@pytest.mark.parametrize("cancel", [False, True])
def test_clone_repository_cleans_partial_directory(tmp_path, monkeypatch, cancel):
    target = tmp_path / "staging" / "repo"

    async def fake_run(cmd):
        (target / ".git").mkdir()
        if cancel:
            raise asyncio.CancelledError
        return SimpleNamespace(returncode=128, stdout="", stderr="network failed")

    monkeypatch.setattr(mirror_service_module, "_run_git_process", fake_run)
    clone = mirror_service_module.clone_repository("owner", "repo", target, custom_url="https://example.com/repo.git")
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(clone)
    else:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(clone)
        assert exc_info.value.status_code == 502
        assert "network failed" in str(exc_info.value.detail)
    assert not target.exists()


@pytest.mark.parametrize("target_name", [".", "existing", "empty"])
def test_clone_repository_refuses_occupied_target(tmp_path, monkeypatch, target_name):
    run = AsyncMock()
    monkeypatch.setattr(mirror_service_module, "_run_git_process", run)
    (tmp_path / "empty").mkdir()
    (tmp_path / "existing").mkdir()
    config = tmp_path / "existing" / "config.toml"
    config.write_text("enabled = true", encoding="utf-8")

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            mirror_service_module.clone_repository(
                "owner",
                "repo",
                (tmp_path / target_name).resolve(),
                custom_url="https://example.com/repo.git",
            )
        )
    assert exc_info.value.status_code == 409
    run.assert_not_called()
    assert config.read_text(encoding="utf-8") == "enabled = true"
    assert (tmp_path / "empty").is_dir()


@pytest.mark.parametrize("outcome", ["loaded", "inactive", "refused", "exception"])
def test_uninstall_plugin_releases_runtime_before_delete(client: TestClient, monkeypatch, outcome: str):
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    config = plugin_path / "config.toml"
    original = "[plugin]\nenabled = true\n"
    config.write_text(original, encoding="utf-8")
    manager = integration_module.get_plugin_runtime_manager()
    registered = {} if outcome == "inactive" else {
        "test.demo": SimpleNamespace(dependencies=[]),
        "dependent": SimpleNamespace(dependencies=["test.demo"]),
        "unrelated": SimpleNamespace(dependencies=[]),
    }

    async def unload(plugin_ids, reason):
        assert manager._plugin_file_update_lock.locked()
        assert config.read_text(encoding="utf-8") == original
        assert set(plugin_ids) == {"test.demo", "dependent"}
        assert reason == "uninstall"
        if outcome == "exception":
            raise RuntimeError("运行时失联")
        if outcome == "refused":
            return UnloadPluginsResultPayload(success=False, failed_plugins={"dependent": "停止失败"})
        return UnloadPluginsResultPayload(success=True, unloaded_plugins=["dependent", "test.demo"])

    stop = AsyncMock(side_effect=unload)
    supervisor = SimpleNamespace(
        _registered_plugins=registered, get_loaded_plugin_ids=lambda: list(registered), unload_plugins=stop
    )
    monkeypatch.setattr(manager, "_third_party_supervisor", supervisor)
    progress = AsyncMock()
    monkeypatch.setattr(management_module, "update_progress", progress)

    response = client.post("/api/webui/plugins/uninstall", json={"plugin_id": "test.demo"})

    assert stop.await_count == (0 if outcome == "inactive" else 1)
    if outcome in {"refused", "exception"}:
        assert response.status_code == (409 if outcome == "refused" else 500)
        assert ("停止失败" if outcome == "refused" else "运行时失联") in response.json()["detail"]
        assert progress.await_args_list[-1].kwargs["stage"] == "error"
        assert config.read_text(encoding="utf-8") == original
        assert (plugin_path / "_manifest.json").is_file()
        return

    assert response.status_code == 200
    assert progress.await_args_list[-1].kwargs["stage"] == "success"
    assert not manager._plugin_catalog.entries
    assert not plugin_path.exists()


@pytest.mark.parametrize("operation", ["install", "update"])
def test_release_operation_uses_single_index_snapshot(
    client: TestClient, tmp_path: Path, monkeypatch, operation: str
) -> None:
    canonical_id = "test.demo" if operation == "update" else "test.new"
    manifest = {
        "manifest_version": 2, "id": canonical_id, "version": "1.1.0", "name": "Demo", "description": "demo",
        "author": {"name": "test", "url": "https://github.com/test"}, "license": "MIT",
        "urls": {"repository": "https://github.com/test/demo"},
        "host_application": {"min_version": "1.0.0", "max_version": "9.99.99"},
        "sdk": {"min_version": "2.0.0", "max_version": "9.99.99"},
        "dependencies": [{"type": "plugin", "id": "test.base", "version_spec": ">=1"}],
        "capabilities": [], "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    release = management_module.PluginRelease(
        version="1.1.0", tag="v1.1.0", commit="a" * 40, prerelease=False, manifest=manifest,
    )
    entry = management_module.PluginReleaseEntry(
        id="market.demo", manifest_id=canonical_id, mode="releases",
        repositoryUrl="https://github.com/test/demo", versions=[release],
    )
    resolve = AsyncMock(return_value=(entry, release))
    monkeypatch.setattr(management_module.market_service, "resolve_release", resolve)
    find_path = Mock(wraps=support_module.find_plugin_path_by_id)
    monkeypatch.setattr(support_module, "find_plugin_path_by_id", find_path)

    async def clone(target_path, branch, **kwargs):
        assert branch == release.tag
        assert management_module._ACTIVE_PLUGIN_OPERATIONS[f"id:{canonical_id}"] == operation
        target_path.mkdir()
        (target_path / "plugin.py").touch()
        (target_path / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return {"success": True}

    directories = []
    for plugin_id in ("test.base", "test.consumer"):
        path = tmp_path / plugin_id
        path.mkdir()
        installed = {"manifest_version": 2, "name": plugin_id, "id": plugin_id, "version": "1.0.0"}
        if plugin_id == "test.consumer":
            installed["dependencies"] = [{"type": "plugin", "id": canonical_id, "version_spec": "<1.1"}]
        (path / "_manifest.json").write_text(json.dumps(installed), encoding="utf-8")
        directories.append(path)
    scan = Mock(return_value=directories)
    monkeypatch.setattr(release_module, "iter_plugin_directories", scan)
    monkeypatch.setattr(release_module, "clone_repository", clone)
    monkeypatch.setattr(release_module, "_git", lambda *args: release.commit)
    manager = integration_module.get_plugin_runtime_manager()
    refresh = AsyncMock(wraps=manager._plugin_catalog.refresh)
    monkeypatch.setattr(manager._plugin_catalog, "refresh", refresh)
    response = client.post(f"/api/webui/plugins/{operation}", json={"plugin_id": "market.demo", "version": "latest"})

    assert response.status_code == 200, response.text
    assert response.json()["plugin_id"] == canonical_id
    assert "test.consumer" in response.json()["warnings"][0]
    resolve.assert_awaited_once_with("market.demo", "latest")
    assert [call.args[0] for call in find_path.call_args_list] == ["market.demo", canonical_id]
    scan.assert_called_once()
    paths = list(support_module.get_plugin_candidate_paths(canonical_id))
    if operation == "update":
        paths.append(support_module.get_plugins_dir() / "demo_plugin")
    refresh.assert_awaited_once_with(paths)


def test_update_non_git_plugin_reinstalls_and_preserves_known_user_files(client: TestClient, monkeypatch):
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    (plugin_path / "plugin.py").write_text("old source", encoding="utf-8")
    (plugin_path / "config.toml").write_text("[plugin]\nenabled = false\n", encoding="utf-8")
    (plugin_path / "custom.json").write_text('{"user": true}', encoding="utf-8")
    config_backup_dir = plugin_path / "config_back"
    config_backup_dir.mkdir()
    (config_backup_dir / "config.toml.backup").write_text("[plugin]\nenabled = true\n", encoding="utf-8")

    async def fake_clone_repository(**kwargs):
        assert kwargs["operation"] == "update"
        target_path = kwargs["target_path"]
        target_path.mkdir(parents=True, exist_ok=True)
        (target_path / ".git").mkdir()
        (target_path / "plugin.py").write_text("new source", encoding="utf-8")
        (target_path / "config.toml").write_text("[plugin]\nenabled = true\n", encoding="utf-8")
        (target_path / "_manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "id": "test.demo",
                    "name": "Demo Plugin",
                    "version": "1.1.0",
                }
            ),
            encoding="utf-8",
        )
        return {"success": True}

    monkeypatch.setattr(management_module, "clone_repository", fake_clone_repository)

    response = client.post(
        "/api/webui/plugins/update",
        json={
            "plugin_id": "test.demo",
            "repository_url": "https://github.com/test/demo",
            "branch": "main",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["update_mode"] == "reinstall_from_backup"
    backup_path = Path(payload["backup_path"])
    assert backup_path.exists()
    assert (backup_path / "custom.json").read_text(encoding="utf-8") == '{"user": true}'
    assert (plugin_path / ".git").is_dir()
    assert (plugin_path / "plugin.py").read_text(encoding="utf-8") == "new source"
    assert (plugin_path / "config.toml").read_text(encoding="utf-8") == "[plugin]\nenabled = false\n"
    assert (plugin_path / "config_back" / "config.toml.backup").exists()
    assert not (plugin_path / "custom.json").exists()
    manifest = json.loads((plugin_path / "_manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.1.0"


def test_update_non_git_plugin_rolls_back_when_manifest_id_mismatches(client: TestClient, monkeypatch):
    plugin_path = support_module.resolve_mutable_plugin_path("test.demo")
    assert plugin_path is not None
    (plugin_path / "plugin.py").write_text("old source", encoding="utf-8")
    (plugin_path / "custom.json").write_text('{"user": true}', encoding="utf-8")

    async def fake_clone_repository(**kwargs):
        target_path = kwargs["target_path"]
        target_path.mkdir(parents=True, exist_ok=True)
        (target_path / ".git").mkdir()
        (target_path / "plugin.py").write_text("wrong source", encoding="utf-8")
        (target_path / "_manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "id": "other.demo",
                    "name": "Other Plugin",
                    "version": "1.1.0",
                }
            ),
            encoding="utf-8",
        )
        return {"success": True}

    monkeypatch.setattr(management_module, "clone_repository", fake_clone_repository)

    response = client.post(
        "/api/webui/plugins/update",
        json={
            "plugin_id": "test.demo",
            "repository_url": "https://github.com/test/demo",
            "branch": "main",
        },
    )

    assert response.status_code == 400
    assert "新版本插件 ID 不匹配" in response.json()["detail"]
    assert (plugin_path / "plugin.py").read_text(encoding="utf-8") == "old source"
    assert (plugin_path / "custom.json").read_text(encoding="utf-8") == '{"user": true}'
    assert not (plugin_path / ".git").exists()


@pytest.mark.parametrize(
    ("active_operation", "active_label"),
    [("install", "安装"), ("uninstall", "卸载"), ("update", "更新")],
)
def test_update_rejects_conflicting_operation_for_same_plugin(
    client: TestClient,
    active_operation: str,
    active_label: str,
):
    with management_module._reserve_plugin_operation("test.demo", active_operation):
        response = client.post(
            "/api/webui/plugins/update",
            json={
                "plugin_id": "test.demo",
                "repository_url": "https://github.com/test/demo",
                "branch": "main",
            },
        )

    assert response.status_code == 409
    assert response.json()["detail"] == f"插件 test.demo 正在执行{active_label}操作，请等待完成后重试"


def test_plugin_operation_reservation_allows_different_plugins(client: TestClient):
    with management_module._reserve_plugin_operation("test.demo", "update"):
        with management_module._reserve_plugin_operation("other.demo", "update"):
            pass


def test_plugin_operation_reservation_releases_after_failure(client: TestClient):
    with pytest.raises(RuntimeError, match="模拟操作失败"):
        with management_module._reserve_plugin_operation("test.demo", "update"):
            raise RuntimeError("模拟操作失败")

    with management_module._reserve_plugin_operation("test.demo", "update"):
        pass


def test_update_disconnect_cancels_worker_and_waits_for_cleanup(monkeypatch) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        cleaned = asyncio.Event()
        progress = []

        async def worker(request):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        class DisconnectedRequest:
            async def receive(self) -> Dict[str, Any]:
                await started.wait()
                return {"type": "http.disconnect"}

        async def record_progress(**kwargs):
            progress.append(kwargs)

        monkeypatch.setattr(management_module, "_install_or_update_plugin", worker)
        monkeypatch.setattr(management_module, "update_progress", record_progress)
        request = management_module.UpdatePluginRequest.model_validate({
            "plugin_id": "test.demo",
            "repository_url": "https://github.com/test/demo",
            "branch": "main",
        })
        with pytest.raises(management_module.HTTPException) as error:
            await management_module.update_plugin(request, cast(Request, DisconnectedRequest()))
        assert error.value.status_code == 499
        assert cleaned.is_set()
        assert progress[-1]["message"] == "更新已取消"

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["commit", "refresh"])
def test_disconnect_after_update_starts_writing_reports_result(client: TestClient, monkeypatch, stage: str) -> None:
    async def scenario() -> None:
        ready = asyncio.Event()
        progress = AsyncMock()
        manager = integration_module.get_plugin_runtime_manager()
        worker: Optional[asyncio.Task] = None

        async def clone(target_path, **kwargs):
            nonlocal worker
            worker = asyncio.current_task()
            target_path.mkdir()
            manifest = {"id": "test.demo", "name": "Demo", "version": "2.0.0"}
            (target_path / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            return {"success": True}

        class DisconnectedRequest:
            async def receive(self):
                await ready.wait()
                return {"type": "http.disconnect"}

        async def disconnect():
            assert worker is not None
            ready.set()
            while not worker.cancelling():
                await asyncio.sleep(0)

        async def commit(candidate, operation):
            async def write():
                if stage == "commit":
                    await disconnect()
                return await operation

            return await release_module.commit_plugin_candidate(candidate, write())

        orig_refresh = manager._plugin_catalog.refresh

        async def refresh(paths=()):
            if stage == "refresh":
                await disconnect()
            await orig_refresh(paths)

        monkeypatch.setattr(management_module, "update_progress", progress)
        monkeypatch.setattr(management_module, "commit_plugin_candidate", commit)
        monkeypatch.setattr(management_module, "clone_repository", clone)
        monkeypatch.setattr(manager._plugin_catalog, "refresh", refresh)
        request = management_module.UpdatePluginRequest.model_validate({
            "plugin_id": "test.demo", "repository_url": "https://github.com/test/demo",
        })
        result = await management_module.update_plugin(request, cast(Request, DisconnectedRequest()))
        assert result["new_version"] == "2.0.0"
        assert manager._plugin_catalog.entries[0].manifest["version"] == "2.0.0"
        assert progress.await_args_list[-1].kwargs["stage"] == "success"

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_git_update_reports_applied_commit_when_disconnected(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        manifest = {"id": "test.demo", "version": "2.0.0"}
        path = tmp_path / "_manifest.json"
        path.write_text(json.dumps({"id": "test.demo", "version": "1.0.0"}), encoding="utf-8")

        def replace(*args):
            path.write_text(json.dumps(manifest), encoding="utf-8")
            loop.call_soon_threadsafe(update.cancel)

        monkeypatch.setattr(mirror_service_module, "git", Mock(side_effect=["a" * 40, json.dumps(manifest)]))
        monkeypatch.setattr(mirror_service_module, "update_conflict", Mock(return_value={}))
        monkeypatch.setattr(mirror_service_module, "backup_code", Mock())
        monkeypatch.setattr(mirror_service_module, "replace_code", replace)
        update = asyncio.create_task(mirror_service_module._apply_plugin_code(tmp_path, "HEAD", False))
        result = await update
        assert result["success"] and result["manifest"] == json.loads(path.read_text(encoding="utf-8"))

    asyncio.run(scenario())


def test_cancel_git_process_terminates_process_before_returning(monkeypatch) -> None:
    async def scenario() -> None:
        processes = []
        original_popen = mirror_service_module.subprocess.Popen

        def capture_process(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            processes.append(process)
            return process

        monkeypatch.setattr(mirror_service_module.subprocess, "Popen", capture_process)
        task = asyncio.create_task(mirror_service_module._run_git_process(
            [sys.executable, "-c", "import time; time.sleep(60)"],
        ))
        while not processes:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[0].poll() is not None

    asyncio.run(scenario())


def test_cancel_non_git_update_preserves_plugin_and_removes_candidate(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        plugin_path = tmp_path / "demo"
        plugin_path.mkdir()
        (plugin_path / "plugin.py").write_text("old source", encoding="utf-8")
        manifest = {"id": "test.demo", "version": "1.0.0"}
        candidate_paths = []
        started = asyncio.Event()

        async def clone(command):
            target_path = Path(command[-1])
            (target_path / "partial").write_text("partial download", encoding="utf-8")
            candidate_paths.append(target_path)
            started.set()
            await asyncio.Event().wait()

        async def progress(**kwargs):
            pass

        monkeypatch.setattr(mirror_service_module, "_run_git_process", clone)
        monkeypatch.setattr(management_module, "update_progress", progress)
        request = management_module.UpdatePluginRequest.model_validate({
            "plugin_id": "test.demo", "repository_url": "https://example.com/test/demo",
        })
        task = asyncio.create_task(management_module._update_non_git_plugin(
            "test.demo", plugin_path, manifest, request,
        ))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (plugin_path / "plugin.py").read_text(encoding="utf-8") == "old source"
        assert not candidate_paths[0].exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["update", "uninstall", "install"])
def test_builtin_plugins_are_visible_but_cannot_be_replaced_or_deleted(client, tmp_path, monkeypatch, operation):
    package_root = tmp_path / "src"
    builtin_root = package_root / "plugins" / "built_in"
    plugin_path = builtin_root / "management"
    plugin_path.mkdir(parents=True)
    manifest = {"id": "builtin.plugin-management", "name": "Management", "version": "1.0.0"}
    manifest_path = plugin_path / "_manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(support_module, "PACKAGE_ROOT", package_root)
    assert support_module.find_plugin_path_by_id(manifest["id"]) == plugin_path
    assert support_module.find_plugin_path_by_id("BUILTIN.PLUGIN-MANAGEMENT") == plugin_path
    manager = integration_module.get_plugin_runtime_manager()
    manager._plugin_catalog._roots[builtin_root] = True
    asyncio.run(manager._plugin_catalog.refresh())
    listing = client.get("/api/webui/plugins/installed").json()["plugins"]
    assert next(p for p in listing if p["id"] == manifest["id"])["builtin"] is True
    payload = {"plugin_id": manifest["id"]}
    if operation == "install":
        payload["repository_url"] = "https://github.com/example/demo"
    response = client.post(f"/api/webui/plugins/{operation}", json=payload)
    assert response.status_code == 403, response.text
    assert "内置插件" in response.json()["detail"]
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == manifest


@pytest.mark.asyncio
async def test_runtime_routes_snapshot_via_main_loop_and_detach_mutations(tmp_path: Path, monkeypatch) -> None:
    """WBE-P2-16：runtime_routes 经 run_on_main_loop 采快照，并深拷贝可变 schema/Hook 避免并发篡改。"""
    from src.plugin_runtime.host.component_registry import CommandEntry, ComponentTypes, HomeCardEntry, ToolEntry
    from src.webui.routers.plugin import runtime_routes

    plugin_dir = tmp_path / "plugins" / "demo_plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "_manifest.json").write_text(
        json.dumps({"id": "test.demo", "name": "Demo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(support_module, "get_plugins_dir", lambda: tmp_path / "plugins")

    raw_schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    tool = ToolEntry("search", ComponentTypes.TOOL.value, "test.demo", {"description": "search tool", "parameters_raw": raw_schema})
    command = CommandEntry("ping", ComponentTypes.COMMAND.value, "test.demo", {"command_pattern": "^/ping$", "aliases": ["p"]})
    home_card = HomeCardEntry("status", ComponentTypes.HOME_CARD.value, "test.demo", {"title": "Status", "order": 10})

    class _FakeRegistry:
        def get_components_by_plugin(self, plugin_id: str, enabled_only: bool = False):
            return [tool, command] if plugin_id == "test.demo" else []

        def get_components_by_type(self, component_type: str, enabled_only: bool = False):
            if component_type == ComponentTypes.COMMAND.value:
                return [command]
            if component_type == ComponentTypes.HOME_CARD.value:
                return [home_card]
            return []

    hook_specs = [
        {
            "name": "chat.reply",
            "description": "reply hook",
            "default_timeout_ms": 5000,
            "allow_blocking": True,
            "allow_observe": True,
            "allow_abort": False,
            "allow_kwargs_mutation": True,
            "kwargs_schema": {"foo": "bar"},
        }
    ]
    fake_service = SimpleNamespace(
        _iter_supervisors=lambda: [SimpleNamespace(component_registry=_FakeRegistry())],
        list_hook_specs=lambda: hook_specs,
    )

    main_loop_runs = 0

    async def fake_run_on_main_loop(coro):
        nonlocal main_loop_runs
        main_loop_runs += 1
        return await coro

    monkeypatch.setattr(runtime_routes, "component_query_service", fake_service)
    monkeypatch.setattr(runtime_routes, "run_on_main_loop", fake_run_on_main_loop)
    monkeypatch.setattr(runtime_routes, "load_aliases", lambda: ["pm_alias"])

    components_resp = await runtime_routes.list_plugin_components("test.demo")
    commands_resp = await runtime_routes.list_runtime_commands()
    cards_resp = await runtime_routes.list_runtime_home_cards()
    hooks_resp = await runtime_routes.list_runtime_hook_specs()

    assert main_loop_runs == 4
    returned_tool = next(item for item in components_resp["components"] if item["component_type"] == "tool")
    returned_tool["parameters_schema"]["properties"]["query"]["type"] = "integer"
    assert raw_schema["properties"]["query"]["type"] == "string"

    assert any(cmd["id"] == "test.demo.ping" for cmd in commands_resp["commands"])
    assert any(cmd["aliases"] == ["pm_alias"] for cmd in commands_resp["commands"] if cmd["name"] == "pm")
    assert cards_resp["cards"][0]["name"] == "status"
    assert len(hooks_resp.hooks) == 1
    assert hooks_resp.hooks[0].name == "chat.reply"


def test_branch_and_git_updates_follow_locked_stop_swap_reload_order(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    """WBE-P2-17：非 Git 更新无锁克隆后再进文件锁停运/替换/恢复；Git 更新在文件锁内先停运再 pull 并恢复。"""
    manager = integration_module.get_plugin_runtime_manager()
    events: List[str] = []

    class _FakeSupervisor:
        def get_loaded_plugin_ids(self):
            return {"test.demo"}

        async def unload_plugins(self, plugin_ids, *, reason):
            assert manager._plugin_file_update_lock.locked()
            events.append(f"unload:{','.join(plugin_ids)}:{reason}")
            return UnloadPluginsResultPayload(success=True, unloaded_plugins=list(plugin_ids), failed_plugins={})

    orig_run_update = manager.run_plugin_file_update

    async def tracked_run_update(operation, *, plugin_paths=()):
        paths = list(plugin_paths)
        assert non_git_dir.resolve() in {path.resolve() for path in paths}
        events.append("enter_file_update")
        return await orig_run_update(operation, plugin_paths=paths)

    async def fake_reload(plugin_ids, *, reason):
        assert manager._plugin_file_update_lock.locked()
        events.append(f"reload:{','.join(plugin_ids)}:{reason}")
        return True

    monkeypatch.setattr(manager, "_third_party_supervisor", _FakeSupervisor())
    monkeypatch.setattr(manager, "run_plugin_file_update", tracked_run_update)
    monkeypatch.setattr(manager, "reload_plugins_globally", AsyncMock(side_effect=fake_reload))
    monkeypatch.setattr(management_module, "update_progress", AsyncMock())

    # 1) 非 Git 目录更新：clone_repository 不持 _plugin_file_update_lock
    plugins_dir = support_module.get_plugins_dir()
    non_git_dir = plugins_dir / "demo_plugin"

    async def fake_clone(target_path, **kwargs):
        assert not manager._plugin_file_update_lock.locked()
        events.append("clone:unlocked")
        target_path.mkdir(parents=True, exist_ok=True)
        (target_path / "_manifest.json").write_text(
            json.dumps({"manifest_version": 2, "id": "test.demo", "name": "Demo", "version": "2.0.0", "author": {"name": "a"}}),
            encoding="utf-8",
        )
        return {"success": True}

    monkeypatch.setattr(management_module, "clone_repository", fake_clone)
    resp = client.post(
        "/api/webui/plugins/update",
        json={"plugin_id": "test.demo", "repository_url": "https://github.com/test/demo"},
    )
    assert resp.status_code == 200, resp.text
    assert events == [
        "clone:unlocked",
        "enter_file_update",
        "unload:test.demo:branch_update",
        "reload:test.demo:branch_update",
    ]

    # 2) Git 目录更新：先无锁执行网络 fetch（插件保持在线），再进文件锁 unload -> 本地切换 -> reload
    events.clear()
    (non_git_dir / ".git").mkdir()

    async def fake_fetch(**kwargs):
        assert not manager._plugin_file_update_lock.locked()
        events.append("fetch:unlocked")
        return "FETCH_HEAD"

    async def fake_apply(**kwargs):
        assert kwargs["target"] == "FETCH_HEAD"
        assert manager._plugin_file_update_lock.locked()
        events.append("apply:locked")
        return {"success": True, "manifest": {"id": "test.demo", "name": "Demo", "version": "3.0.0"}}

    monkeypatch.setattr(management_module, "fetch_repository_updates", fake_fetch)
    monkeypatch.setattr(management_module, "apply_fetched_plugin_update", fake_apply)
    git_resp = client.post(
        "/api/webui/plugins/update",
        json={"plugin_id": "test.demo", "repository_url": "https://github.com/test/demo"},
    )
    assert git_resp.status_code == 200, git_resp.text
    assert events == [
        "fetch:unlocked",
        "enter_file_update",
        "unload:test.demo:branch_update",
        "apply:locked",
        "reload:test.demo:branch_update",
    ]

    # 3) 客户端在网络 fetch 期间断连时直接取消，不进入卸载与文件更新锁
    async def scenario_disconnect_during_fetch() -> None:
        fetch_started = asyncio.Event()
        fetch_cancelled = asyncio.Event()
        unload_called = False

        async def blocking_fetch(**kwargs):
            del kwargs
            fetch_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                fetch_cancelled.set()
                raise

        async def fail_unload(*args, **kwargs):
            nonlocal unload_called
            unload_called = True
            return UnloadPluginsResultPayload(success=True, unloaded_plugins=[], failed_plugins={})

        class DisconnectedRequest:
            async def receive(self) -> Dict[str, Any]:
                await fetch_started.wait()
                return {"type": "http.disconnect"}

        monkeypatch.setattr(management_module, "fetch_repository_updates", blocking_fetch)
        monkeypatch.setattr(_FakeSupervisor, "unload_plugins", fail_unload)
        request = management_module.UpdatePluginRequest.model_validate({
            "plugin_id": "test.demo", "repository_url": "https://github.com/test/demo",
        })
        with pytest.raises(HTTPException) as exc_info:
            await management_module.update_plugin(request, cast(Request, DisconnectedRequest()))
        assert exc_info.value.status_code == 499
        assert fetch_cancelled.is_set()
        assert unload_called is False
        assert not manager._plugin_file_update_lock.locked()

    asyncio.run(asyncio.wait_for(scenario_disconnect_during_fetch(), timeout=5))
