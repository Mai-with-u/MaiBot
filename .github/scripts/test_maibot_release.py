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
