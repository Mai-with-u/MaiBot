from pathlib import Path
import json
import subprocess

import pytest

from check_ruff_format_regressions import _find_unformatted_files, find_format_regressions


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _make_notebook(cell_source: str) -> str:
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {"language_info": {"name": "python"}},
        "cells": [
            {
                "cell_type": "code",
                "id": "a",
                "source": [cell_source],
                "metadata": {},
                "outputs": [],
                "execution_count": None,
            }
        ],
    }
    return json.dumps(notebook)


def test_formatter_reports_files_and_groups_notebook_cells(tmp_path: Path) -> None:
    (tmp_path / "already formatted.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "needs formatting.py").write_text("x=1\n", encoding="utf-8")
    cells = [
        {
            "cell_type": "code",
            "id": name,
            "source": [f"{name}=1\n"],
            "metadata": {},
            "outputs": [],
            "execution_count": None,
        }
        for name in ("a", "b")
    ]
    notebook = {"nbformat": 4, "nbformat_minor": 5, "metadata": {"language_info": {"name": "python"}}, "cells": cells}
    (tmp_path / "examples.ipynb").write_text(json.dumps(notebook), encoding="utf-8")

    assert _find_unformatted_files(tmp_path) == {"needs formatting.py", "examples.ipynb"}


def test_syntax_errors_fail_the_format_check(tmp_path: Path) -> None:
    (tmp_path / "invalid.py").write_text("def invalid(:\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="invalid.py"):
        _find_unformatted_files(tmp_path)


def test_incremental_regressions_distinguish_baseline_dirty_clean_added_and_renamed(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")

    (tmp_path / "legacy_dirty.py").write_text("a=1\n", encoding="utf-8")
    (tmp_path / "clean.py").write_text("b = 1\n", encoding="utf-8")
    (tmp_path / "to_rename.py").write_text("c=1\n", encoding="utf-8")
    (tmp_path / "legacy_nb.ipynb").write_text(_make_notebook("x=1\n"), encoding="utf-8")
    (tmp_path / "clean_nb.ipynb").write_text(_make_notebook("y = 1"), encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "baseline")
    baseline = _git(tmp_path, "rev-parse", "HEAD")

    # 1. 基线原本未格式化的文件继续修改，不应拦下
    (tmp_path / "legacy_dirty.py").write_text("a=2\n", encoding="utf-8")
    (tmp_path / "legacy_nb.ipynb").write_text(_make_notebook("x=2\n"), encoding="utf-8")
    new_files, baseline_dirty = find_format_regressions(tmp_path, baseline)
    assert new_files == []
    assert baseline_dirty == 2

    # 2. 原已格式化文件变脏、新增未格式化文件、重命名未格式化文件、notebook 退化均应被拦截
    (tmp_path / "clean.py").write_text("b=2\n", encoding="utf-8")
    (tmp_path / "clean_nb.ipynb").write_text(_make_notebook("y=2\n"), encoding="utf-8")
    (tmp_path / "added.py").write_text("d=1\n", encoding="utf-8")
    _git(tmp_path, "mv", "to_rename.py", "renamed.py")
    _git(tmp_path, "add", "added.py")

    new_files, baseline_dirty = find_format_regressions(tmp_path, baseline)
    assert new_files == ["added.py", "clean.py", "clean_nb.ipynb", "renamed.py"]
    assert baseline_dirty == 2
