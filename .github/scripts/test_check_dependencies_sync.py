from pathlib import Path
from typing import List

import sys

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _write_files(tmp_path: Path, pyproject_deps: List[str], requirements_lines: List[str]) -> tuple[Path, Path]:
    deps_block = ",\n".join(f'    "{dep}"' for dep in pyproject_deps)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nname = "MaiBot"\nversion = "1.0.0"\ndependencies = [\n{deps_block}\n]\n',
        encoding="utf-8",
    )
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("\n".join(requirements_lines) + "\n", encoding="utf-8")
    return pyproject, requirements


def test_compare_dependencies_passes_when_in_sync_with_comments_and_reordering(tmp_path: Path) -> None:
    import check_dependencies_sync

    pyproject, requirements = _write_files(
        tmp_path,
        [
            "Babel>=2.17.0",
            "httpx[socks]",
            "pywebview>=6.2,<7; sys_platform == 'win32'",
            "pydantic >= 2.11.7",
        ],
        [
            "# runtime dependencies",
            "",
            "pydantic>=2.11.7",
            "babel>=2.17.0",
            "pywebview<7,>=6.2; sys_platform == 'win32'",
            "httpx[socks]  # proxy support",
        ],
    )

    only_pyproject, only_requirements = check_dependencies_sync.compare_dependencies(pyproject, requirements)

    assert only_pyproject == []
    assert only_requirements == []
    assert check_dependencies_sync.main(["--pyproject", str(pyproject), "--requirements", str(requirements)]) == 0


def test_compare_dependencies_detects_missing_requirement(tmp_path: Path) -> None:
    import check_dependencies_sync

    pyproject, requirements = _write_files(
        tmp_path,
        ["fastapi>=0.116.0", "uvicorn>=0.35.0"],
        ["fastapi>=0.116.0"],
    )

    only_pyproject, only_requirements = check_dependencies_sync.compare_dependencies(pyproject, requirements)

    assert only_pyproject == ["uvicorn>=0.35.0"]
    assert only_requirements == []
    assert check_dependencies_sync.main(["--pyproject", str(pyproject), "--requirements", str(requirements)]) == 1


def test_compare_dependencies_detects_version_mismatch(tmp_path: Path) -> None:
    import check_dependencies_sync

    pyproject, requirements = _write_files(
        tmp_path,
        ["fastapi>=0.116.0"],
        ["fastapi>=0.115.0"],
    )

    only_pyproject, only_requirements = check_dependencies_sync.compare_dependencies(pyproject, requirements)

    assert only_pyproject == ["fastapi>=0.116.0"]
    assert only_requirements == ["fastapi>=0.115.0"]
    assert check_dependencies_sync.main(["--pyproject", str(pyproject), "--requirements", str(requirements)]) == 1


def test_compare_dependencies_detects_extra_requirement_and_marker_mismatch(tmp_path: Path) -> None:
    import check_dependencies_sync

    pyproject, requirements = _write_files(
        tmp_path,
        ["pywebview>=6.2,<7; sys_platform == 'win32'"],
        [
            "pywebview>=6.2,<7; sys_platform == 'linux'",
            "requests>=2.32.0",
        ],
    )

    only_pyproject, only_requirements = check_dependencies_sync.compare_dependencies(pyproject, requirements)

    assert len(only_pyproject) == 1
    assert len(only_requirements) == 2
    assert check_dependencies_sync.main(["--pyproject", str(pyproject), "--requirements", str(requirements)]) == 1


def test_compare_dependencies_rejects_duplicate_entries(tmp_path: Path) -> None:
    import check_dependencies_sync

    pyproject, requirements = _write_files(
        tmp_path,
        ["fastapi>=0.116.0"],
        ["fastapi>=0.116.0", "FastAPI>=0.116.0"],
    )

    with pytest.raises(ValueError, match="重复"):
        check_dependencies_sync.compare_dependencies(pyproject, requirements)
