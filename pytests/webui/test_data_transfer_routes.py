from fastapi import FastAPI
from fastapi.testclient import TestClient
from functools import partial
from pathlib import Path

import os
import pytest
import zipfile

from src.host.registry import Registry
from src.host.transfer_service import TransferService
from src.host.transfer_storage import import_archive

data_transfer: TransferService


def _build_client(monkeypatch, tmp_path: Path) -> TestClient:
    project_root = tmp_path / "project"
    transfer_dir = tmp_path / "transfer"
    for dirname in ("config", "data", "plugins", "logs"):
        (project_root / dirname).mkdir(parents=True)

    global data_transfer
    registry = Registry(tmp_path)
    registry.create()
    bot = registry.add_bot("test", project_root, owned=True, initialization="initialized")
    data_transfer = TransferService(project_root, transfer_dir, "1.3.20")
    data_transfer.apply_import = partial(import_archive, bot, tmp_path / "host", data_transfer)

    app = FastAPI()
    app.include_router(data_transfer.router)
    return TestClient(app)


def test_export_creates_manifest_and_selected_directories(monkeypatch, tmp_path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    project_root = data_transfer._PROJECT_ROOT
    (project_root / "config" / "bot_config_template.toml").write_text("bot = true", encoding="utf-8")
    (project_root / "data" / "MaiBot.db").write_text("db", encoding="utf-8")
    (project_root / "plugins" / "demo" / "plugin.py").parent.mkdir(parents=True)
    (project_root / "plugins" / "demo" / "plugin.py").write_text("print('ok')", encoding="utf-8")
    (project_root / "logs" / "runtime.log").write_text("log", encoding="utf-8")

    response = client.post(
        "/data-transfer/export",
        json={"include_plugins": True, "include_logs": False},
    )
    assert response.status_code == 200
    job_id = response.json()["job_id"]

    status_response = client.get(f"/data-transfer/jobs/{job_id}")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "completed"

    download_response = client.get(f"/data-transfer/export/{job_id}/download")
    assert download_response.status_code == 200
    archive_path = tmp_path / "export.zip"
    archive_path.write_bytes(download_response.content)
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        assert "manifest.json" in names
        assert "config/bot_config_template.toml" in names
        assert "data/MaiBot.db" in names
        assert "plugins/demo/plugin.py" in names
        assert "logs/runtime.log" not in names


def test_export_excludes_a_memorix_runtime_writer_lock(monkeypatch, tmp_path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    project_root = data_transfer._PROJECT_ROOT
    database_path = project_root / "data" / "MaiBot.db"
    lock_path = project_root / "data" / ".a_memorix_runtime_writer.lock"
    database_path.write_text("db", encoding="utf-8")
    lock_path.write_text("locked", encoding="utf-8")
    original_open = Path.open

    def fail_if_lock_is_opened(path: Path, *args, **kwargs):
        if path == lock_path:
            raise PermissionError("模拟 Windows 持锁文件无法读取")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_if_lock_is_opened)

    response = client.post(
        "/data-transfer/export",
        json={"include_plugins": False, "include_logs": False},
    )
    assert response.status_code == 200
    job_id = response.json()["job_id"]

    status_response = client.get(f"/data-transfer/jobs/{job_id}")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "completed"
    assert status_response.json()["manifest"]["parts"]["data"]["file_count"] == 1

    download_response = client.get(f"/data-transfer/export/{job_id}/download")
    assert download_response.status_code == 200
    archive_path = tmp_path / "export-with-runtime-lock.zip"
    archive_path.write_bytes(download_response.content)
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        assert "data/MaiBot.db" in names
        assert "data/.a_memorix_runtime_writer.lock" not in names


@pytest.mark.parametrize("operation", ["scandir", "resolve", "open"])
def test_export_reports_inaccessible_entries(monkeypatch, tmp_path: Path, operation: str) -> None:
    client = _build_client(monkeypatch, tmp_path)
    directory = data_transfer._PROJECT_ROOT / "data" / "nested"
    directory.mkdir()
    source = directory / "data.db"
    source.write_bytes(b"data")
    owner, blocked = (os, directory) if operation == "scandir" else (Path, source)
    original = getattr(owner, operation)

    def denied(path, *args, **kwargs):
        if path == blocked or path == str(blocked):
            raise PermissionError(13, "access denied", str(path))
        return original(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(owner, operation, denied)
        job_id = client.post("/data-transfer/export", json={}).json()["job_id"]

    job = client.get(f"/data-transfer/jobs/{job_id}").json()
    assert job["status"] == "failed"
    assert str(blocked) in job["error"]
    assert job["download_url"] is None
    assert not list(data_transfer._TRANSFER_TEMP_DIR.iterdir())


def test_cancel_export_requests_worker_cleanup(monkeypatch, tmp_path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    job = data_transfer._new_job("export")
    job.status = "running"
    job.message = "正在写入压缩包"

    response = client.post(f"/data-transfer/export/{job.job_id}/cancel")

    assert response.status_code == 200
    assert response.json()["status"] == "running"
    assert response.json()["message"] == "正在取消导出"
    assert data_transfer._jobs[job.job_id].cancel_requested is True


def test_import_rejects_path_traversal(monkeypatch, tmp_path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    archive_path = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "manifest.json",
            '{"format":"maibot-data-archive","format_version":1,"included":["config"]}',
        )
        archive.writestr("../escape.txt", "bad")

    with archive_path.open("rb") as archive_file:
        response = client.post(
            "/data-transfer/import",
            files={"file": ("bad.zip", archive_file, "application/zip")},
            data={"import_config": "true", "import_data": "false"},
        )

    assert response.status_code == 200
    job_id = response.json()["job_id"]
    status_response = client.get(f"/data-transfer/jobs/{job_id}")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "failed"
    assert "非法路径" in status_response.json()["error"]


def test_import_writes_only_selected_parts(monkeypatch, tmp_path) -> None:
    client = _build_client(monkeypatch, tmp_path)
    project_root = data_transfer._PROJECT_ROOT
    archive_path = tmp_path / "maibot-data.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "manifest.json",
            '{"format":"maibot-data-archive","format_version":1,"included":["config","logs"]}',
        )
        archive.writestr("config/imported.toml", "value = 1")
        archive.writestr("logs/imported.log", "log")

    with archive_path.open("rb") as archive_file:
        response = client.post(
            "/data-transfer/import",
            files={"file": ("maibot-data.zip", archive_file, "application/zip")},
            data={"import_config": "true", "import_data": "false", "import_logs": "false"},
        )

    assert response.status_code == 200
    job_id = response.json()["job_id"]
    status_response = client.get(f"/data-transfer/jobs/{job_id}")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "completed"
    assert (project_root / "config" / "imported.toml").read_text(encoding="utf-8") == "value = 1"
    assert not (project_root / "logs" / "imported.log").exists()
