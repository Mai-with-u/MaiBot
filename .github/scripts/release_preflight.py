"""Prepare Main Release 前置门禁：在上传任何 PyPI 包前完成全部版本、单调性、Changelog、依赖同步与构建审计。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional

import argparse
import subprocess
import sys

from check_dependencies_sync import compare_dependencies
from maibot_release import audit_distributions, distribution_files, release_notes
from release_version import (
    fetch_pypi_versions,
    git_tag_exists,
    git_tree_oid,
    list_git_stable_tags,
    parse_stable_version,
    read_package_json_version,
    read_pyproject_version,
    read_pyproject_version_at_ref,
    resolve_and_validate_webui_version,
    validate_main_version_monotonicity,
)


def run_preflight(
    repo_root: Path,
    *,
    main_ref: str = "origin/main",
    check_build: bool = True,
    allow_large_jump: bool = False,
) -> None:
    """执行正式发版前置校验；发现任意不合规项立即抛错，防止误上传 WebUI 包。"""
    pyproject_path = repo_root / "pyproject.toml"
    requirements_path = repo_root / "requirements.txt"
    dashboard_pkg_path = repo_root / "dashboard/package.json"
    changelog_path = repo_root / "changelogs/changelog.md"

    raw_version = read_pyproject_version(pyproject_path)
    version = parse_stable_version(str(raw_version))
    dashboard_version = read_package_json_version(dashboard_pkg_path)

    # 1. 校验主程序版本严格只升不降，且不允许重跑已发布的版本。
    origin_main_version = read_pyproject_version_at_ref(repo_root, main_ref)
    git_stable_tags = list_git_stable_tags(repo_root)
    tag_name = f"v{version}"
    tag_exists = git_tag_exists(repo_root, tag_name)
    maibot_pypi = fetch_pypi_versions("maibot")

    main_check = validate_main_version_monotonicity(
        target=version,
        current_dev_version=version,
        origin_main_version=origin_main_version,
        git_stable_tags=git_stable_tags,
        pypi_index=maibot_pypi,
        tag_exists=tag_exists,
        allow_prerelease=False,
        allow_large_jump=allow_large_jump,
    )
    if main_check.already_released or main_check.tag_exists or main_check.pypi_exists or main_check.merged_on_main:
        raise ValueError(
            f"版本 {version} 已在 main（{main_check.merged_on_main}）、Git Tag（{tag_exists}）"
            f"或 PyPI（{main_check.pypi_exists}）中存在，"
            f"请勿重复执行 Prepare Main Release（如需续跑发布请直接使用 Publish MaiBot 或 uv run release v{version}）。"
        )

    # 2. 校验 WebUI 版本单调性与 PyPI 不可覆盖护栏。
    dashboard_pypi = fetch_pypi_versions("maibot-dashboard")
    dev_dashboard_tree = git_tree_oid(repo_root, "HEAD:dashboard")
    main_dashboard_tree = git_tree_oid(repo_root, f"{main_ref}:dashboard")
    release_branch_dashboard_tree = git_tree_oid(repo_root, f"origin/release/{version}:dashboard")

    webui_plan = resolve_and_validate_webui_version(
        requested=str(dashboard_version),
        current_dev_version=dashboard_version,
        pypi_index=dashboard_pypi,
        dev_dashboard_tree=dev_dashboard_tree,
        main_dashboard_tree=main_dashboard_tree,
        release_branch_dashboard_tree=release_branch_dashboard_tree,
        allow_large_jump=allow_large_jump,
    )

    # 3. 校验 Changelog 与运行时依赖同步。
    release_notes(changelog_path.read_text(encoding="utf-8"), str(version))
    only_in_pyproject, only_in_requirements = compare_dependencies(pyproject_path, requirements_path)
    if only_in_pyproject or only_in_requirements:
        raise ValueError(
            f"pyproject.toml 与 requirements.txt 依赖不同步: "
            f"pyproject={only_in_pyproject}, requirements={only_in_requirements}"
        )

    # 4. 在上传 WebUI 正式包之前，先预构建主程序 wheel/sdist 并完成资源审计与 twine 元数据检查。
    if check_build:
        with TemporaryDirectory(prefix="maibot-preflight-dist-") as tmp_dir:
            dist_root = Path(tmp_dir)
            dist_dir = dist_root / "dist"
            dist_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["uv", "build", "--out-dir", str(dist_dir)],
                cwd=repo_root,
                check=True,
            )
            distributions = distribution_files(dist_root)
            audit_distributions(distributions, repo_root, str(version))
            subprocess.run(
                ["uvx", "--from", "twine", "twine", "check", "--strict", *(str(p) for p in distributions)],
                cwd=repo_root,
                check=True,
            )

    print(
        f"发版前置门禁全部通过: MaiBot {version} (baseline={main_check.baseline_stable}), "
        f"WebUI {webui_plan.target} (already_on_pypi={webui_plan.already_on_pypi})"
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--main-ref", default="origin/main")
    parser.add_argument("--no-build-check", action="store_true")
    parser.add_argument("--allow-large-jump", action="store_true")
    args = parser.parse_args(argv)

    try:
        run_preflight(
            args.repo.resolve(),
            main_ref=args.main_ref,
            check_build=not args.no_build_check,
            allow_large_jump=args.allow_large_jump,
        )
    except Exception as exc:
        print(f"发版前置门禁失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
