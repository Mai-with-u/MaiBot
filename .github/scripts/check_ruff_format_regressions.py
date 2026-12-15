from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple
import argparse
import re
import subprocess

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DIFF_HEADER = re.compile(r"^--- ([^\n]+)\n\+\+\+ \1\n@@ ", re.MULTILINE)
CHECKED_PATTERNS = ("*.py", "*.ipynb")
RUFF_PATH_CHUNK_SIZE = 200


def _run_ruff_diff(project_root: Path, paths: Optional[Sequence[str]] = None) -> Set[str]:
    command = ["ruff", "format", "--diff"]
    if paths is not None:
        command.extend(["--", *paths])

    result = subprocess.run(
        command,
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode not in {0, 1}:
        raise RuntimeError(f"Ruff format 执行失败：\n{result.stderr.strip()}")

    # Unified diff headers identify files across Ruff versions. Notebooks emit one header per cell.
    diff = ANSI_ESCAPE_PATTERN.sub("", result.stdout)
    unformatted_files = {
        Path(re.sub(r"(?<=\.ipynb):cell \d+$", "", header)).as_posix() for header in DIFF_HEADER.findall(diff)
    }
    if result.returncode == 1 and not unformatted_files:
        raise RuntimeError(f"无法解析 Ruff format 差异的文件头：\n{diff[:1000]}\n{result.stderr.strip()}")
    return unformatted_files


def _find_unformatted_files(project_root: Path, paths: Optional[Sequence[str]] = None) -> Set[str]:
    if paths is None:
        return _run_ruff_diff(project_root)
    if not paths:
        return set()

    unformatted_files: Set[str] = set()
    for start in range(0, len(paths), RUFF_PATH_CHUNK_SIZE):
        chunk = paths[start : start + RUFF_PATH_CHUNK_SIZE]
        unformatted_files.update(_run_ruff_diff(project_root, chunk))
    return unformatted_files


def _list_changed_files(project_root: Path, baseline_ref: str) -> List[str]:
    verify_result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{baseline_ref}^{{commit}}"],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if verify_result.returncode != 0:
        error = verify_result.stderr.strip() or f"未知提交 {baseline_ref}"
        raise RuntimeError(f"无法读取基线提交 {baseline_ref}：{error}")

    diff_result = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "diff",
            "-z",
            "--name-only",
            "--diff-filter=ACMR",
            baseline_ref,
            "--",
            *CHECKED_PATTERNS,
        ],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=False,
    )
    if diff_result.returncode != 0:
        error = diff_result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"无法获取相对基线提交 {baseline_ref} 的变动文件：{error}")

    raw_paths = [item.decode("utf-8") for item in diff_result.stdout.split(b"\0") if item]
    return sorted({Path(item).as_posix() for item in raw_paths})


def _is_unformatted_at_baseline(project_root: Path, baseline_ref: str, file_path: str) -> bool:
    show_result = subprocess.run(
        ["git", "show", f"{baseline_ref}:{file_path}"],
        cwd=project_root,
        check=False,
        capture_output=True,
        text=False,
    )
    if show_result.returncode != 0:
        # 新增或重命名后的目标路径在基线中不存在，按新增退化拦截。
        return False

    check_result = subprocess.run(
        ["ruff", "format", "--check", "--stdin-filename", file_path],
        cwd=project_root,
        input=show_result.stdout,
        check=False,
        capture_output=True,
        text=False,
    )
    if check_result.returncode == 0:
        return False
    if check_result.returncode == 1:
        return True
    error = check_result.stderr.decode("utf-8", errors="replace").strip()
    raise RuntimeError(f"基线文件 {baseline_ref}:{file_path} 执行 Ruff format 失败：\n{error}")


def find_format_regressions(project_root: Path, baseline_ref: str) -> Tuple[List[str], int]:
    changed_files = _list_changed_files(project_root, baseline_ref)
    if not changed_files:
        return [], 0

    current_unformatted = _find_unformatted_files(project_root, changed_files)
    new_files: List[str] = []
    baseline_unformatted_count = 0
    for file_path in sorted(current_unformatted):
        if _is_unformatted_at_baseline(project_root, baseline_ref, file_path):
            baseline_unformatted_count += 1
        else:
            new_files.append(file_path)
    return new_files, baseline_unformatted_count


def main() -> int:
    parser = argparse.ArgumentParser(description="只阻止相对目标分支新增的 Ruff 格式问题")
    parser.add_argument("--baseline-ref", required=True, help="用于比较的 Git 提交")
    args = parser.parse_args()

    new_files, baseline_unformatted_count = find_format_regressions(PROJECT_ROOT, args.baseline_ref)
    if new_files:
        print("Ruff format 检测到相对目标分支新增的不合规文件：")
        for file_path in new_files:
            print(f"  - {file_path}")
        return 1

    print(f"Ruff format 增量检查通过；变动文件中有 {baseline_unformatted_count} 个在目标分支已处于待格式化状态。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
