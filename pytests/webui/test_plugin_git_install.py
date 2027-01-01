from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, cast
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import asyncio
import json
import subprocess

import pytest

from src.common.git_source import GitSource
from src.plugin_market import sources as market_sources
from src.plugin_runtime.integration import PluginRuntimeManager
from src.plugin_runtime.plugin_catalog import PluginCatalogEntry, _read_git_info
from src.plugin_runtime.runner.manifest_validator import ManifestValidator
from src.webui.routers.plugin import management, support
from src.webui.services import git_mirror_service as mirror_service
from src.webui.services.plugin_config_service import collect_installed_plugins


def _write_plugin_files(
    target_dir: Path,
    *,
    plugin_id: str = "example.gitdemo",
    version: str = "1.0.0",
    name: str = "Git 插件",
    with_entrypoint: bool = True,
    remote_url: str = "https://github.com/example/gitdemo.git",
    branch: str = "main",
) -> None:
    manifest = {
        "manifest_version": 2,
        "id": plugin_id,
        "version": version,
        "name": name,
        "description": "测试自定义 Git 安装",
        "author": {"name": "作者", "url": "https://github.com/example"},
        "license": "MIT",
        "urls": {"repository": remote_url},
        "host_application": {"min_version": "1.0.0", "max_version": "9.99.99"},
        "sdk": {"min_version": "2.0.0", "max_version": "2.99.99"},
        "dependencies": [],
        "capabilities": [],
        "i18n": {"default_locale": "zh-CN", "supported_locales": ["zh-CN"]},
    }
    (target_dir / "_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if with_entrypoint:
        (target_dir / "plugin.py").write_text(f"VERSION = {version!r}\n", encoding="utf-8")
    git_dir = target_dir / ".git"
    git_dir.mkdir(exist_ok=True)
    (git_dir / "config").write_text(f'[remote "origin"]\n\turl = {remote_url}\n', encoding="utf-8")
    (git_dir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")


@pytest.fixture
def git_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    root = tmp_path / "plugins"
    app_root = tmp_path / "app"
    builtin_root = app_root / "plugins" / "built_in"
    root.mkdir()
    builtin_root.mkdir(parents=True)

    monkeypatch.setattr(support, "PACKAGE_ROOT", app_root)
    monkeypatch.setattr(support, "get_plugins_dir", lambda: root)
    monkeypatch.setattr(management, "get_plugins_dir", lambda: root)
    monkeypatch.setattr(management, "update_progress", AsyncMock())
    monkeypatch.setattr(mirror_service, "_update_progress", AsyncMock())

    manager = PluginRuntimeManager()
    manager._plugin_catalog._roots = {builtin_root: True, root: False}
    activate_mock = AsyncMock(return_value=True)
    reload_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "activate_installed_plugin", activate_mock)
    monkeypatch.setattr(manager, "reload_plugins_globally", reload_mock)
    asyncio.run(manager._plugin_catalog.refresh())

    monkeypatch.setattr(
        "src.plugin_runtime.integration.get_plugin_runtime_manager",
        lambda: manager,
    )
    monkeypatch.setattr(
        management,
        "ManifestValidator",
        lambda **kwargs: ManifestValidator(host_version="1.3.0", sdk_version="2.8.1", **kwargs),
    )

    app = FastAPI()
    app.include_router(management.router, prefix="/api/webui/plugins")
    return {
        "api": TestClient(app),
        "root": root,
        "builtin_root": builtin_root,
        "manager": manager,
    }


def test_install_git_clones_validates_activates_and_exposes_metadata(
    git_client: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api: TestClient = git_client["api"]
    root: Path = git_client["root"]
    manager: PluginRuntimeManager = git_client["manager"]
    commands: List[List[str]] = []

    async def fake_git(cmd: List[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        commands.append(cmd)
        target = Path(cmd[-1])
        _write_plugin_files(
            target,
            version="1.2.0",
            remote_url="https://github.com/example/gitdemo.git",
            branch="dev",
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mirror_service, "_run_git_process", fake_git)

    response = api.post(
        "/api/webui/plugins/install-git",
        json={"repository_url": "https://github.com/example/gitdemo.git", "branch": "dev"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["updated"] is False
    assert body["plugin_id"] == "example.gitdemo"
    assert body["version"] == "1.2.0"
    assert body["branch"] == "dev"
    assert body["repository_url"] == "https://github.com/example/gitdemo.git"
    assert commands[0][:5] == ["git", "clone", "-b", "dev", "--depth"]
    assert "--" in commands[0]
    assert commands[0][-2] == "https://github.com/example/gitdemo.git"

    installed_dir = root / "example_gitdemo"
    assert (installed_dir / "plugin.py").is_file()
    assert list((root / ".update_tmp").iterdir()) == []
    cast(AsyncMock, manager.activate_installed_plugin).assert_awaited_once_with("example.gitdemo")

    snapshot = asyncio.run(manager.get_plugin_state_snapshot())
    listed = collect_installed_plugins(snapshot)["plugins"]
    assert len(listed) == 1
    assert listed[0]["git"] == {"remote_url": "https://github.com/example/gitdemo.git", "branch": "dev"}


@pytest.mark.parametrize(
    "bad_url",
    [
        "/tmp/local-plugin",
        "C:\\plugins\\demo",
        "file:///tmp/local-plugin",
        "git@github.com:example/demo.git",
        "ssh://git@github.com/example/demo.git",
        "https://user:token@github.com/example/demo.git",
        "https://github.com/example/demo.git?token=1",
        "https://github.com/example/demo.git#frag",
    ],
)
def test_install_git_rejects_non_http_and_unsafe_urls(
    git_client: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    bad_url: str,
) -> None:
    run = AsyncMock(side_effect=AssertionError("非法 URL 不应启动 Git"))
    monkeypatch.setattr(mirror_service, "_run_git_process", run)

    response = git_client["api"].post("/api/webui/plugins/install-git", json={"repository_url": bad_url})

    assert response.status_code == 400
    run.assert_not_called()


@pytest.mark.parametrize("bad_branch", ["-c", "--upload-pack=evil", "a..b", "feat/a.lock", "bad branch"])
def test_install_git_rejects_unsafe_branch_names(
    git_client: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    bad_branch: str,
) -> None:
    run = AsyncMock(side_effect=AssertionError("非法分支不应启动 Git"))
    monkeypatch.setattr(mirror_service, "_run_git_process", run)

    response = git_client["api"].post(
        "/api/webui/plugins/install-git",
        json={"repository_url": "https://github.com/example/gitdemo.git", "branch": bad_branch},
    )

    assert response.status_code == 400
    run.assert_not_called()


def test_install_git_overwrite_preserves_user_files_and_reloads(
    git_client: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api: TestClient = git_client["api"]
    root: Path = git_client["root"]
    manager: PluginRuntimeManager = git_client["manager"]

    plugin_dir = root / "example_gitdemo"
    plugin_dir.mkdir()
    _write_plugin_files(plugin_dir, version="1.0.0", branch="main")
    (plugin_dir / "config.toml").write_text("user_key = 'keep'\n", encoding="utf-8")
    (plugin_dir / "config_back").mkdir()
    (plugin_dir / "config_back" / "prev.toml").write_text("bak = true\n", encoding="utf-8")
    (plugin_dir / "data").mkdir()
    (plugin_dir / "data" / "store.json").write_text('{"n": 1}', encoding="utf-8")
    (plugin_dir / "stale.py").write_text("stale = True\n", encoding="utf-8")
    asyncio.run(manager._plugin_catalog.refresh())

    class _FakeSupervisor:
        def get_loaded_plugin_ids(self) -> set[str]:
            return {"example.gitdemo"}

        async def unload_plugins(self, plugin_ids: List[str], *, reason: str) -> Any:
            return SimpleNamespace(success=True, unloaded_plugins=list(plugin_ids), failed_plugins=[])

    monkeypatch.setattr(manager, "_third_party_supervisor", _FakeSupervisor())

    async def fake_git(cmd: List[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        target = Path(cmd[-1])
        _write_plugin_files(target, version="2.0.0", branch="main")
        (target / "config.toml").write_text("user_key = 'default'\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mirror_service, "_run_git_process", fake_git)

    refused = api.post(
        "/api/webui/plugins/install-git",
        json={"repository_url": "https://github.com/example/gitdemo.git", "overwrite": False},
    )
    assert refused.status_code == 409
    assert json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))["version"] == "1.0.0"

    updated = api.post(
        "/api/webui/plugins/install-git",
        json={"repository_url": "https://github.com/example/gitdemo.git", "overwrite": True},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["updated"] is True
    assert json.loads((plugin_dir / "_manifest.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert (plugin_dir / "config.toml").read_text(encoding="utf-8") == "user_key = 'keep'\n"
    assert (plugin_dir / "config_back" / "prev.toml").read_text(encoding="utf-8") == "bak = true\n"
    assert (plugin_dir / "data" / "store.json").read_text(encoding="utf-8") == '{"n": 1}'
    assert not (plugin_dir / "stale.py").exists()
    cast(AsyncMock, manager.reload_plugins_globally).assert_awaited_once_with(
        ["example.gitdemo"], reason="git_install_update"
    )


def test_install_git_rejects_builtin_invalid_manifest_and_cleans_staging(
    git_client: Dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api: TestClient = git_client["api"]
    root: Path = git_client["root"]
    builtin_root: Path = git_client["builtin_root"]
    manager: PluginRuntimeManager = git_client["manager"]

    builtin_dir = builtin_root / "core_builtin"
    builtin_dir.mkdir()
    _write_plugin_files(builtin_dir, plugin_id="core.builtin", version="1.0.0")
    asyncio.run(manager._plugin_catalog.refresh())

    mode = "builtin"

    async def fake_git(cmd: List[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        target = Path(cmd[-1])
        if mode == "builtin":
            _write_plugin_files(target, plugin_id="core.builtin", version="1.1.0")
        else:
            _write_plugin_files(target, plugin_id="example.broken", with_entrypoint=False)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mirror_service, "_run_git_process", fake_git)

    builtin_resp = api.post(
        "/api/webui/plugins/install-git",
        json={"repository_url": "https://github.com/example/builtin.git", "overwrite": True},
    )
    assert builtin_resp.status_code == 403
    assert list((root / ".update_tmp").iterdir()) == []

    mode = "missing_entry"
    invalid_resp = api.post(
        "/api/webui/plugins/install-git",
        json={"repository_url": "https://github.com/example/broken.git"},
    )
    assert invalid_resp.status_code == 400
    assert list((root / ".update_tmp").iterdir()) == []


def test_plugin_catalog_filters_non_http_and_credential_git_remotes(tmp_path: Path) -> None:
    http_repo = tmp_path / "http_repo"
    http_repo.mkdir()
    (http_repo / ".git").mkdir()
    (http_repo / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/u/r.git\n', encoding="utf-8"
    )
    (http_repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/v2\n", encoding="utf-8")
    assert _read_git_info(http_repo) == {"remote_url": "https://github.com/u/r.git", "branch": "feat/v2"}

    detached = tmp_path / "detached"
    detached.mkdir()
    (detached / ".git").mkdir()
    (detached / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = http://localhost:3000/u/r.git\n', encoding="utf-8"
    )
    (detached / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    assert _read_git_info(detached) == {"remote_url": "http://localhost:3000/u/r.git"}

    for bad_remote in (
        "git@github.com:u/r.git",
        "file:///tmp/local",
        "https://user:secret@github.com/u/r.git",
        "https://github.com/u/r.git?token=x",
    ):
        (http_repo / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {bad_remote}\n', encoding="utf-8")
        assert _read_git_info(http_repo) is None

    entry = PluginCatalogEntry(
        "demo", http_repo, {"id": "demo", "name": "Demo", "version": "1.0.0"}, False, True, "", None
    )
    assert entry.git_info is None


def test_direct_update_bypasses_cnb_mirror_and_reads_current_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market_sources, "download_source", lambda: GitSource.select("cnb"))
    repo = tmp_path / "plugin"
    repo.mkdir()
    _write_plugin_files(repo, remote_url="https://github.com/custom/unofficial.git", branch="dev")

    seen: List[List[str]] = []

    async def fake_git(cmd: List[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        del cwd
        seen.append(cmd)
        if cmd[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(cmd, 0, "https://github.com/custom/unofficial.git\n", "")
        if cmd[:3] == ["git", "symbolic-ref", "--short"]:
            return subprocess.CompletedProcess(cmd, 0, "dev\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mirror_service, "_run_git_process", fake_git)

    ref = asyncio.run(mirror_service.fetch_repository_updates(repo, branch="", remote_url=None, direct=True))

    assert ref == "FETCH_HEAD"
    fetch_cmd = seen[-1]
    assert fetch_cmd == [
        "git",
        "fetch",
        "--no-tags",
        "--",
        "https://github.com/custom/unofficial.git",
        "refs/heads/dev",
    ]
    assert not any(cmd[:3] == ["git", "remote", "set-url"] for cmd in seen)


def test_clone_repository_places_double_dash_before_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = AsyncMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(mirror_service, "_run_git_process", run)
    target = tmp_path / "repo"

    result = asyncio.run(
        mirror_service.clone_repository(
            "example",
            "demo",
            target,
            branch="dev",
            custom_url="https://github.com/example/demo.git",
        )
    )

    assert result["success"] is True
    assert run.call_args.args[0] == [
        "git",
        "clone",
        "-b",
        "dev",
        "--",
        "https://github.com/example/demo.git",
        str(target),
    ]
