from pathlib import Path
import json

import pytest

from check_ruff_format_regressions import _find_unformatted_files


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
