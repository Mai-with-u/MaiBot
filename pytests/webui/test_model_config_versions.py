from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import hashlib

import pytest

from src.config.shared_models import CATALOG_VERSION, SHARED_MODELS_ENV
from src.host.registry import Registry
from src.webui.routers import config as config_routes


def _write_model_config(path: Path, model_name: str) -> None:
    path.write_text(
        f"""
[inner]
version = "1.17.6"

[[api_providers]]
name = "openai"
base_url = "https://api.openai.com/v1"
api_key = "sk-test"
client_type = "openai"

[[models]]
name = "{model_name}"
model_identifier = "{model_name}"
api_provider = "openai"
""".strip(),
        encoding="utf-8",
    )


@pytest.fixture()
def model_config_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(SHARED_MODELS_ENV, raising=False)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    active_path = config_dir / "model_config.toml"
    _write_model_config(active_path, "active-model")

    reload_calls: list[list[str]] = []

    class FakeConfigManager:
        model_config_path = active_path.resolve()

        async def reload_config(self, changed_scopes=None) -> bool:
            reload_calls.append(list(changed_scopes or []))
            return True

    monkeypatch.setattr(config_routes, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(config_routes, "config_manager", FakeConfigManager())
    return SimpleNamespace(config_dir=config_dir, active_path=active_path, reload_calls=reload_calls)


@pytest.mark.parametrize("task", ["embedding", "image_embedding"])
def test_blank_embedding_model_is_rejected_before_save(model_config_workspace, task: str) -> None:
    config = config_routes.get_model_config()["config"]
    previous = model_config_workspace.active_path.read_bytes()
    with pytest.raises(ValueError, match="不存在"):
        config_routes._save_effective_model_config({
            "_task_revision": config["_task_revision"],
            "model_task_config": {task: {"model_list": [""]}},
        })
    assert model_config_workspace.active_path.read_bytes() == previous


def test_local_models_are_only_used_without_a_shared_catalog(model_config_workspace, monkeypatch):
    local = config_routes.get_model_config()["config"]
    monkeypatch.setenv(SHARED_MODELS_ENV, str(model_config_workspace.config_dir / "missing.toml"))
    shared = config_routes.get_model_config()["config"]
    assert local["models"][0]["name"] == "active-model"
    assert shared["models"] == shared["api_providers"] == []
    assert shared["_shared_catalog"] == {"revision": hashlib.sha256(b"").hexdigest()}
    assert local["_shared_catalog"] != shared["_shared_catalog"]


def test_first_provider_can_be_saved_to_an_empty_catalog(model_config_workspace, monkeypatch, tmp_path):
    registry = Registry(tmp_path)
    registry.create()
    registry.add_bot("current", tmp_path, initialization="initialized", owned=True)
    path = tmp_path / "host" / "model_catalog.toml"
    path.write_text(f'[inner]\nversion = "{CATALOG_VERSION}"\n', encoding="utf-8")
    monkeypatch.setenv(SHARED_MODELS_ENV, str(path))
    config = config_routes.get_model_config()["config"]
    assert config["api_providers"] == config["models"] == []
    providers = [{"name": "first", "base_url": "https://first.test/v1"}]
    config_routes._save_effective_model_config({"api_providers": providers}, config["_shared_catalog"]["revision"])
    saved = config_routes.get_model_config()["config"]
    assert saved["api_providers"] == providers
    assert saved["models"] == []


def test_model_content_and_revision_use_the_same_snapshot(model_config_workspace, monkeypatch):
    catalog = model_config_workspace.config_dir / "catalog.toml"
    monkeypatch.setenv(SHARED_MODELS_ENV, str(catalog))
    old = (
        f'[inner]\nversion = "{CATALOG_VERSION}"\n[[api_providers]]\nname = "Fake"\n'
        '[[models]]\nname = "old"\nmodel_type = "llm"\nmodel_identifier = "chat"\napi_provider = "Fake"\n'
    ).encode()
    catalog.write_bytes(old)
    read_bytes = Path.read_bytes
    reads = 0

    def replace_after_read(path: Path) -> bytes:
        nonlocal reads
        content = read_bytes(path)
        if path == catalog:
            reads += 1
            catalog.write_bytes(old.replace(b"old", b"new"))
        return content

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    config = config_routes.get_model_config()["config"]
    assert config["models"][0]["name"] == "old"
    revision = config["_shared_catalog"]["revision"]
    assert revision == hashlib.sha256(old).hexdigest()
    with pytest.raises(config_routes.HTTPException) as stale:
        config_routes._save_effective_model_config(config, revision)
    assert stale.value.status_code == 409
    assert reads == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_model_edits_preserve_task_versions_and_migrate_references(
    shared: bool, model_config_workspace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    active = model_config_workspace.active_path
    catalog = (
        '[[api_providers]]\nname = "Fake"\nbase_url = "https://saved.test/v1"\n'
        '[[models]]\nname = "chat"\nmodel_type = "llm"\nmodel_identifier = "remote"\napi_provider = "Fake"\n'
    )
    if shared:
        registry = Registry(tmp_path)
        registry.create()
        registry.add_bot("current", tmp_path, initialization="initialized", owned=True)
        path = tmp_path / "host" / "model_catalog.toml"
        path.write_text(f'[inner]\nversion = "{CATALOG_VERSION}"\n' + catalog, encoding="utf-8")
        monkeypatch.setenv(SHARED_MODELS_ENV, str(path))
    active.write_text(
        '[inner]\nversion = "1.17.6"\n'
        + ("" if shared else catalog)
        + '[model_task_config.replyer]\nmodel_list = ["chat"]\ntemperature = 0.4\n',
        encoding="utf-8",
    )
    before = config_routes.get_model_config()["config"]
    for unversioned in ({"api_providers": []}, {"model_task_config": {"replyer": {"temperature": 0.2}}}):
        with pytest.raises(config_routes.HTTPException) as missing:
            await config_routes.update_model_config(unversioned)
        assert missing.value.status_code == 400
    assert config_routes.get_model_config()["config"] == before
    task_save = await config_routes.update_model_config(
        {"model_task_config": {"replyer": {"temperature": 0.9}}, "_task_revision": before["_task_revision"]}
    )
    before["models"][0]["price_in"] = 1.25
    price_save = await config_routes.update_model_config(
        {"models": before["models"]}, catalog_revision=task_save["catalog_revision"]
    )
    current = config_routes.get_model_config()["config"]
    assert current["_shared_catalog"]["revision"] == price_save["catalog_revision"]
    with pytest.raises(config_routes.HTTPException) as stale_models:
        await config_routes.update_model_config(
            {"models": before["models"]}, catalog_revision=task_save["catalog_revision"]
        )
    assert stale_models.value.status_code == 409
    assert current["model_task_config"]["replyer"] == {"model_list": ["chat"], "temperature": 0.9}
    assert current["_task_revision"] == task_save["task_revision"]
    with pytest.raises(config_routes.HTTPException) as error:
        await config_routes.update_model_config(
            {"model_task_config": {"replyer": {"temperature": 0.3}}, "_task_revision": before["_task_revision"]}
        )
    assert error.value.status_code == 409
    # 其他窗口修改价格后，分工独立保存，同时按现有模型目录检查引用。
    await config_routes.update_model_config(
        {"model_task_config": {"replyer": {"temperature": 0.5}}, "_task_revision": current["_task_revision"]},
        catalog_revision=task_save["catalog_revision"],
    )
    after_task = config_routes.get_model_config()["config"]
    assert after_task["model_task_config"]["replyer"]["temperature"] == 0.5
    assert after_task["models"][0]["price_in"] == 1.25
    assert after_task["_shared_catalog"] == current["_shared_catalog"]
    with pytest.raises(config_routes.HTTPException, match="missing"):
        await config_routes.update_model_config(
            {"model_task_config": {"replyer": {"model_list": ["missing"]}}, "_task_revision": after_task["_task_revision"]},
            catalog_revision=task_save["catalog_revision"],
        )
    current["models"][0]["name"] = "new"
    await config_routes.update_model_config(
        {"models": current["models"], "_model_renames": {"chat": "new"}},
        catalog_revision=current["_shared_catalog"]["revision"],
    )
    saved = config_routes.get_model_config()["config"]
    assert saved["model_task_config"]["replyer"] == {"model_list": ["new"], "temperature": 0.5}
    assert "_model_renames" not in saved


def test_model_versions_read_each_file_once(model_config_workspace, monkeypatch):
    active = model_config_workspace.active_path
    catalog = active.parent / "catalog.toml"
    catalog.write_text(f'[inner]\nversion = "{CATALOG_VERSION}"\n', encoding="utf-8")
    monkeypatch.setenv(SHARED_MODELS_ENV, str(catalog))
    versions_dir = active.parent / "versions" / "model"
    versions_dir.mkdir(parents=True)
    saved = versions_dir / "saved.toml"
    saved.write_bytes(active.read_bytes())
    broken = versions_dir / "broken.toml"
    broken.write_text("[broken", encoding="utf-8")
    manifest = versions_dir / "manifest.json"
    manifest.write_text('{"active_label":"当前","versions":[{"id":"saved","label":"备用"}]}', encoding="utf-8")
    reads: Counter[Path] = Counter()
    open_file = Path.open

    def count_reads(path: Path, *args, **kwargs):
        reads[path] += 1
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_reads)
    response = config_routes.list_model_config_versions()
    by_id = {version.id: version for version in response.versions}
    assert response.active_version.label == "当前"
    assert by_id["saved"].label == "备用"
    assert by_id["saved"].valid and by_id["saved"].inner_config_version == "1.17.6"
    assert not by_id["broken"].valid and by_id["broken"].error
    assert [reads[path] for path in (active, saved, broken, catalog, manifest)] == [1, 1, 1, 1, 1]


@pytest.mark.asyncio
async def test_create_and_list_model_config_version(model_config_workspace) -> None:
    response = config_routes.create_model_config_version(
        config_routes.ModelConfigVersionCreateRequest(label="测试副本")
    )

    assert response.success is True
    assert response.version.label == "测试副本"
    assert response.version.active is False

    versions_response = config_routes.list_model_config_versions()

    assert versions_response.active_version.active is True
    assert versions_response.active_version.label == "默认配置"
    assert versions_response.versions[0].id == response.version.id
    assert versions_response.versions[0].label == "测试副本"
    assert (model_config_workspace.config_dir / "versions" / "model" / f"{response.version.id}.toml").exists()


def test_concurrent_model_version_edits_preserve_both_labels(model_config_workspace, monkeypatch) -> None:
    first, second = [
        config_routes.create_model_config_version(config_routes.ModelConfigVersionCreateRequest(label=label)).version.id
        for label in ("副本一", "副本二")
    ]
    original_write = config_routes._write_model_version_manifest
    first_held, release_first, second_started, second_committing = Event(), Event(), Event(), Event()

    def hold_first_write(manifest):
        labels = {version["label"] for version in manifest["versions"]}
        if "更新一" in labels and not first_held.is_set():
            first_held.set()
            assert release_first.wait(5)
        if "更新二" in labels:
            second_committing.set()
        original_write(manifest)

    def update_second():
        second_started.set()
        return config_routes.update_model_config_version(second, config_routes.ModelConfigVersionUpdateRequest(label="更新二"))

    monkeypatch.setattr(config_routes, "_write_model_version_manifest", hold_first_write)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_update = executor.submit(
            config_routes.update_model_config_version, first, config_routes.ModelConfigVersionUpdateRequest(label="更新一"),
        )
        try:
            assert first_held.wait(5)
            second_update = executor.submit(update_second)
            assert second_started.wait(5)
            assert not second_committing.wait(0.2)
        finally:
            release_first.set()
        first_update.result()
        second_update.result()

    assert {item.label for item in config_routes.list_model_config_versions().versions} == {"更新一", "更新二"}


@pytest.mark.parametrize("contents", [b"{broken", b"\xff", b"[]"])
def test_delete_model_config_version_with_corrupt_manifest(model_config_workspace, contents: bytes) -> None:
    first, second = [
        config_routes.create_model_config_version(config_routes.ModelConfigVersionCreateRequest(label=label)).version.id
        for label in ("副本一", "副本二")
    ]
    versions_dir = model_config_workspace.config_dir / "versions" / "model"
    (versions_dir / "manifest.json").write_bytes(contents)

    assert config_routes.delete_model_config_version(first)["success"] is True
    assert not (versions_dir / f"{first}.toml").exists()
    (backup,) = versions_dir.glob("manifest.json.corrupt-*")
    assert backup.read_bytes() == contents
    assert [(item.id, item.label) for item in config_routes.list_model_config_versions().versions] == [(second, second)]


def test_list_model_config_versions_with_corrupt_manifest(model_config_workspace) -> None:
    version = config_routes.create_model_config_version(
        config_routes.ModelConfigVersionCreateRequest(label="备用副本")
    ).version
    versions_dir = model_config_workspace.config_dir / "versions" / "model"
    (versions_dir / "manifest.json").write_bytes(b"{broken")

    assert [(item.id, item.label) for item in config_routes.list_model_config_versions().versions] == [
        (version.id, version.id)
    ]


@pytest.mark.asyncio
async def test_activate_model_config_version_archives_current_and_reloads(model_config_workspace) -> None:
    version_response = config_routes.create_model_config_version(
        config_routes.ModelConfigVersionCreateRequest(label="备用副本")
    )
    _write_model_config(model_config_workspace.active_path, "changed-active-model")

    switch_response = await config_routes.activate_model_config_version(
        version_response.version.id,
        config_routes.ModelConfigVersionSwitchRequest(),
    )

    assert switch_response.success is True
    assert "active-model" in model_config_workspace.active_path.read_text(encoding="utf-8")
    assert model_config_workspace.reload_calls == [["model"]]

    versions_response = config_routes.list_model_config_versions()
    assert versions_response.active_version.label == "备用副本"
    labels = {version.label for version in versions_response.versions}
    assert "备用副本" not in labels
    assert "默认配置" in labels
    assert not (
        model_config_workspace.config_dir / "versions" / "model" / f"{version_response.version.id}.toml"
    ).exists()


@pytest.mark.asyncio
async def test_activate_model_config_version_rejects_invalid_version(model_config_workspace) -> None:
    versions_dir = model_config_workspace.config_dir / "versions" / "model"
    versions_dir.mkdir(parents=True)
    (versions_dir / "broken.toml").write_text("not = [valid", encoding="utf-8")

    with pytest.raises(config_routes.HTTPException) as exc_info:
        await config_routes.activate_model_config_version(
            "broken",
            config_routes.ModelConfigVersionSwitchRequest(),
        )

    assert exc_info.value.status_code == 400
    assert "模型配置副本无效" in str(exc_info.value.detail)
    assert model_config_workspace.reload_calls == []


@pytest.mark.asyncio
async def test_activate_model_config_version_reports_reload_failure(model_config_workspace, monkeypatch) -> None:
    version = config_routes.create_model_config_version(
        config_routes.ModelConfigVersionCreateRequest(label="备用副本")
    ).version

    async def fail_reload(changed_scopes):
        assert changed_scopes == ["model"]
        return False

    monkeypatch.setattr(config_routes.config_manager, "reload_config", fail_reload)
    with pytest.raises(config_routes.HTTPException) as caught:
        await config_routes.activate_model_config_version(version.id, config_routes.ModelConfigVersionSwitchRequest())
    assert caught.value.status_code == 500
    assert "热重载失败" in caught.value.detail
