"""结构化版本号解析、递增、单调性校验与发版护栏（不使用正则修改版本文件）。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from packaging.version import InvalidVersion, Version

import argparse
import json
import subprocess
import time
import tomllib
import tomlkit


PYPI_BASE_URL = "https://pypi.org/pypi"
HTTP_USER_AGENT = "MaiBot-release-cli"

# 默认最大安全跨度护栏，避免手滑把 1.4.10 输成 1.40.0 或 9.0.0。
MAX_NORMAL_MAJOR_JUMP = 1
MAX_NORMAL_MINOR_JUMP = 10
MAX_NORMAL_MICRO_JUMP = 20


@dataclass(frozen=True)
class PyPIReleaseIndex:
    """PyPI 包的已发布版本快照。"""

    package: str
    all_versions: Set[Version]
    stable_versions: Tuple[Version, ...]

    @property
    def latest_stable(self) -> Optional[Version]:
        return max(self.stable_versions) if self.stable_versions else None

    def has_version(self, version: Version) -> bool:
        return version in self.all_versions


@dataclass(frozen=True)
class MainVersionCheckResult:
    """主程序版本单调性与状态检查结果。"""

    target: Version
    already_released: bool
    pypi_exists: bool
    tag_exists: bool
    merged_on_main: bool
    baseline_stable: Optional[Version]
    current_dev_version: Version


@dataclass(frozen=True)
class WebUIVersionPlan:
    """WebUI 正式版本号决议结果。"""

    target: Version
    needs_dev_bump: bool
    already_on_pypi: bool
    dashboard_changed_vs_main: bool
    latest_pypi_stable: Optional[Version]


def strip_single_v_prefix(raw: str) -> str:
    """最多剥离一个前导 v/V，拒绝空串、任何空白字符或重复前缀（如 vv1.4.10）。"""
    if not raw:
        raise ValueError("版本号不能为空")
    if any(ch.isspace() for ch in raw):
        raise ValueError(f"版本号不能包含空白字符: {raw!r}")
    text = raw
    if text[0] in ("v", "V"):
        text = text[1:]
    if not text:
        raise ValueError(f"版本号无效: {raw!r}")
    if text[0] in ("v", "V"):
        raise ValueError(f"版本号不能包含重复的 v 前缀: {raw!r}")
    return text


def parse_release_version(raw: str, *, allow_prerelease: bool = False) -> Version:
    """严格基于 packaging.version.Version 校验规范版本号（不使用正则）。"""
    normalized = strip_single_v_prefix(raw)
    try:
        parsed = Version(normalized)
    except InvalidVersion as exc:
        raise ValueError(f"版本号不符合 PEP 440 规范: {raw!r}") from exc

    if parsed.epoch != 0:
        raise ValueError(f"版本号不允许包含 epoch: {raw!r}")
    if parsed.local is not None:
        raise ValueError(f"版本号不允许包含本地段 (+local): {raw!r}")
    if parsed.is_postrelease or parsed.is_devrelease:
        raise ValueError(f"版本号不允许包含 post/dev 后缀: {raw!r}")
    if len(parsed.release) != 3:
        raise ValueError(f"版本号必须是三段式 x.y.z（例如 1.4.10），当前为: {raw!r}")

    if parsed.is_prerelease:
        if not allow_prerelease:
            raise ValueError(f"正式发版只允许规范的三段式正式版本号 x.y.z，如需预发布请显式传 --prerelease: {raw!r}")
        if parsed.pre is None or parsed.pre[0] not in ("a", "b", "rc"):
            raise ValueError(f"预发布版本号只支持 aN / bN / rcN 形式（例如 1.5.0rc1），当前为: {raw!r}")

    # 严格要求输入与 PEP 440 规范字符串完全一致，自动拦截前导零（1.04.10）、连字符（1.5.0-rc1）等非规范写法。
    if str(parsed) != normalized:
        raise ValueError(f"版本号写法不规范（应为 {parsed}，禁止前导零或非标准分隔符）: {raw!r}")

    return parsed


def parse_stable_version(raw: str) -> Version:
    """严格解析三段式正式版本号 x.y.z。"""
    return parse_release_version(raw, allow_prerelease=False)


def next_patch_version(version: Version) -> Version:
    """计算同一主次版本下的下一个 patch 正式版本号。"""
    if len(version.release) != 3:
        raise ValueError(f"仅支持三段式版本号递增: {version}")
    major, minor, micro = version.release
    return Version(f"{major}.{minor}.{micro + 1}")


def check_version_jump(
    target: Version,
    baseline: Optional[Version],
    *,
    allow_large_jump: bool = False,
    label: str = "主程序",
) -> None:
    """防止误输异常跨度版本号（如把 1.4.10 错输为 1.40.0 或 9.0.0）。"""
    if baseline is None or allow_large_jump:
        return
    if len(target.release) != 3 or len(baseline.release) != 3:
        return
    t_maj, t_min, t_mic = target.release
    b_maj, b_min, b_mic = baseline.release

    suspicious_reason: Optional[str] = None
    if t_maj > b_maj + MAX_NORMAL_MAJOR_JUMP:
        suspicious_reason = f"主版本号跨度过大（{baseline} -> {target}）"
    elif t_maj > b_maj and (t_min > MAX_NORMAL_MINOR_JUMP or t_mic > MAX_NORMAL_MICRO_JUMP):
        suspicious_reason = f"跨大版本时次版本/修订号异常偏大（{baseline} -> {target}）"
    elif t_maj == b_maj and t_min > b_min + MAX_NORMAL_MINOR_JUMP:
        suspicious_reason = f"次版本号跨度过大（{baseline} -> {target}）"
    elif t_maj == b_maj and t_min > b_min and t_mic > MAX_NORMAL_MICRO_JUMP:
        suspicious_reason = f"跨次版本时修订号异常偏大（{baseline} -> {target}）"
    elif t_maj == b_maj and t_min == b_min and t_mic > b_mic + MAX_NORMAL_MICRO_JUMP:
        suspicious_reason = f"修订号跨度过大（{baseline} -> {target}）"

    if suspicious_reason is not None:
        raise ValueError(
            f"{label}版本号护栏拦截：{suspicious_reason}。如确需大跨度升级，请显式传入 --allow-large-jump。"
        )


def read_pyproject_version(pyproject_path: Path) -> Version:
    """通过 tomllib 结构化读取 pyproject.toml 的 [project].version。"""
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("version"), str):
        raise ValueError(f"{pyproject_path} 缺少有效的 [project].version 字符串字段")
    return parse_release_version(project["version"], allow_prerelease=True)


def write_pyproject_version(pyproject_path: Path, version: Version) -> bool:
    """通过 tomlkit 结构化更新 [project].version，保留注释与排版；未变化时返回 False。"""
    document = tomlkit.parse(pyproject_path.read_text(encoding="utf-8"))
    project: Any = document.get("project")
    if project is None or "version" not in project:
        raise ValueError(f"{pyproject_path} 缺少 [project].version 字段")
    target_str = str(version)
    if str(project["version"]) == target_str:
        return False
    project["version"] = target_str
    pyproject_path.write_text(tomlkit.dumps(document), encoding="utf-8")
    return True


def read_package_json_version(package_json_path: Path) -> Version:
    """通过 json 结构化读取 package.json 的 version 字段。"""
    data = json.loads(package_json_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        raise ValueError(f"{package_json_path} 缺少有效的 version 字符串字段")
    return parse_stable_version(data["version"])


def write_package_json_version(package_json_path: Path, version: Version) -> bool:
    """通过 json 结构化更新 package.json 的 version 字段；未变化时返回 False。"""
    data = json.loads(package_json_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("version"), str):
        raise ValueError(f"{package_json_path} 缺少有效的 version 字符串字段")
    target_str = str(version)
    if data["version"] == target_str:
        return False
    data["version"] = target_str
    package_json_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def write_pet_desktop_version(repo_root: Path, version: Version) -> List[Path]:
    """结构化更新桌面桌宠版本（package.json、tauri.conf.json、Cargo.toml）。"""
    parse_stable_version(str(version))
    changed: List[Path] = []
    pkg_json = repo_root / "pet-clients/desktop/package.json"
    tauri_conf = repo_root / "pet-clients/desktop/src-tauri/tauri.conf.json"
    cargo_toml = repo_root / "pet-clients/desktop/src-tauri/Cargo.toml"

    if write_package_json_version(pkg_json, version):
        changed.append(pkg_json)
    if write_package_json_version(tauri_conf, version):
        changed.append(tauri_conf)

    cargo_doc = tomlkit.parse(cargo_toml.read_text(encoding="utf-8"))
    cargo_pkg: Any = cargo_doc.get("package")
    if cargo_pkg is None or "version" not in cargo_pkg:
        raise ValueError(f"{cargo_toml} 缺少 [package].version 字段")
    cargo_name = str(cargo_pkg.get("name", ""))
    if str(cargo_pkg["version"]) != str(version):
        cargo_pkg["version"] = str(version)
        cargo_toml.write_text(tomlkit.dumps(cargo_doc), encoding="utf-8")
        changed.append(cargo_toml)

    cargo_lock = repo_root / "pet-clients/desktop/src-tauri/Cargo.lock"
    if cargo_lock.exists() and cargo_name:
        lock_doc = tomlkit.parse(cargo_lock.read_text(encoding="utf-8"))
        packages: Any = lock_doc.get("package", [])
        lock_changed = False
        for entry in packages:
            if isinstance(entry, dict) and entry.get("name") == cargo_name and "source" not in entry:
                if str(entry.get("version", "")) != str(version):
                    entry["version"] = str(version)
                    lock_changed = True
                break
        if lock_changed:
            cargo_lock.write_text(tomlkit.dumps(lock_doc), encoding="utf-8")
            changed.append(cargo_lock)

    return changed


def write_pet_android_version(repo_root: Path, version: Version) -> bool:
    """逐行结构化更新 Android build.gradle 的 versionName（变更时同步递增 versionCode）。"""
    parse_stable_version(str(version))
    gradle_path = repo_root / "pet-clients/android/app/build.gradle"
    lines = gradle_path.read_text(encoding="utf-8").splitlines(keepends=True)

    version_name_indices: List[int] = []
    version_code_indices: List[int] = []
    current_name: Optional[str] = None
    current_code: Optional[int] = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        tokens = stripped.split(maxsplit=1)
        if len(tokens) != 2:
            continue
        key, raw_val = tokens[0], tokens[1].strip()
        if key == "versionName" and len(raw_val) >= 2 and raw_val[0] in ("'", '"') and raw_val[-1] == raw_val[0]:
            version_name_indices.append(idx)
            current_name = raw_val[1:-1]
        elif key == "versionCode" and raw_val.isdigit():
            version_code_indices.append(idx)
            current_code = int(raw_val)

    if len(version_name_indices) != 1 or len(version_code_indices) != 1 or current_name is None or current_code is None:
        raise ValueError(f"{gradle_path} 必须恰好包含唯一的 versionName 与整数 versionCode 字段")

    target_str = str(version)
    if current_name == target_str:
        return False

    current_parsed = parse_stable_version(current_name)
    if version < current_parsed:
        raise ValueError(f"Android 桌宠版本号只升不降：目标 {version} 低于当前 {current_parsed}")

    name_idx = version_name_indices[0]
    code_idx = version_code_indices[0]
    name_line = lines[name_idx]
    code_line = lines[code_idx]
    name_indent = name_line[: len(name_line) - len(name_line.lstrip())]
    code_indent = code_line[: len(code_line) - len(code_line.lstrip())]
    name_nl = "\r\n" if name_line.endswith("\r\n") else ("\n" if name_line.endswith("\n") else "")
    code_nl = "\r\n" if code_line.endswith("\r\n") else ("\n" if code_line.endswith("\n") else "")

    lines[name_idx] = f'{name_indent}versionName "{target_str}"{name_nl}'
    lines[code_idx] = f"{code_indent}versionCode {current_code + 1}{code_nl}"
    gradle_path.write_text("".join(lines), encoding="utf-8")
    return True


def fetch_pypi_versions(
    package_name: str,
    *,
    retries: int = 3,
    retry_delay: float = 3.0,
    opener: Callable[..., Any] = urlopen,
) -> PyPIReleaseIndex:
    """从官方 PyPI JSON API 获取包的全部版本与正式版列表。"""
    url = f"{PYPI_BASE_URL}/{package_name}/json"
    data: Optional[Dict[str, Any]] = None
    last_error: Optional[Exception] = None

    for attempt in range(1, retries + 1):
        try:
            req = Request(url, headers={"User-Agent": HTTP_USER_AGENT})
            with opener(req, timeout=30) as resp:
                data = json.load(resp)
            break
        except HTTPError as exc:
            if exc.code == 404:
                return PyPIReleaseIndex(package=package_name, all_versions=set(), stable_versions=())
            last_error = exc
        except Exception as exc:
            last_error = exc
        if attempt < retries:
            time.sleep(retry_delay)

    if data is None:
        raise RuntimeError(f"查询 PyPI {package_name} 版本列表失败: {last_error}")

    all_versions: Set[Version] = set()
    stable_versions: List[Version] = []
    releases = data.get("releases", {})
    if isinstance(releases, dict):
        for raw_ver, files in releases.items():
            if not files:
                continue
            try:
                parsed = Version(str(raw_ver))
            except InvalidVersion:
                continue
            # PyPI 不允许覆盖已上传过的任何版本（即使已被 yank），因此全部计入 all_versions。
            all_versions.add(parsed)
            if all(isinstance(f, dict) and f.get("yanked", False) for f in files):
                continue
            if not parsed.is_prerelease and not parsed.is_devrelease and not parsed.is_postrelease:
                stable_versions.append(parsed)

    stable_versions.sort()
    return PyPIReleaseIndex(
        package=package_name,
        all_versions=all_versions,
        stable_versions=tuple(stable_versions),
    )


def _git_output(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def list_git_stable_tags(repo_root: Path) -> List[Version]:
    """列出本地仓库中所有规范的正式版 vX.Y.Z Git Tag，按版本升序返回。"""
    output = _git_output(repo_root, "tag", "--list").stdout
    versions: List[Version] = []
    for line in output.splitlines():
        tag = line.strip()
        if not tag.startswith("v"):
            continue
        try:
            parsed = parse_stable_version(tag)
        except ValueError:
            continue
        versions.append(parsed)
    versions.sort()
    return versions


def git_tag_exists(repo_root: Path, tag: str) -> bool:
    """检查本地 refs/tags/<tag> 是否存在。"""
    result = _git_output(repo_root, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False)
    return result.returncode == 0


def git_tree_oid(repo_root: Path, rev_path: str) -> Optional[str]:
    """获取某提交下指定目录/文件的 Git Tree/Blob OID，不存在时返回 None。"""
    result = _git_output(repo_root, "rev-parse", "-q", "--verify", rev_path, check=False)
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def read_pyproject_version_at_ref(repo_root: Path, ref: str) -> Optional[Version]:
    """读取指定 Git ref 处 pyproject.toml 的版本号。"""
    result = _git_output(repo_root, "show", f"{ref}:pyproject.toml", check=False)
    if result.returncode != 0:
        return None
    data = tomllib.loads(result.stdout)
    project = data.get("project")
    if not isinstance(project, dict) or not isinstance(project.get("version"), str):
        return None
    return parse_release_version(project["version"], allow_prerelease=True)


def resolve_auto_target_version(
    *,
    current_dev_version: Version,
    origin_main_version: Optional[Version],
    git_stable_tags: Sequence[Version],
    pypi_index: PyPIReleaseIndex,
    tag_exists_fn: Callable[[str], bool],
) -> Tuple[Version, str]:
    """未显式指定版本号时自动推断目标正式版（小版本 patch + 1，且对中途重试保持严格幂等）。"""
    published_candidates: List[Version] = []
    if git_stable_tags:
        published_candidates.append(max(git_stable_tags))
    if pypi_index.latest_stable is not None:
        published_candidates.append(pypi_index.latest_stable)
    if origin_main_version is not None and not origin_main_version.is_prerelease:
        published_candidates.append(origin_main_version)

    max_known = max(published_candidates) if published_candidates else None

    # 1. 若存在已合并到 main 或已部分上传但尚未完整完成（PyPI + Tag 不同时齐备）的最新版本，优先沿用续跑。
    if max_known is not None:
        is_fully_released = pypi_index.has_version(max_known) and tag_exists_fn(f"v{max_known}")
        if not is_fully_released:
            return max_known, f"检测到未完成的发版 v{max_known}（PyPI/Tag 尚未全部就绪），自动续跑该版本"

    # 2. 若 dev 已经手动或在上一次发版准备中推进到严格高于已发布最新版的正式号，直接沿用（保证重跑幂等不跳号）。
    if (
        not current_dev_version.is_prerelease
        and len(current_dev_version.release) == 3
        and (max_known is None or current_dev_version > max_known)
    ):
        return current_dev_version, f"检测到 dev 已处于未发布正式版本 v{current_dev_version}，沿用该版本（幂等）"

    # 3. 常规发版：基于已发布最新版本自动递增小版本（patch + 1）。
    if max_known is None:
        raise ValueError("无法自动推断下一个版本号（仓库与 PyPI 均无历史正式版），请显式传入版本号如 v0.1.0")
    auto_next = next_patch_version(max_known)
    return auto_next, f"基于已发布最新版本 {max_known} 自动递增小版本 -> v{auto_next}"


def validate_main_version_monotonicity(
    *,
    target: Version,
    current_dev_version: Version,
    origin_main_version: Optional[Version],
    git_stable_tags: Sequence[Version],
    pypi_index: PyPIReleaseIndex,
    tag_exists: bool,
    allow_prerelease: bool = False,
    allow_large_jump: bool = False,
) -> MainVersionCheckResult:
    """校验主程序版本号严格只升不降，同时支持幂等续跑已完成或进行中的同版本。"""
    pypi_exists = pypi_index.has_version(target)
    merged_on_main = origin_main_version == target

    baselines: List[Version] = []
    if origin_main_version is not None and not origin_main_version.is_prerelease:
        baselines.append(origin_main_version)
    if git_stable_tags:
        baselines.append(max(git_stable_tags))
    if pypi_index.latest_stable is not None:
        baselines.append(pypi_index.latest_stable)
    max_published = max(baselines) if baselines else None

    if max_published is not None and target < max_published:
        raise ValueError(f"主程序版本号只升不降：目标 {target} 低于已发布最新版本 {max_published}，禁止回退发布")

    if allow_prerelease and target.is_prerelease and pypi_index.all_versions:
        max_all = max(pypi_index.all_versions)
        if target < max_all:
            raise ValueError(f"预发布版本号只升不降：目标 {target} 低于 PyPI 已有最新版本 {max_all}，禁止回退发布")

    if pypi_exists and tag_exists:
        return MainVersionCheckResult(
            target=target,
            already_released=True,
            pypi_exists=True,
            tag_exists=True,
            merged_on_main=merged_on_main,
            baseline_stable=max_published,
            current_dev_version=current_dev_version,
        )

    if pypi_exists or tag_exists or merged_on_main:
        # 半途中断态（例如已 Squash 合并到 main 但 PyPI 尚未上传，或 PyPI 已传但 Release Tag 还没建）：
        # 允许对当前最新版本幂等续跑 Publish MaiBot。
        return MainVersionCheckResult(
            target=target,
            already_released=False,
            pypi_exists=pypi_exists,
            tag_exists=tag_exists,
            merged_on_main=merged_on_main,
            baseline_stable=max_published,
            current_dev_version=current_dev_version,
        )

    # 全新版本号：必须严格高于已发布的 main / git tag / PyPI 正式版，且不能低于当前 dev 版本号。
    if max_published is not None:
        if allow_prerelease and target.is_prerelease:
            if target <= max_published:
                raise ValueError(f"预发布版本号只升不降：目标 {target} 必须严格高于已发布最新正式版 {max_published}")
        elif target <= max_published:
            raise ValueError(
                f"主程序版本号只升不降：目标 {target} 必须严格高于已发布最新版本 {max_published}"
                f"（如需发布补丁请使用 {next_patch_version(max_published)}）"
            )

    if target < current_dev_version:
        raise ValueError(
            f"主程序版本号只升不降：目标 {target} 低于当前 dev 分支 pyproject.toml 中的 {current_dev_version}"
        )

    check_version_jump(target, max_published, allow_large_jump=allow_large_jump, label="主程序")
    return MainVersionCheckResult(
        target=target,
        already_released=False,
        pypi_exists=False,
        tag_exists=False,
        merged_on_main=False,
        baseline_stable=max_published,
        current_dev_version=current_dev_version,
    )


def resolve_and_validate_webui_version(
    *,
    requested: Optional[str],
    current_dev_version: Version,
    pypi_index: PyPIReleaseIndex,
    dev_dashboard_tree: Optional[str],
    main_dashboard_tree: Optional[str],
    release_branch_dashboard_tree: Optional[str] = None,
    allow_large_jump: bool = False,
) -> WebUIVersionPlan:
    """解析并校验 WebUI 正式版本号：保证只升不降且绝不复用已发布旧包掩盖新前端改动。"""
    latest_stable = pypi_index.latest_stable
    changed_vs_main = (
        dev_dashboard_tree is not None and main_dashboard_tree is not None and dev_dashboard_tree != main_dashboard_tree
    )
    matches_release_branch = (
        dev_dashboard_tree is not None
        and release_branch_dashboard_tree is not None
        and dev_dashboard_tree == release_branch_dashboard_tree
    )

    if requested is not None:
        target = parse_stable_version(requested)
        if latest_stable is not None and target < latest_stable:
            raise ValueError(f"WebUI 版本号只升不降：指定版本 {target} 低于 PyPI 已发布最新正式版 {latest_stable}")
        if target < current_dev_version:
            raise ValueError(
                f"WebUI 版本号只升不降：指定版本 {target} 低于当前 dev 分支 dashboard/package.json 的 {current_dev_version}"
            )
        check_version_jump(
            target, latest_stable or current_dev_version, allow_large_jump=allow_large_jump, label="WebUI"
        )
    else:
        # 未显式指定 --webui：
        # 1) dev 已经严格高于 PyPI 最新正式版 -> 直接沿用 dev 当前版本号（保证重跑幂等不跳号）；
        # 2) dev <= PyPI 最新正式版且 dashboard/ 有改动 -> 自动 patch + 1；
        # 3) dashboard/ 相对 main 无改动 -> 可安全复用 PyPI 已有正式版。
        if latest_stable is None or current_dev_version > latest_stable:
            target = current_dev_version
        elif changed_vs_main and not matches_release_branch:
            target = next_patch_version(latest_stable)
        else:
            target = latest_stable

    already_on_pypi = pypi_index.has_version(target)
    if already_on_pypi and changed_vs_main and not matches_release_branch:
        suggested = next_patch_version(max(target, latest_stable) if latest_stable is not None else target)
        raise ValueError(
            f"PyPI 已存在正式版 maibot-dashboard=={target}，但当前 dashboard/ 相比 main 有新改动；"
            f"PyPI 不允许覆盖已发布包，请将 WebUI 版本推进至 {suggested}（例如传入 --webui {suggested}）。"
        )

    return WebUIVersionPlan(
        target=target,
        needs_dev_bump=target != current_dev_version,
        already_on_pypi=already_on_pypi,
        dashboard_changed_vs_main=changed_vs_main,
        latest_pypi_stable=latest_stable,
    )


def _commit_parents(repo_root: Path, sha: str) -> List[str]:
    """读取提交的父提交列表，用于校验线性历史与基准提交。"""
    res = _git_output(repo_root, "rev-list", "--parents", "-n", "1", sha, check=False)
    if res.returncode != 0:
        return []
    parts = res.stdout.strip().split()
    return parts[1:] if len(parts) > 1 else []


def release_branch_matches_dev(repo_root: Path, candidate_sha: str, dev_head: str, main_head: str) -> bool:
    """判断发布分支提交是否与当前 dev HEAD 严格一致（支持线性直切与基于 main 的线性快照提交）。"""
    if _git_output(repo_root, "cat-file", "-e", f"{candidate_sha}^{{commit}}", check=False).returncode != 0:
        _git_output(repo_root, "fetch", "origin", candidate_sha, check=False)
        if _git_output(repo_root, "cat-file", "-e", f"{candidate_sha}^{{commit}}", check=False).returncode != 0:
            return False

    dev_tree_res = _git_output(repo_root, "rev-parse", f"{dev_head}^{{tree}}", check=False)
    if dev_tree_res.returncode != 0:
        return False
    dev_tree = dev_tree_res.stdout.strip()
    main_is_ancestor = (
        _git_output(repo_root, "merge-base", "--is-ancestor", main_head, dev_head, check=False).returncode == 0
    )

    def _matches_dev_base(commit_sha: str) -> bool:
        if main_is_ancestor:
            return commit_sha == dev_head
        if _commit_parents(repo_root, commit_sha) != [main_head]:
            return False
        body_res = _git_output(repo_root, "log", "-1", "--format=%B", commit_sha, check=False)
        if body_res.returncode != 0:
            return False
        if f"Source-Commit: {dev_head}" not in {line.strip() for line in body_res.stdout.splitlines()}:
            return False
        cand_tree_res = _git_output(repo_root, "rev-parse", f"{commit_sha}^{{tree}}", check=False)
        return cand_tree_res.returncode == 0 and cand_tree_res.stdout.strip() == dev_tree

    if _matches_dev_base(candidate_sha):
        return True

    parents = _commit_parents(repo_root, candidate_sha)
    if len(parents) != 1 or not _matches_dev_base(parents[0]):
        return False

    diff_res = _git_output(repo_root, "diff", "--name-only", dev_head, candidate_sha, check=False)
    if diff_res.returncode != 0:
        return False
    changed = diff_res.stdout.splitlines()
    return all(line.strip() in ("pyproject.toml", "requirements.txt") for line in changed if line.strip())


def validate_attachments(
    paths: Iterable[Path],
    *,
    reserved_names: Sequence[str] = (),
) -> List[Path]:
    """校验待上传的额外 Release 附件路径，拦截不存在、空文件、重名或冲突文件名。"""
    resolved: List[Path] = []
    seen_names: Set[str] = set()
    reserved = set(reserved_names)

    for raw_path in paths:
        path = raw_path.expanduser().resolve()
        if not path.exists():
            raise ValueError(f"附件文件不存在: {raw_path}")
        if not path.is_file():
            raise ValueError(f"附件路径不是普通文件: {raw_path}")
        if path.stat().st_size == 0:
            raise ValueError(f"附件文件为空（0 字节），拒绝上传: {raw_path}")
        if path.name in seen_names:
            raise ValueError(f"存在同名附件，无法重复上传: {path.name}")
        if path.name in reserved:
            raise ValueError(f"附件文件名与自动构建产物冲突: {path.name}")
        seen_names.add(path.name)
        resolved.append(path)

    return resolved


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="MaiBot 发布版本与发布分支校验工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_branch = subparsers.add_parser(
        "check-release-branch",
        help="校验发布分支候选提交是否与当前 dev/main 基准严格一致",
    )
    check_branch.add_argument("--repo", type=Path, default=Path("."), help="Git 仓库根目录")
    check_branch.add_argument("--candidate", required=True, help="待校验的发布分支 HEAD 提交")
    check_branch.add_argument("--dev", required=True, help="当前 dev 分支提交")
    check_branch.add_argument("--main", required=True, help="当前 main 分支提交")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "check-release-branch":
        return 0 if release_branch_matches_dev(args.repo, args.candidate, args.dev, args.main) else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
