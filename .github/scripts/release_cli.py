"""MaiBot 幂等全自动发版 CLI（uv run release vX.Y.Z）。

通过结构化读写版本文件（零正则）、严格版本单调性护栏与可断点续跑的云端工作流编排，
将「bump 版本 → Changelog → Prepare Main Release → Squash 合并 → Publish MaiBot（PyPI/Docker/Release/桌宠）
→ 可选附件上传 → 推进 dev 下一轮 WebUI 版本」收敛为一条可重复运行的幂等命令。
"""

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

import argparse
import hashlib
import json
import subprocess
import sys
import time
import tomllib

from check_dependencies_sync import compare_dependencies
from generate_changelog_draft import ensure_changelog_section, has_changelog_section
from maibot_release import release_notes
from release_version import (
    MainVersionCheckResult,
    WebUIVersionPlan,
    fetch_pypi_versions,
    git_tag_exists,
    git_tree_oid,
    list_git_stable_tags,
    next_patch_version,
    parse_release_version,
    parse_stable_version,
    read_package_json_version,
    read_pyproject_version,
    read_pyproject_version_at_ref,
    resolve_and_validate_webui_version,
    resolve_auto_target_version,
    validate_attachments,
    validate_main_version_monotonicity,
    write_package_json_version,
    write_pet_android_version,
    write_pet_desktop_version,
    write_pyproject_version,
)


POLL_INTERVAL_SECONDS = 8
RUN_DISCOVERY_TIMEOUT_SECONDS = 90
WORKFLOW_WAIT_TIMEOUT_SECONDS = 3600


@dataclass(frozen=True)
class ReleaseOptions:
    """CLI 解析后的发版参数。"""

    raw_version: Optional[str] = None
    webui_version: Optional[str] = None
    pet_desktop_version: Optional[str] = None
    pet_android_version: Optional[str] = None
    attachments: Tuple[Path, ...] = ()
    dry_run: bool = False
    status_only: bool = False
    no_merge: bool = False
    no_auto_approve: bool = False
    no_post_bump: bool = False
    allow_large_jump: bool = False
    skip_local_checks: bool = False
    prerelease: bool = False
    repo_override: Optional[str] = None


@dataclass(frozen=True)
class ReleaseContext:
    """发版前置检查后固化的上下文。"""

    repo_root: Path
    repo_slug: str
    gh_user: str
    source_branch: str
    target_version: Version
    main_check: MainVersionCheckResult
    webui_plan: WebUIVersionPlan
    pet_desktop_target: Optional[Version]
    pet_android_target: Optional[Version]
    attachments: Tuple[Path, ...]
    source_head: str
    main_head: str


def _run_cmd(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = True,
    capture_output: bool = True,
    stdin_text: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        list(args),
        cwd=cwd,
        input=stdin_text,
        capture_output=capture_output,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"命令执行失败 ({' '.join(args)}): {detail}")
    return result


def _git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run_cmd(["git", *args], cwd=repo_root, check=check)


def _gh(
    repo_root: Path,
    *args: str,
    check: bool = True,
    stdin_text: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    return _run_cmd(["gh", *args], cwd=repo_root, check=check, stdin_text=stdin_text)


def _gh_json(repo_root: Path, *args: str, stdin_text: Optional[str] = None) -> Any:
    raw = _gh(repo_root, *args, stdin_text=stdin_text).stdout.strip()
    return json.loads(raw) if raw else None


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_github_repo_slug(remote_url: str) -> str:
    """从 origin URL 解析 owner/repo，支持 https、ssh 与 git@ 格式。"""
    cleaned = remote_url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]

    marker = "github.com"
    if marker not in cleaned:
        raise ValueError(f"origin 远端不是 GitHub 仓库: {remote_url}")

    tail = cleaned.split(marker, 1)[1].lstrip(":/")
    parts = [part for part in tail.split("/") if part]
    if len(parts) != 2:
        raise ValueError(f"无法从 origin URL 解析 owner/repo: {remote_url}")
    return f"{parts[0]}/{parts[1]}"


def find_repo_root(start: Optional[Path] = None) -> Path:
    """定位当前 Git 仓库根目录。"""
    cwd = (start or Path.cwd()).resolve()
    result = _run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=cwd, check=True)
    return Path(result.stdout.strip()).resolve()


def _check_git_workspace(repo_root: Path, *, allow_non_dev: bool, read_only: bool) -> Tuple[str, str, str, str]:
    """校验当前分支、工作区干净度，并与 origin 同步（非只读模式自动 fast-forward）。"""
    branch = _git(repo_root, "branch", "--show-current").stdout.strip()
    if not branch:
        raise ValueError("当前处于 detached HEAD 状态，请先切换到目标分支后再发版")
    if not allow_non_dev and branch != "dev":
        raise ValueError(f"正式发版必须在 dev 分支执行，当前分支为 {branch!r}（请先 git checkout dev）")

    if not read_only:
        dirty = _git(repo_root, "status", "--porcelain").stdout.strip()
        if dirty:
            raise ValueError(
                "当前工作区存在未提交改动或未跟踪文件，为避免误将半成品带入发版，请先提交或清理工作区：\n" + dirty
            )

    _git(repo_root, "fetch", "origin", "main", "dev", "--tags")
    if branch not in ("main", "dev"):
        _git(repo_root, "fetch", "origin", branch, check=False)
    _git(
        repo_root,
        "fetch",
        "--prune",
        "origin",
        "+refs/heads/release/*:refs/remotes/origin/release/*",
        check=False,
    )

    remote_ref = f"origin/{branch}"
    remote_exists = _git(repo_root, "rev-parse", "-q", "--verify", remote_ref, check=False).returncode == 0
    if remote_exists:
        counts = _git(repo_root, "rev-list", "--left-right", "--count", f"HEAD...{remote_ref}").stdout.strip().split()
        ahead, behind = int(counts[0]), int(counts[1])
        if ahead > 0 and behind > 0:
            raise ValueError(f"本地 {branch} 与 {remote_ref} 已分叉（领先 {ahead} / 落后 {behind}），请先手动同步")
        if behind > 0:
            if read_only:
                print(f"[提示] 本地 {branch} 落后 {remote_ref} {behind} 个提交（只读模式不自动快进）")
            else:
                print(f"[同步] 本地 {branch} 落后 {remote_ref} {behind} 个提交，自动 fast-forward...")
                _git(repo_root, "merge", "--ff-only", remote_ref)

    source_head = _git(repo_root, "rev-parse", "HEAD").stdout.strip()
    main_head = _git(repo_root, "rev-parse", "origin/main").stdout.strip()
    remote_url = _git(repo_root, "remote", "get-url", "origin").stdout.strip()
    return parse_github_repo_slug(remote_url), branch, source_head, main_head


def _check_gh_auth_and_permissions(repo_root: Path, repo_slug: str, *, read_only: bool) -> str:
    """校验 gh CLI 登录状态及对目标仓库的写权限。"""
    status = _gh(repo_root, "auth", "status", check=False)
    if status.returncode != 0:
        raise RuntimeError("gh CLI 未登录，请先执行 `gh auth login` 认证后再发版")

    login = _gh(repo_root, "api", "user", "--jq", ".login").stdout.strip()
    if not login:
        raise RuntimeError("无法获取当前 gh 登录账号")

    repo_info = _gh_json(repo_root, "api", f"repos/{repo_slug}")
    permissions = repo_info.get("permissions", {}) if isinstance(repo_info, dict) else {}
    if not read_only and not permissions.get("push", False):
        raise ValueError(f"当前 GitHub 账号 {login} 对 {repo_slug} 没有写权限，无法执行发版")
    return login


def _read_android_version(repo_root: Path) -> Optional[Version]:
    gradle_path = repo_root / "pet-clients/android/app/build.gradle"
    if not gradle_path.exists():
        return None
    for line in gradle_path.read_text(encoding="utf-8").splitlines():
        tokens = line.strip().split(maxsplit=1)
        if len(tokens) == 2 and tokens[0] == "versionName":
            val = tokens[1].strip()
            if len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
                return parse_stable_version(val[1:-1])
    return None


def _validate_pet_targets(
    repo_root: Path,
    *,
    pet_desktop: Optional[str],
    pet_android: Optional[str],
    allow_large_jump: bool,
) -> Tuple[Optional[Version], Optional[Version]]:
    desktop_target: Optional[Version] = None
    android_target: Optional[Version] = None

    if pet_desktop is not None:
        desktop_target = parse_stable_version(pet_desktop)
        current_desktop = read_package_json_version(repo_root / "pet-clients/desktop/package.json")
        if desktop_target < current_desktop:
            raise ValueError(f"桌面桌宠版本号只升不降：目标 {desktop_target} 低于当前 {current_desktop}")
        if (
            desktop_target > current_desktop
            and not allow_large_jump
            and desktop_target.major > current_desktop.major + 1
        ):
            raise ValueError(
                f"桌面桌宠版本号跨度过大（{current_desktop} -> {desktop_target}），请传入 --allow-large-jump"
            )

    if pet_android is not None:
        android_target = parse_stable_version(pet_android)
        current_android = _read_android_version(repo_root)
        if current_android is None:
            raise ValueError("无法读取 pet-clients/android/app/build.gradle 中的 versionName")
        if android_target < current_android:
            raise ValueError(f"Android 桌宠版本号只升不降：目标 {android_target} 低于当前 {current_android}")

    return desktop_target, android_target


def _reserved_pet_asset_names(
    repo_root: Path,
    pet_desktop_target: Optional[Version],
    pet_android_target: Optional[Version],
) -> List[str]:
    desktop_ver = pet_desktop_target or read_package_json_version(repo_root / "pet-clients/desktop/package.json")
    android_ver = pet_android_target or _read_android_version(repo_root)
    names = [
        f"maibot-desktop-pet-{desktop_ver}-win-x64-setup.exe",
        f"maibot-desktop-pet-{desktop_ver}-win-x64-setup.exe.sha256",
    ]
    if android_ver is not None:
        names.extend([f"maibot-android-pet-{android_ver}.apk", f"maibot-android-pet-{android_ver}.apk.sha256"])
    return names


def build_release_context(repo_root: Path, options: ReleaseOptions) -> ReleaseContext:
    """运行全部前置护栏并构建发版上下文（零写入，完全只读）。"""
    if options.raw_version is None and options.prerelease:
        raise ValueError("预发布模式必须显式指定版本号（例如 uv run release v1.5.0rc1 --prerelease）")

    explicit_version: Optional[Version] = None
    if options.raw_version is not None:
        explicit_version = parse_release_version(options.raw_version, allow_prerelease=options.prerelease)
        if options.prerelease and not explicit_version.is_prerelease:
            raise ValueError(
                f"传入了 --prerelease，但 {explicit_version} 是正式版本号（如要发正式版请去掉 --prerelease）"
            )

    read_only = options.dry_run or options.status_only
    repo_slug_detected, source_branch, source_head, main_head = _check_git_workspace(
        repo_root,
        allow_non_dev=options.prerelease or options.status_only,
        read_only=read_only,
    )
    repo_slug = options.repo_override or repo_slug_detected
    gh_user = _check_gh_auth_and_permissions(repo_root, repo_slug, read_only=read_only)

    current_dev_version = read_pyproject_version(repo_root / "pyproject.toml")
    origin_main_version = read_pyproject_version_at_ref(repo_root, "origin/main")
    git_stable_tags = list_git_stable_tags(repo_root)
    maibot_pypi = fetch_pypi_versions("maibot")

    if explicit_version is not None:
        target_version = explicit_version
    else:
        target_version, auto_reason = resolve_auto_target_version(
            current_dev_version=current_dev_version,
            origin_main_version=origin_main_version,
            git_stable_tags=git_stable_tags,
            pypi_index=maibot_pypi,
            tag_exists_fn=lambda tag: git_tag_exists(repo_root, tag),
        )
        print(f"[自动版本] {auto_reason}", flush=True)

    tag_exists = git_tag_exists(repo_root, f"v{target_version}")

    main_check = validate_main_version_monotonicity(
        target=target_version,
        current_dev_version=current_dev_version,
        origin_main_version=origin_main_version,
        git_stable_tags=git_stable_tags,
        pypi_index=maibot_pypi,
        tag_exists=tag_exists,
        allow_prerelease=options.prerelease,
        allow_large_jump=options.allow_large_jump,
    )

    if options.prerelease:
        pyproject_data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
        deps = [Requirement(str(item)) for item in pyproject_data["project"]["dependencies"]]
        dash_req = next((r for r in deps if canonicalize_name(r.name) == "maibot-dashboard"), None)
        specs = list(dash_req.specifier) if dash_req is not None else []
        if len(specs) != 1 or specs[0].operator != "==":
            raise ValueError(
                "预发布模式要求 pyproject.toml 与 requirements.txt 使用 == 固定一个已上 PyPI 的 maibot-dashboard 版本"
            )

    dashboard_dev_version = read_package_json_version(repo_root / "dashboard/package.json")
    dashboard_pypi = fetch_pypi_versions("maibot-dashboard")
    dev_dash_tree = git_tree_oid(repo_root, f"{source_head}:dashboard")
    main_dash_tree = git_tree_oid(repo_root, f"{main_head}:dashboard")
    release_dash_tree = git_tree_oid(repo_root, f"origin/release/{target_version}:dashboard")

    # 若该版本已合入 main 或已发布（将直接跳过阶段 1-3 续跑发布/附件/收尾），
    # 不再拿 dev 上后续新增的 dashboard/ 改动去拦截续跑。
    skip_prepare_checks = main_check.already_released or main_check.merged_on_main or options.prerelease
    if not skip_prepare_checks and not options.status_only:
        skip_prepare_checks = bool(_find_release_prs(repo_root, repo_slug, target_version, state="merged"))

    if skip_prepare_checks:
        webui_plan = WebUIVersionPlan(
            target=dashboard_dev_version,
            needs_dev_bump=False,
            already_on_pypi=dashboard_pypi.has_version(dashboard_dev_version),
            dashboard_changed_vs_main=dev_dash_tree != main_dash_tree,
            latest_pypi_stable=dashboard_pypi.latest_stable,
        )
    else:
        webui_plan = resolve_and_validate_webui_version(
            requested=options.webui_version,
            current_dev_version=dashboard_dev_version,
            pypi_index=dashboard_pypi,
            dev_dashboard_tree=dev_dash_tree,
            main_dashboard_tree=main_dash_tree,
            release_branch_dashboard_tree=release_dash_tree,
            allow_large_jump=options.allow_large_jump,
        )

    pet_desktop_target, pet_android_target = _validate_pet_targets(
        repo_root,
        pet_desktop=options.pet_desktop_version,
        pet_android=options.pet_android_version,
        allow_large_jump=options.allow_large_jump,
    )
    reserved_names = _reserved_pet_asset_names(repo_root, pet_desktop_target, pet_android_target)
    attachments = tuple(validate_attachments(options.attachments, reserved_names=reserved_names))

    # 依赖同步护栏
    only_pyproject, only_requirements = compare_dependencies(
        repo_root / "pyproject.toml",
        repo_root / "requirements.txt",
    )
    if only_pyproject or only_requirements:
        raise ValueError(
            f"pyproject.toml 与 requirements.txt 依赖不同步: "
            f"pyproject={only_pyproject}, requirements={only_requirements}"
        )

    return ReleaseContext(
        repo_root=repo_root,
        repo_slug=repo_slug,
        gh_user=gh_user,
        source_branch=source_branch,
        target_version=target_version,
        main_check=main_check,
        webui_plan=webui_plan,
        pet_desktop_target=pet_desktop_target,
        pet_android_target=pet_android_target,
        attachments=attachments,
        source_head=source_head,
        main_head=main_head,
    )


def _find_release_prs(repo_root: Path, repo_slug: str, version: Version, state: str = "all") -> List[Dict[str, Any]]:
    branch = f"release/{version}"
    data = _gh_json(
        repo_root,
        "pr",
        "list",
        "--repo",
        repo_slug,
        "--base",
        "main",
        "--head",
        branch,
        "--state",
        state,
        "--json",
        "number,state,url,headRefOid,mergeCommit,mergedAt,title",
    )
    return list(data or [])


def _unmet_release_checks(repo_root: Path, repo_slug: str, sha: str) -> Dict[str, str]:
    """Return the required release PR statuses that are missing or have not passed."""
    data = _gh_json(repo_root, "api", f"repos/{repo_slug}/commits/{sha}/status?per_page=100")
    latest = {item["context"]: item["state"] for item in data["statuses"]}
    return {
        name: latest.get(name, "missing")
        for name in ("Release validation", "Dependency Review")
        if latest.get(name) != "success"
    }


def _get_github_release(repo_root: Path, repo_slug: str, tag: str) -> Optional[Dict[str, Any]]:
    result = _gh(repo_root, "api", f"repos/{repo_slug}/releases/tags/{tag}", check=False)
    if result.returncode != 0:
        return None
    return json.loads(result.stdout)


def _list_workflow_runs(
    repo_root: Path,
    repo_slug: str,
    workflow_file: str,
    *,
    per_page: int = 20,
) -> List[Dict[str, Any]]:
    data = _gh_json(
        repo_root,
        "api",
        f"repos/{repo_slug}/actions/workflows/{workflow_file}/runs?per_page={per_page}",
    )
    runs = data.get("workflow_runs", []) if isinstance(data, dict) else []
    return list(runs)


def _approve_pending_deployments(
    repo_root: Path,
    repo_slug: str,
    run_id: int,
    version: Version,
    *,
    auto_approve: bool,
    announced_waiting: Set[int],
) -> None:
    pending = _gh_json(repo_root, "api", f"repos/{repo_slug}/actions/runs/{run_id}/pending_deployments")
    if not pending:
        return

    approvable_ids: List[int] = []
    env_names: List[str] = []
    for entry in pending:
        env_info = entry.get("environment", {}) if isinstance(entry, dict) else {}
        env_id = env_info.get("id")
        env_name = str(env_info.get("name", "unknown"))
        env_names.append(env_name)
        if entry.get("current_user_can_approve") and isinstance(env_id, int):
            approvable_ids.append(env_id)

    if auto_approve and approvable_ids:
        payload = json.dumps(
            {
                "environment_ids": approvable_ids,
                "state": "approved",
                "comment": f"Auto-approved by uv run release for v{version}",
            }
        )
        _gh(
            repo_root,
            "api",
            "-X",
            "POST",
            f"repos/{repo_slug}/actions/runs/{run_id}/pending_deployments",
            "--input",
            "-",
            stdin_text=payload,
        )
        print(f"  [审批] 已自动批准环境部署 ({', '.join(env_names)}) -> run {run_id}", flush=True)
    elif run_id not in announced_waiting:
        announced_waiting.add(run_id)
        url = f"https://github.com/{repo_slug}/actions/runs/{run_id}"
        print(
            f"  [等待审批] run {run_id} 正在等待环境 ({', '.join(env_names)}) 人工审批，请打开：{url}",
            flush=True,
        )


def _watch_workflow_run(
    repo_root: Path,
    repo_slug: str,
    run_id: int,
    *,
    label: str,
    version: Version,
    auto_approve: bool = False,
) -> Dict[str, Any]:
    """轮询工作流直到结束，实时输出 job 状态变化并在允许时自动审批部署门禁。"""
    deadline = time.monotonic() + WORKFLOW_WAIT_TIMEOUT_SECONDS
    last_summary = ""
    announced_waiting: Set[int] = set()
    run_url = f"https://github.com/{repo_slug}/actions/runs/{run_id}"
    print(f"[跟踪] {label} run {run_id}: {run_url}", flush=True)

    while True:
        run = _gh_json(repo_root, "api", f"repos/{repo_slug}/actions/runs/{run_id}")
        status = str(run.get("status", ""))
        conclusion = str(run.get("conclusion") or "")

        jobs_data = _gh_json(repo_root, "api", f"repos/{repo_slug}/actions/runs/{run_id}/jobs?per_page=100")
        jobs = jobs_data.get("jobs", []) if isinstance(jobs_data, dict) else []
        job_parts = [
            f"{job.get('name')}={job.get('conclusion') or job.get('status')}" for job in jobs if isinstance(job, dict)
        ]
        summary = f"status={status}" + (f" ({', '.join(job_parts)})" if job_parts else "")
        if summary != last_summary:
            print(f"  [{label}] {summary}", flush=True)
            last_summary = summary

        if status == "waiting":
            _approve_pending_deployments(
                repo_root,
                repo_slug,
                run_id,
                version,
                auto_approve=auto_approve,
                announced_waiting=announced_waiting,
            )

        if status == "completed":
            if conclusion != "success":
                failed_jobs = [
                    str(job.get("name"))
                    for job in jobs
                    if isinstance(job, dict) and job.get("conclusion") not in (None, "success", "skipped")
                ]
                raise RuntimeError(
                    f"{label} 执行失败（conclusion={conclusion}, failed_jobs={failed_jobs}）: {run_url}\n"
                    f"修复后直接重新运行相同命令即可幂等续跑：uv run release v{version}"
                )
            return run

        if time.monotonic() >= deadline:
            raise TimeoutError(f"等待 {label} run {run_id} 超时: {run_url}")
        time.sleep(POLL_INTERVAL_SECONDS)


def _run_local_quick_checks(repo_root: Path) -> None:
    """推送前在本地做快速 Ruff 静态检查，尽早拦截低级报错。"""
    print("[本地预检] 运行 ruff check...", flush=True)
    _run_cmd(["uv", "run", "ruff", "check"], cwd=repo_root, check=True)


def _stage_prepare_dev(ctx: ReleaseContext, options: ReleaseOptions) -> str:
    """阶段 1：在目标分支上先跑本地预检，再结构化 bump 版本与补全 Changelog，幂等提交推送。"""
    if not options.skip_local_checks:
        _run_local_quick_checks(ctx.repo_root)

    version = ctx.target_version
    touched: List[Path] = []

    if write_pyproject_version(ctx.repo_root / "pyproject.toml", version):
        touched.append(ctx.repo_root / "pyproject.toml")
        print(f"  [bump] pyproject.toml -> {version}", flush=True)

    if not options.prerelease and ctx.webui_plan.needs_dev_bump:
        if write_package_json_version(ctx.repo_root / "dashboard/package.json", ctx.webui_plan.target):
            touched.append(ctx.repo_root / "dashboard/package.json")
            print(f"  [bump] dashboard/package.json -> {ctx.webui_plan.target}", flush=True)

    if ctx.pet_desktop_target is not None:
        desktop_changed = write_pet_desktop_version(ctx.repo_root, ctx.pet_desktop_target)
        touched.extend(desktop_changed)
        if desktop_changed:
            print(f"  [bump] 桌面桌宠 -> {ctx.pet_desktop_target}", flush=True)

    if ctx.pet_android_target is not None:
        if write_pet_android_version(ctx.repo_root, ctx.pet_android_target):
            touched.append(ctx.repo_root / "pet-clients/android/app/build.gradle")
            print(f"  [bump] Android 桌宠 -> {ctx.pet_android_target}", flush=True)

    changelog_path = ctx.repo_root / "changelogs/changelog.md"
    if ensure_changelog_section(changelog_path, version=str(version), repo=ctx.repo_root):
        touched.append(changelog_path)
        print(f"  [changelog] 已根据提交历史自动生成 # [{version}] 章节", flush=True)
    else:
        print(f"  [changelog] 已存在 # [{version}] 章节，保留原内容（幂等）", flush=True)

    # 校验生成的 changelog 章节合法且非空
    release_notes(changelog_path.read_text(encoding="utf-8"), str(version))

    if touched:
        rel_paths = [str(p.relative_to(ctx.repo_root)) for p in touched]
        _git(ctx.repo_root, "add", "--", *rel_paths)
        msg = f"chore(release): 准备发布 v{version}（WebUI {ctx.webui_plan.target}）"
        _git(ctx.repo_root, "commit", "-m", msg)
        print(f"  [git] 已提交: {msg}", flush=True)
    else:
        print("  [git] 版本号与 Changelog 均已就绪，无需新增提交（幂等）", flush=True)

    branch = ctx.source_branch
    remote_ref = f"origin/{branch}"
    remote_exists = _git(ctx.repo_root, "rev-parse", "-q", "--verify", remote_ref, check=False).returncode == 0
    ahead = (
        int(_git(ctx.repo_root, "rev-list", "--count", f"{remote_ref}..HEAD").stdout.strip()) if remote_exists else 1
    )
    if ahead > 0:
        print(f"  [git] 推送 {branch}（待同步 {ahead} 个提交）...", flush=True)
        _git(ctx.repo_root, "push", "origin", f"HEAD:{branch}")
    else:
        print(f"  [git] {branch} 与 {remote_ref} 已同步，无需推送（幂等）", flush=True)

    return _git(ctx.repo_root, "rev-parse", "HEAD").stdout.strip()


def _commit_parents(repo_root: Path, sha: str) -> List[str]:
    """读取提交的父提交列表，用于校验线性历史与基准提交。"""
    res = _git(repo_root, "rev-list", "--parents", "-n", "1", sha, check=False)
    if res.returncode != 0:
        return []
    parts = res.stdout.strip().split()
    return parts[1:] if len(parts) > 1 else []


def _release_pr_matches_dev(repo_root: Path, pr_head_sha: str, dev_head: str, main_head: str) -> bool:
    """判断发布分支 HEAD 是否与当前 dev HEAD 严格一致（支持线性直切与基于 main 的线性快照提交）。"""
    if _git(repo_root, "cat-file", "-e", f"{pr_head_sha}^{{commit}}", check=False).returncode != 0:
        _git(repo_root, "fetch", "origin", pr_head_sha, check=False)
        if _git(repo_root, "cat-file", "-e", f"{pr_head_sha}^{{commit}}", check=False).returncode != 0:
            return False

    dev_tree_res = _git(repo_root, "rev-parse", f"{dev_head}^{{tree}}", check=False)
    if dev_tree_res.returncode != 0:
        return False
    dev_tree = dev_tree_res.stdout.strip()
    main_is_ancestor = _git(repo_root, "merge-base", "--is-ancestor", main_head, dev_head, check=False).returncode == 0

    def _matches_dev_base(candidate_sha: str) -> bool:
        if main_is_ancestor:
            return candidate_sha == dev_head
        if _commit_parents(repo_root, candidate_sha) != [main_head]:
            return False
        body_res = _git(repo_root, "log", "-1", "--format=%B", candidate_sha, check=False)
        if body_res.returncode != 0:
            return False
        if f"Source-Commit: {dev_head}" not in {line.strip() for line in body_res.stdout.splitlines()}:
            return False
        cand_tree_res = _git(repo_root, "rev-parse", f"{candidate_sha}^{{tree}}", check=False)
        return cand_tree_res.returncode == 0 and cand_tree_res.stdout.strip() == dev_tree

    if _matches_dev_base(pr_head_sha):
        return True

    parents = _commit_parents(repo_root, pr_head_sha)
    if len(parents) != 1 or not _matches_dev_base(parents[0]):
        return False

    diff_res = _git(repo_root, "diff", "--name-only", dev_head, pr_head_sha, check=False)
    if diff_res.returncode != 0:
        return False
    changed = diff_res.stdout.splitlines()
    return all(line.strip() in ("pyproject.toml", "requirements.txt") for line in changed if line.strip())


def _stage_prepare_release_pr(ctx: ReleaseContext, options: ReleaseOptions, dev_head: str) -> Dict[str, Any]:
    """阶段 2：幂等执行 Prepare Main Release 并确保 release/X.Y.Z -> main PR 绿灯。"""
    version = ctx.target_version
    open_prs = _find_release_prs(ctx.repo_root, ctx.repo_slug, version, state="open")
    if open_prs:
        pr = open_prs[0]
        pr_sha = str(pr.get("headRefOid", ""))
        if _release_pr_matches_dev(ctx.repo_root, pr_sha, dev_head, ctx.main_head):
            if not _unmet_release_checks(ctx.repo_root, ctx.repo_slug, pr_sha):
                print(
                    f"[跳过] Release PR #{pr['number']} 已匹配当前 dev 且两项发布检查均已通过: {pr['url']}",
                    flush=True,
                )
                return pr

    # 仅复用同一个 dev_head 上正在运行的 Prepare Main Release，防止沿用旧提交的运行。
    existing_runs = _list_workflow_runs(ctx.repo_root, ctx.repo_slug, "prepare-main-release.yml", per_page=10)
    active_run = next(
        (
            r
            for r in existing_runs
            if r.get("status") in ("queued", "in_progress", "waiting")
            and r.get("head_branch") == "dev"
            and r.get("head_sha") == dev_head
        ),
        None,
    )

    if active_run is not None:
        run_id = int(active_run["id"])
        print(f"[复用] 发现同一提交正在运行的 Prepare Main Release (run {run_id})，直接跟踪...", flush=True)
    else:
        known_ids = {int(r["id"]) for r in existing_runs if isinstance(r.get("id"), int)}
        dispatch_args = ["workflow", "run", "prepare-main-release.yml", "--repo", ctx.repo_slug, "--ref", "dev"]
        if options.allow_large_jump:
            dispatch_args.extend(["-f", "allow_large_jump=true"])
        print("[触发] 启动 Prepare Main Release (ref=dev)...", flush=True)
        _gh(ctx.repo_root, *dispatch_args)

        run_id = _wait_for_new_run(
            ctx.repo_root,
            ctx.repo_slug,
            "prepare-main-release.yml",
            known_ids=known_ids,
            match_fn=lambda r: r.get("event") == "workflow_dispatch",
        )

    _watch_workflow_run(
        ctx.repo_root,
        ctx.repo_slug,
        run_id,
        label="Prepare Main Release",
        version=version,
        auto_approve=not options.no_auto_approve,
    )

    open_prs = _find_release_prs(ctx.repo_root, ctx.repo_slug, version, state="open")
    if not open_prs:
        raise RuntimeError(f"Prepare Main Release 已完成，但未找到 open 的 release/{version} -> main PR")
    pr = open_prs[0]
    pr_sha = str(pr["headRefOid"])
    if not _release_pr_matches_dev(ctx.repo_root, pr_sha, dev_head, ctx.main_head):
        raise RuntimeError(
            f"Release PR #{pr['number']} 的提交 ({pr_sha[:10]}) 与当前 dev ({dev_head[:10]}) 不匹配，拒绝自动合并"
        )
    unmet = _unmet_release_checks(ctx.repo_root, ctx.repo_slug, pr_sha)
    if unmet:
        raise RuntimeError(f"Release PR #{pr['number']} 尚未通过发布检查：{unmet}")
    return pr


def _wait_for_new_run(
    repo_root: Path,
    repo_slug: str,
    workflow_file: str,
    *,
    known_ids: Set[int],
    match_fn: Any,
) -> int:
    deadline = time.monotonic() + RUN_DISCOVERY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        runs = _list_workflow_runs(repo_root, repo_slug, workflow_file, per_page=15)
        for run in runs:
            rid = run.get("id")
            if isinstance(rid, int) and rid not in known_ids and match_fn(run):
                return rid
        time.sleep(3)
    raise TimeoutError(f"触发 {workflow_file} 后 {RUN_DISCOVERY_TIMEOUT_SECONDS}s 内未检测到新 workflow run")


def _stage_merge_release_pr(ctx: ReleaseContext, pr: Dict[str, Any]) -> str:
    """阶段 3：Squash 合并 release/X.Y.Z -> main，返回 merge_commit_sha。"""
    pr_number = int(pr["number"])
    print(f"[合并] Squash 合并 Release PR #{pr_number}: {pr['url']}", flush=True)
    _gh(ctx.repo_root, "pr", "merge", str(pr_number), "--repo", ctx.repo_slug, "--squash")

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        detail = _gh_json(
            ctx.repo_root,
            "pr",
            "view",
            str(pr_number),
            "--repo",
            ctx.repo_slug,
            "--json",
            "state,mergedAt,mergeCommit",
        )
        merge_commit = detail.get("mergeCommit") if isinstance(detail, dict) else None
        if detail.get("mergedAt") and isinstance(merge_commit, dict) and merge_commit.get("oid"):
            sha = str(merge_commit["oid"])
            print(f"  [已合并] merge_commit_sha = {sha}", flush=True)
            return sha
        time.sleep(2)
    raise TimeoutError(f"PR #{pr_number} 合并后未能读取 mergeCommit SHA")


def _is_publish_run_for_version(run: Dict[str, Any], version: Version, merge_commit_sha: str) -> bool:
    """精确识别指定版本的正式/预发布 Publish MaiBot run（不匹配 validate-only 或子串版本）。"""
    title = str(run.get("display_title") or "")
    if "(validate)" in title:
        return False
    expected_titles = {
        f"Publish MaiBot {version} (publish)",
        f"Publish MaiBot release/{version} (publish)",
    }
    if title in expected_titles:
        return True
    if run.get("event") == "push" and run.get("head_branch") == "main" and run.get("head_sha") == merge_commit_sha:
        return True
    if run.get("event") == "workflow_dispatch" and run.get("head_sha") == merge_commit_sha:
        return True
    return False


def _publish_run_completed_all_steps(
    repo_root: Path,
    repo_slug: str,
    run_id: int,
    *,
    is_prerelease: bool,
) -> bool:
    """检查目标 Publish MaiBot run 的所有发布子任务（PyPI / Docker / Release / 桌宠）是否均成功。"""
    jobs_data = _gh_json(repo_root, "api", f"repos/{repo_slug}/actions/runs/{run_id}/jobs?per_page=100")
    jobs = jobs_data.get("jobs", []) if isinstance(jobs_data, dict) else []
    by_name = {str(job.get("name", "")): str(job.get("conclusion") or "") for job in jobs if isinstance(job, dict)}
    required = ["publish-pypi", "create-release"]
    if not all(by_name.get(name) == "success" for name in required):
        return False
    # Docker 矩阵与桌宠子工作流（正式版）也不能有非 success/skipped 的失败项。
    if any(conc not in ("success", "skipped") for conc in by_name.values()):
        return False
    if not is_prerelease:
        has_pet_attach = any("Attach" in name or "publish-pet-clients" in name for name in by_name)
        if not has_pet_attach:
            return False
    return True


def _stage_publish_maibot(
    ctx: ReleaseContext,
    options: ReleaseOptions,
    *,
    merge_commit_sha: str,
    just_merged: bool,
    pre_merge_run_ids: Optional[Set[int]] = None,
) -> None:
    """阶段 4：跟踪或续跑 Publish MaiBot（PyPI + Docker + GitHub Release + 桌宠附件）。"""
    version = ctx.target_version
    tag = f"v{version}"
    known_before_merge = pre_merge_run_ids or set()

    # 若 Release、PyPI 均已存在且存在已全部成功的该版本 publish run，直接幂等跳过。
    existing_release = _get_github_release(ctx.repo_root, ctx.repo_slug, tag)
    recent_runs = _list_workflow_runs(ctx.repo_root, ctx.repo_slug, "publish-maibot.yml", per_page=25)
    if existing_release is not None and ctx.main_check.pypi_exists:
        for candidate in recent_runs:
            if (
                candidate.get("status") == "completed"
                and candidate.get("conclusion") == "success"
                and isinstance(candidate.get("id"), int)
                and _is_publish_run_for_version(candidate, version, merge_commit_sha)
                and _publish_run_completed_all_steps(
                    ctx.repo_root,
                    ctx.repo_slug,
                    int(candidate["id"]),
                    is_prerelease=options.prerelease,
                )
            ):
                print(
                    f"[跳过] Publish MaiBot 已在 run {candidate['id']} 完整成功，Release {tag} 与 PyPI 均已就绪",
                    flush=True,
                )
                return

    run_id: Optional[int] = None
    if just_merged:
        # 刚 Squash 合并到 main：等待 push(main) 自动拉起 Publish MaiBot（运行于 refs/heads/main，满足 maibot 环境保护规则）。
        print("[等待] 等待 main 推送触发 Publish MaiBot...", flush=True)
        deadline = time.monotonic() + RUN_DISCOVERY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            runs = _list_workflow_runs(ctx.repo_root, ctx.repo_slug, "publish-maibot.yml", per_page=15)
            matched = next(
                (
                    r
                    for r in runs
                    if isinstance(r.get("id"), int)
                    and int(r["id"]) not in known_before_merge
                    and r.get("event") == "push"
                    and r.get("head_branch") == "main"
                    and r.get("head_sha") == merge_commit_sha
                ),
                None,
            )
            if matched is not None:
                run_id = int(matched["id"])
                break
            time.sleep(3)

    if run_id is None:
        # 仅复用精确匹配当前版本且为 publish 模式的运行中 run，绝不误挂到其他版本的 workflow_dispatch。
        expected_active_titles = {
            f"Publish MaiBot {version} (publish)",
            f"Publish MaiBot release/{version} (publish)",
        }
        active = next(
            (
                r
                for r in recent_runs
                if r.get("status") in ("queued", "in_progress", "waiting")
                and (
                    str(r.get("display_title") or "") in expected_active_titles
                    or (
                        r.get("event") == "push"
                        and r.get("head_branch") == "main"
                        and r.get("head_sha") == merge_commit_sha
                    )
                )
            ),
            None,
        )
        if active is not None:
            run_id = int(active["id"])
            print(f"[复用] 发现正在运行的 Publish MaiBot (run {run_id})，直接跟踪...", flush=True)
        else:
            known_ids = {int(r["id"]) for r in recent_runs if isinstance(r.get("id"), int)}
            print(
                f"[续跑] 触发 Publish MaiBot (version={version}, ref={merge_commit_sha[:10]}, publish=true)...",
                flush=True,
            )
            _gh(
                ctx.repo_root,
                "workflow",
                "run",
                "publish-maibot.yml",
                "--repo",
                ctx.repo_slug,
                "--ref",
                "main",
                "-f",
                f"version={version}",
                "-f",
                f"ref={merge_commit_sha}",
                "-f",
                "publish=true",
                "-f",
                f"prerelease={'true' if options.prerelease else 'false'}",
            )
            run_id = _wait_for_new_run(
                ctx.repo_root,
                ctx.repo_slug,
                "publish-maibot.yml",
                known_ids=known_ids,
                match_fn=lambda r: r.get("event") == "workflow_dispatch",
            )

    _watch_workflow_run(
        ctx.repo_root,
        ctx.repo_slug,
        run_id,
        label="Publish MaiBot",
        version=version,
        auto_approve=not options.no_auto_approve,
    )


def _stage_upload_attachments(ctx: ReleaseContext) -> None:
    """阶段 5：幂等上传用户指定的额外附件到 GitHub Release（按 SHA256 校验去重，拒绝静默覆盖）。"""
    if not ctx.attachments:
        return

    tag = f"v{ctx.target_version}"
    release = _get_github_release(ctx.repo_root, ctx.repo_slug, tag)
    if release is None:
        raise RuntimeError(f"未找到 GitHub Release {tag}，无法上传额外附件")

    existing_assets = {
        str(asset["name"]): asset
        for asset in (release.get("assets") or [])
        if isinstance(asset, dict) and asset.get("name")
    }

    pending_upload: List[str] = []
    with TemporaryDirectory(prefix="maibot-release-attach-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for local_file in ctx.attachments:
            local_digest = _file_sha256(local_file)
            if local_file.name in existing_assets:
                _gh(
                    ctx.repo_root,
                    "release",
                    "download",
                    tag,
                    "--repo",
                    ctx.repo_slug,
                    "--pattern",
                    local_file.name,
                    "--dir",
                    str(tmp_path),
                )
                remote_digest = _file_sha256(tmp_path / local_file.name)
                if remote_digest != local_digest:
                    raise ValueError(
                        f"Release {tag} 已存在同名但内容不一致的附件 {local_file.name}，"
                        f"为保证幂等与产物不可篡改已停止上传"
                    )
                print(f"  [附件] {local_file.name} 已存在且 SHA256 一致，跳过（幂等）", flush=True)
            else:
                pending_upload.append(str(local_file))

    if pending_upload:
        print(f"[附件] 上传 {len(pending_upload)} 个额外附件到 Release {tag}...", flush=True)
        _gh(ctx.repo_root, "release", "upload", tag, *pending_upload, "--repo", ctx.repo_slug)


def _stage_post_release_bump_dev(ctx: ReleaseContext, options: ReleaseOptions) -> None:
    """阶段 6：发版完成后自动将 dev 分支 WebUI 推进至下一个未发布版本号，防止下次 dev 推送倒挂。"""
    if options.no_post_bump or options.prerelease:
        return

    _git(ctx.repo_root, "fetch", "origin", "dev")
    counts = _git(ctx.repo_root, "rev-list", "--left-right", "--count", "HEAD...origin/dev").stdout.strip().split()
    if int(counts[0]) == 0 and int(counts[1]) > 0:
        _git(ctx.repo_root, "merge", "--ff-only", "origin/dev")

    dashboard_pypi = fetch_pypi_versions("maibot-dashboard")
    latest_stable = dashboard_pypi.latest_stable
    current_dev_webui = read_package_json_version(ctx.repo_root / "dashboard/package.json")

    if latest_stable is None or current_dev_webui > latest_stable:
        print(
            f"[收尾] dev WebUI 版本 ({current_dev_webui}) 已高于 PyPI 最新正式版 ({latest_stable})，无需推进（幂等）",
            flush=True,
        )
        return

    next_webui = next_patch_version(latest_stable)
    if write_package_json_version(ctx.repo_root / "dashboard/package.json", next_webui):
        _git(ctx.repo_root, "add", "--", "dashboard/package.json")
        msg = f"chore(webui): 推进 dev WebUI 开发版本号至 {next_webui}"
        _git(ctx.repo_root, "commit", "-m", msg)
        _git(ctx.repo_root, "push", "origin", "dev")
        print(f"[收尾] 已推进 dev dashboard/package.json -> {next_webui} 并推送", flush=True)


def _print_plan_or_status(ctx: ReleaseContext, options: ReleaseOptions) -> None:
    tag = f"v{ctx.target_version}"
    prs = _find_release_prs(ctx.repo_root, ctx.repo_slug, ctx.target_version, state="all")
    release = _get_github_release(ctx.repo_root, ctx.repo_slug, tag)
    has_changelog = has_changelog_section(
        (ctx.repo_root / "changelogs/changelog.md").read_text(encoding="utf-8"),
        str(ctx.target_version),
    )

    mode = "STATUS" if options.status_only else "DRY-RUN"
    print(f"=== MaiBot Release [{mode}] ===")
    print(f"仓库:             {ctx.repo_slug} (当前账号: {ctx.gh_user})")
    print(
        f"目标主程序版本:   {ctx.target_version} (当前 dev: {ctx.main_check.current_dev_version}, 基线: {ctx.main_check.baseline_stable})"
    )
    print(
        f"目标 WebUI 版本:  {ctx.webui_plan.target} (needs_dev_bump={ctx.webui_plan.needs_dev_bump}, on_pypi={ctx.webui_plan.already_on_pypi})"
    )
    if ctx.pet_desktop_target:
        print(f"目标桌面桌宠版本: {ctx.pet_desktop_target}")
    if ctx.pet_android_target:
        print(f"目标 Android 版本:{ctx.pet_android_target}")
    print(f"Changelog 章节:   {'已存在（将保留原内容）' if has_changelog else '缺失（将自动从提交历史生成并插入）'}")
    print(f"PyPI maibot:      {'已存在' if ctx.main_check.pypi_exists else '未发布'}")
    print(f"Git Tag {tag}:    {'已存在' if ctx.main_check.tag_exists else '未创建'}")
    if prs:
        pr = prs[0]
        print(f"Release PR:       #{pr['number']} state={pr['state']} merged={bool(pr.get('mergedAt'))} {pr['url']}")
    else:
        print("Release PR:       尚未创建")
    print(f"GitHub Release:   {release['html_url'] if release else '尚未创建'}")
    if ctx.attachments:
        print(f"额外附件:         {', '.join(p.name for p in ctx.attachments)}")
    print(
        f"自动策略:         merge={'关闭' if options.no_merge else '自动 Squash'} | "
        f"approval={'手动' if options.no_auto_approve else '自动审批'} | "
        f"post_webui_bump={'关闭' if options.no_post_bump else '自动推进'}"
    )


def execute_release(options: ReleaseOptions, *, repo_root: Optional[Path] = None) -> int:
    """发版主流程入口。"""
    resolved_root = find_repo_root(repo_root)
    ctx = build_release_context(resolved_root, options)

    if options.dry_run or options.status_only:
        _print_plan_or_status(ctx, options)
        return 0

    version = ctx.target_version
    print(f"=== 开始执行 MaiBot v{version} 幂等全自动发版 ===", flush=True)

    if options.prerelease:
        dev_head = _stage_prepare_dev(ctx, options)
        _stage_publish_maibot(ctx, options, merge_commit_sha=dev_head, just_merged=False)
        _stage_upload_attachments(ctx)
        print(f"=== 预发布 v{version} 全部完成 ===", flush=True)
        return 0

    merged_prs = _find_release_prs(ctx.repo_root, ctx.repo_slug, version, state="merged")
    just_merged = False
    merge_commit_sha: Optional[str] = None
    pre_merge_run_ids: Set[int] = set()

    if merged_prs:
        merge_commit = merged_prs[0].get("mergeCommit") or {}
        merge_commit_sha = str(merge_commit.get("oid") or "")
        print(f"[跳过] Release PR #{merged_prs[0]['number']} 已合并到 main ({merge_commit_sha[:10]})", flush=True)
    elif ctx.main_check.merged_on_main:
        merge_commit_sha = ctx.main_head
        print(f"[跳过] origin/main 已包含 v{version} ({merge_commit_sha[:10]})，直接续跑发布阶段", flush=True)
    elif ctx.main_check.already_released:
        merge_commit_sha = _git(ctx.repo_root, "rev-parse", f"refs/tags/v{version}^{{commit}}").stdout.strip()
        print(f"[跳过] v{version} 已在 PyPI 与 Git Tag 中存在，直接校验后续步骤", flush=True)
    else:
        dev_head = _stage_prepare_dev(ctx, options)
        pr = _stage_prepare_release_pr(ctx, options, dev_head)
        if options.no_merge:
            print(f"=== Release PR #{pr['number']} 已准备就绪（--no-merge 暂停）：{pr['url']} ===", flush=True)
            return 0
        pre_merge_runs = _list_workflow_runs(ctx.repo_root, ctx.repo_slug, "publish-maibot.yml", per_page=15)
        pre_merge_run_ids = {int(r["id"]) for r in pre_merge_runs if isinstance(r.get("id"), int)}
        merge_commit_sha = _stage_merge_release_pr(ctx, pr)
        just_merged = True

    if not merge_commit_sha:
        raise RuntimeError(f"无法确定 v{version} 在 main 上的合并提交 SHA")

    _stage_publish_maibot(
        ctx,
        options,
        merge_commit_sha=merge_commit_sha,
        just_merged=just_merged,
        pre_merge_run_ids=pre_merge_run_ids,
    )
    _stage_upload_attachments(ctx)
    _stage_post_release_bump_dev(ctx, options)

    release = _get_github_release(ctx.repo_root, ctx.repo_slug, f"v{version}")
    release_url = (
        release.get("html_url", f"https://github.com/{ctx.repo_slug}/releases/tag/v{version}") if release else ""
    )
    print(f"=== MaiBot v{version} 正式发版全部完成 ===", flush=True)
    print(f"  PyPI:    https://pypi.org/project/MaiBot/{version}/", flush=True)
    print(f"  Release: {release_url}", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="uv run release",
        description="MaiBot 幂等全自动发版工具（结构化 bump + 护栏校验 + 云端 PyPI/Docker/Release/附件全链路）",
    )
    parser.add_argument(
        "version",
        nargs="?",
        default=None,
        help="可选目标版本号（如 v1.4.10 或 1.4.10）；省略时自动补全并递增小版本（重跑时自动沿用未完成版本保持幂等）",
    )
    parser.add_argument(
        "--webui", dest="webui_version", default=None, help="显式指定 WebUI 正式版本号（默认自动校验/递增）"
    )
    parser.add_argument("--pet-desktop", dest="pet_desktop_version", default=None, help="可选同步升级桌面桌宠版本号")
    parser.add_argument(
        "--pet-android", dest="pet_android_version", default=None, help="可选同步升级 Android 桌宠版本号"
    )
    parser.add_argument(
        "--attach",
        action="append",
        default=[],
        type=Path,
        help="可选附加上传到 GitHub Release 的本地文件路径（可重复指定，按 SHA256 幂等去重）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只执行全部护栏检查并打印发版计划，不做任何修改或推送")
    parser.add_argument("--status", dest="status_only", action="store_true", help="只读查询指定版本的发版状态")
    parser.add_argument("--no-merge", action="store_true", help="跑到 Release PR 绿灯后暂停，不自动 Squash 合并")
    parser.add_argument("--no-auto-approve", action="store_true", help="不在 maibot 环境自动审批，改为等待人工审批")
    parser.add_argument("--no-post-bump", action="store_true", help="发版后不自动推进 dev 的 dashboard/package.json")
    parser.add_argument(
        "--allow-large-jump", action="store_true", help="允许大跨度版本号跳跃（显式绕过防手滑跨度护栏）"
    )
    parser.add_argument("--skip-local-checks", action="store_true", help="跳过推送前的本地 ruff check 快速预检")
    parser.add_argument("--prerelease", action="store_true", help="发布 PEP 440 预发布版（如 v1.5.0rc1）")
    parser.add_argument("--repo", dest="repo_override", default=None, help="可选显式指定 GitHub 仓库 owner/repo")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    options = ReleaseOptions(
        raw_version=args.version,
        webui_version=args.webui_version,
        pet_desktop_version=args.pet_desktop_version,
        pet_android_version=args.pet_android_version,
        attachments=tuple(args.attach),
        dry_run=args.dry_run,
        status_only=args.status_only,
        no_merge=args.no_merge,
        no_auto_approve=args.no_auto_approve,
        no_post_bump=args.no_post_bump,
        allow_large_jump=args.allow_large_jump,
        skip_local_checks=args.skip_local_checks,
        prerelease=args.prerelease,
        repo_override=args.repo_override,
    )
    try:
        return execute_release(options)
    except KeyboardInterrupt:
        print("\n已手动中断；随时可重新执行同一命令幂等续跑。", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"发版中止：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
