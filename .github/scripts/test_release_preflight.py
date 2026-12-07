from pathlib import Path
from unittest.mock import patch

from packaging.version import Version

import pytest
import subprocess
import sys

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _init_repo(tmp_path: Path, *, main_ver: str, dev_ver: str, main_webui: str, dev_webui: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)

    (repo / "dashboard").mkdir()
    (repo / "changelogs").mkdir()
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "MaiBot"\nversion = "{main_ver}"\ndependencies = [\n  "maibot-dashboard=={main_webui}",\n]\n',
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text(f"maibot-dashboard=={main_webui}\n", encoding="utf-8")
    (repo / "dashboard/package.json").write_text(
        f'{{"name": "maibot-dashboard", "version": "{main_webui}"}}\n', encoding="utf-8"
    )
    (repo / "changelogs/changelog.md").write_text(
        f"# 更新日志\n\n# [{main_ver}] - 2026-11-29\n\n- init\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "main release"], cwd=repo, check=True)
    subprocess.run(["git", "tag", f"v{main_ver}"], cwd=repo, check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)

    subprocess.run(["git", "checkout", "-q", "-b", "dev"], cwd=repo, check=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "MaiBot"\nversion = "{dev_ver}"\ndependencies = [\n  "maibot-dashboard>={main_webui}.dev0",\n]\n',
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text(f"maibot-dashboard>={main_webui}.dev0\n", encoding="utf-8")
    (repo / "dashboard/package.json").write_text(
        f'{{"name": "maibot-dashboard", "version": "{dev_webui}"}}\n', encoding="utf-8"
    )
    (repo / "changelogs/changelog.md").write_text(
        f"# 更新日志\n\n# [{dev_ver}] - 2026-12-07\n\n- feat: next\n\n# [{main_ver}] - 2026-11-29\n\n- init\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "dev bump"], cwd=repo, check=True)
    return repo


def test_preflight_blocks_already_released_version(tmp_path: Path) -> None:
    import release_preflight as preflight
    import release_version as rv

    repo = _init_repo(tmp_path, main_ver="1.4.9", dev_ver="1.4.9", main_webui="1.10.9", dev_webui="1.10.10")
    maibot_pypi = rv.PyPIReleaseIndex("maibot", {Version("1.4.9")}, (Version("1.4.9"),))
    dash_pypi = rv.PyPIReleaseIndex("maibot-dashboard", {Version("1.10.9")}, (Version("1.10.9"),))

    with patch.object(preflight, "fetch_pypi_versions", side_effect=[maibot_pypi, dash_pypi]):
        with pytest.raises(ValueError, match="已"):
            preflight.run_preflight(repo, check_build=False)


def test_preflight_passes_for_clean_next_version(tmp_path: Path) -> None:
    import release_preflight as preflight
    import release_version as rv

    repo = _init_repo(tmp_path, main_ver="1.4.9", dev_ver="1.4.10", main_webui="1.10.9", dev_webui="1.10.10")
    maibot_pypi = rv.PyPIReleaseIndex("maibot", {Version("1.4.9")}, (Version("1.4.9"),))
    dash_pypi = rv.PyPIReleaseIndex("maibot-dashboard", {Version("1.10.9")}, (Version("1.10.9"),))

    with patch.object(preflight, "fetch_pypi_versions", side_effect=[maibot_pypi, dash_pypi]):
        preflight.run_preflight(repo, check_build=False)


def test_preflight_blocks_stale_webui_when_dashboard_changed(tmp_path: Path) -> None:
    import release_preflight as preflight
    import release_version as rv

    repo = _init_repo(tmp_path, main_ver="1.4.9", dev_ver="1.4.10", main_webui="1.10.9", dev_webui="1.10.9")
    (repo / "dashboard/extra.txt").write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "edit dashboard"], cwd=repo, check=True)

    maibot_pypi = rv.PyPIReleaseIndex("maibot", {Version("1.4.9")}, (Version("1.4.9"),))
    dash_pypi = rv.PyPIReleaseIndex("maibot-dashboard", {Version("1.10.9")}, (Version("1.10.9"),))

    with patch.object(preflight, "fetch_pypi_versions", side_effect=[maibot_pypi, dash_pypi]):
        with pytest.raises(ValueError, match="PyPI 不允许覆盖已发布包"):
            preflight.run_preflight(repo, check_build=False)
