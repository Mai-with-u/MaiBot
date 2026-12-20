from pathlib import Path
from unittest.mock import patch

import json
import pytest
import subprocess
import sys

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _make_source_repo(tmp_path: Path, version: str, dashboard_spec: str, changelog_text: str) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        f'[project]\nname = "MaiBot"\nversion = "{version}"\ndependencies = [\n  "maibot-dashboard{dashboard_spec}",\n]\n',
        encoding="utf-8",
    )
    (source / "changelogs").mkdir()
    (source / "changelogs" / "changelog.md").write_text(changelog_text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=source, check=True)
    return source


def test_prepare_rejects_prerelease_by_default(tmp_path: Path) -> None:
    import maibot_release as release

    source = _make_source_repo(tmp_path, "1.5.0rc1", "==1.11.0.dev20261206001", "# [1.5.0rc1]\n\n- RC test\n")
    with pytest.raises(ValueError, match="正式版本号"):
        release.prepare(source, tmp_path / "out", "1.5.0rc1")


def test_prepare_allows_pep440_prerelease_when_enabled(tmp_path: Path) -> None:
    import maibot_release as release

    source = _make_source_repo(tmp_path, "1.5.0rc1", "==1.11.0.dev20261206001", "# [1.5.0rc1]\n\n- RC test\n")
    dest = tmp_path / "out"
    with patch.object(
        release, "pypi_files", return_value={"maibot_dashboard-1.11.0.dev20261206001-py3-none-any.whl": "abc"}
    ):
        release.prepare(source, dest, "1.5.0rc1", allow_prerelease=True)

    manifest = json.loads((dest / "release.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.5.0rc1"
    assert manifest["tag"] == "v1.5.0rc1"
    assert manifest["prerelease"] is True
    assert "RC test" in (dest / "notes.md").read_text(encoding="utf-8")


def test_prepare_still_rejects_prerelease_dashboard_for_stable_release(tmp_path: Path) -> None:
    import maibot_release as release

    source = _make_source_repo(tmp_path, "1.5.0", "==1.11.0.dev20261206001", "# [1.5.0]\n\n- Stable\n")
    with pytest.raises(ValueError, match="Dashboard 正式版本"):
        release.prepare(source, tmp_path / "out", "1.5.0", allow_prerelease=True)


def test_publish_recovery_skips_validation_runs_and_honors_explicit_run(monkeypatch: pytest.MonkeyPatch) -> None:
    import maibot_release as release

    repo = "Mai-with-u/MaiBot"
    monkeypatch.setattr(release, "pypi_files", lambda *args: {"wheel": "digest"})

    def gh(args, *, text):
        if "artifacts?" in args[-1]:
            return json.dumps(
                [
                    {
                        "artifacts": [
                            {"name": "maibot-1.2.3", "created_at": str(i), "workflow_run": {"id": i, "head_sha": "abc"}}
                            for i in (1, 2, 3)
                        ]
                    }
                ]
            )
        run_id = args[-1].split("/")[-1]
        return json.dumps(
            {
                "path": ".github/workflows/publish-maibot.yml",
                "head_repository": {"full_name": repo if run_id != "3" else "fork/MaiBot"},
                "event": "workflow_dispatch",
                "display_title": "Publish MaiBot 1.2.3 (validate)"
                if run_id == "2"
                else "Publish MaiBot 1.2.3 (publish)",
            }
        )

    monkeypatch.setattr(release.subprocess, "check_output", gh)
    assert release.find_recoverable_run_id(repo, "1.2.3", expected_commit="abc") == "1"
    assert release.find_recoverable_run_id(repo, "1.2.3", requested_run="1") == "1"
    for run in ("2", "3"):
        with pytest.raises(ValueError, match="not a MaiBot publishing run"):
            release.find_recoverable_run_id(repo, "1.2.3", requested_run=run)


def test_prepare_webui_pkg_creates_expected_layout_and_cleans_stale_files(tmp_path: Path) -> None:
    import maibot_release as release

    dist_dir = tmp_path / "dashboard" / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")
    (dist_dir / "assets" / "app.js").write_text("console.log('ok')\n", encoding="utf-8")

    out_dir = tmp_path / ".webui_dist_pkg"
    out_dir.mkdir()
    (out_dir / "stale.txt").write_text("old", encoding="utf-8")

    release.prepare_webui_pkg("1.10.12.dev2026121542", dist_dir, out_dir)

    assert not (out_dir / "stale.txt").exists()
    pyproject_text = (out_dir / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "maibot-dashboard"' in pyproject_text
    assert 'version = "1.10.12.dev2026121542"' in pyproject_text
    assert 'license = "GPL-3.0-only"' in pyproject_text
    assert (out_dir / "README.md").read_text(encoding="utf-8").startswith("# MaiBot WebUI Dist")
    assert "get_dist_path" in (out_dir / "maibot_dashboard" / "__init__.py").read_text(encoding="utf-8")
    assert 'Path(__file__).parent / "dist"' in (out_dir / "maibot_dashboard" / "resources.py").read_text(
        encoding="utf-8"
    )
    assert (out_dir / "maibot_dashboard" / "dist" / "index.html").read_text(encoding="utf-8") == "<html>ok</html>\n"
    assert (out_dir / "maibot_dashboard" / "dist" / "assets" / "app.js").exists()

    with pytest.raises(FileNotFoundError):
        release.prepare_webui_pkg("1.10.12", tmp_path / "missing-dist", out_dir)
