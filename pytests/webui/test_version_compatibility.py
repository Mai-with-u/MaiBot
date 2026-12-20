from pathlib import Path

import pytest

from src.webui.version_compatibility import (
    compare_versions,
    get_webui_version_compatibility,
    read_local_webui_version,
    read_required_webui_version,
)


def _write_project_files(
    project_root: Path,
    *,
    main_program_version: str = "1.2.3",
    required_webui_version: str = "2.0.0.dev10",
    local_webui_version: str = "2.0.0.dev10",
    dashboard_requirement: str | None = None,
) -> None:
    requirement = dashboard_requirement or f"maibot-dashboard>={required_webui_version}"
    (project_root / "dashboard").mkdir()
    (project_root / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                'name = "MaiBot"',
                f'version = "{main_program_version}"',
                f'dependencies = ["{requirement}"]',
            ]
        ),
        encoding="utf-8",
    )
    (project_root / "dashboard" / "package.json").write_text(
        f'{{"name":"maibot-dashboard","version":"{local_webui_version}"}}',
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("1.6.0.dev9", "1.6.0.dev10", -1),
        ("1.6.0.dev10", "1.6.0.dev10", 0),
        ("1.6.0.dev11", "1.6.0.dev10", 1),
        ("1.6.0", "1.6.0.dev10", 1),
        ("1.6.0a1.dev1", "1.6.0a1", -1),
        ("1.6.0a1", "1.6.0a1.post1", -1),
        ("1.10.12-rc.1", "1.10.12rc1", 0),
        ("1.10.12-rc.1", "1.10.12", -1),
        ("1.6", "1.6.0", 0),
        ("2.0.0", "1.99.99", 1),
    ],
)
def test_compare_versions(left: str, right: str, expected: int) -> None:
    assert compare_versions(left, right) == expected


@pytest.mark.parametrize(
    "dashboard_requirement",
    [
        "maibot-dashboard>=2.0.0.dev10",
        "maibot-dashboard >= 2.0.0.dev10",
        "maibot-dashboard==2.0.0.dev10",
        "maibot-dashboard == 2.0.0.dev10",
    ],
)
def test_read_webui_versions_from_project_files(
    tmp_path: Path,
    dashboard_requirement: str,
) -> None:
    _write_project_files(tmp_path, dashboard_requirement=dashboard_requirement)

    assert read_required_webui_version(tmp_path) == "2.0.0.dev10"
    assert read_local_webui_version(tmp_path) == "2.0.0.dev10"


@pytest.mark.parametrize(
    ("webui_version", "expected_status"),
    [
        ("2.0.0.dev9", "webui_outdated"),
        ("2.0.0.dev10", "webui_outdated"),
        ("2.0.0.dev11", "webui_outdated"),
        ("2.0.0", "compatible"),
        ("2.0", "compatible"),
        ("2.0.1", "main_program_outdated"),
    ],
)
def test_get_webui_version_compatibility_distinguishes_update_target(
    tmp_path: Path,
    webui_version: str,
    expected_status: str,
) -> None:
    _write_project_files(tmp_path, required_webui_version="2.0.0")

    compatibility = get_webui_version_compatibility(webui_version, tmp_path)

    assert compatibility.status == expected_status
    assert compatibility.main_program_version == "1.2.3"
    assert compatibility.webui_version == webui_version
    assert compatibility.required_webui_version == "2.0.0"


@pytest.mark.parametrize("required_version", ["2.0.0.dev10", "2.0.0a1", "2.0.0b1", "2.0.0rc1"])
@pytest.mark.parametrize("webui_version", ["1.9.0", "2.0.0", "2.1.0"])
def test_prerelease_requirement_skips_mismatch(
    tmp_path: Path, required_version: str, webui_version: str,
) -> None:
    _write_project_files(tmp_path, required_webui_version=required_version)

    assert get_webui_version_compatibility(webui_version, tmp_path).status == "compatible"


def test_read_required_webui_version_rejects_missing_dependency(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "MaiBot"\nversion = "1.2.3"\ndependencies = []\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="maibot-dashboard"):
        read_required_webui_version(tmp_path)


def test_compare_versions_accepts_hyphen_prerelease_and_rejects_invalid() -> None:
    assert compare_versions("1.10.12-rc.1", "1.10.11") == 1
    with pytest.raises(ValueError, match="不支持的版本号格式"):
        compare_versions("not-a-version", "1.0.0")
