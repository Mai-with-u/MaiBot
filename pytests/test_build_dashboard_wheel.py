from pathlib import Path
from typing import Dict

import importlib.util
import pytest
import subprocess
import sys
import zipfile


def _load_builder_module():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "build_dashboard_wheel.py"
    spec = importlib.util.spec_from_file_location("build_dashboard_wheel", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_metadata(tmp_path: Path, dep_spec: str, pkg_version: str) -> Dict[str, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nname = "MaiBot"\nversion = "1.4.10"\ndependencies = [\n  "{dep_spec}",\n]\n',
        encoding="utf-8",
    )
    pkg_json = tmp_path / "package.json"
    pkg_json.write_text(f'{{"name": "maibot-dashboard", "version": "{pkg_version}"}}\n', encoding="utf-8")
    return {"pyproject": pyproject, "package_json": pkg_json}


def test_resolve_wheel_version_uses_package_json_for_dev_range_and_exact_pin_for_eq(tmp_path: Path) -> None:
    builder = _load_builder_module()

    dev_files = _write_metadata(tmp_path / "dev_case", "maibot-dashboard>=1.10.9.dev0", "1.10.10")
    assert builder.resolve_wheel_version(dev_files["pyproject"], dev_files["package_json"]) == "1.10.10"

    stable_files = _write_metadata(tmp_path / "stable_case", "maibot-dashboard==1.10.10", "1.10.10")
    assert builder.resolve_wheel_version(stable_files["pyproject"], stable_files["package_json"]) == "1.10.10"

    pre_files = _write_metadata(tmp_path / "pre_case", "maibot-dashboard==1.10.10.dev20261206633", "1.10.10")
    assert builder.resolve_wheel_version(pre_files["pyproject"], pre_files["package_json"]) == "1.10.10.dev20261206633"


def test_build_wheel_creates_valid_installable_wheel(tmp_path: Path) -> None:
    builder = _load_builder_module()

    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html><body>MaiBot WebUI</body></html>", encoding="utf-8")
    (dist_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    out_dir = tmp_path / "wheels"
    wheel_path = builder.build_wheel(dist_dir, out_dir, "1.10.10")
    assert wheel_path.name == "maibot_dashboard-1.10.10-py3-none-any.whl"
    assert wheel_path.is_file()

    with zipfile.ZipFile(wheel_path) as archive:
        names = set(archive.namelist())
        assert "maibot_dashboard/__init__.py" in names
        assert "maibot_dashboard/resources.py" in names
        assert "maibot_dashboard/dist/index.html" in names
        assert "maibot_dashboard/dist/assets/app.js" in names
        assert "maibot_dashboard-1.10.10.dist-info/METADATA" in names
        assert "maibot_dashboard-1.10.10.dist-info/WHEEL" in names
        assert "maibot_dashboard-1.10.10.dist-info/RECORD" in names

    venv_dir = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv_dir)], check=True)
    venv_python = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run(
        ["uv", "pip", "install", "--python", str(venv_python), "--no-deps", "--offline", str(wheel_path)],
        check=True,
    )
    check = subprocess.run(
        [
            str(venv_python),
            "-c",
            (
                "import importlib.metadata, maibot_dashboard; "
                "p = maibot_dashboard.get_dist_path(); "
                "assert (p / 'index.html').is_file(); "
                "assert importlib.metadata.version('maibot-dashboard') == '1.10.10'"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0


def test_build_wheel_rejects_missing_index_html(tmp_path: Path) -> None:
    builder = _load_builder_module()

    empty_dist = tmp_path / "empty_dist"
    empty_dist.mkdir()
    with pytest.raises(ValueError, match="index.html"):
        builder.build_wheel(empty_dist, tmp_path / "out", "1.10.10")
