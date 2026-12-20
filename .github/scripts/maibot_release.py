"""主程序发布检查：构建产物在验证、重试和上传阶段保持相同字节。"""

from email.parser import BytesParser
from pathlib import Path
from typing import Any, Dict, List, Set
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import tomllib
import zipfile

from release_dependencies import run_with_published_package
from release_version import parse_release_version


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pypi_files(name: str, version: str) -> Dict[str, str]:
    request = Request(f"https://pypi.org/pypi/{name}/{version}/json", headers={"User-Agent": "MaiBot-release"})
    try:
        with urlopen(request, timeout=30) as response:
            data = json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            return {}
        raise
    return {file["filename"]: file["digests"]["sha256"] for file in data["urls"]}


def release_notes(changelog: str, version: str) -> str:
    match = re.search(rf"^# \[{re.escape(version)}\][^\n]*\n(?P<body>.*?)(?=^# \[|\Z)", changelog, re.M | re.S)
    if match is None or not match["body"].strip():
        raise ValueError(f"changelog.md 中缺少 {version} 的发布说明")
    return match["body"].strip() + "\n"


def prepare(source: Path, destination: Path, version: str, *, allow_prerelease: bool = False) -> None:
    parsed = parse_release_version(version, allow_prerelease=allow_prerelease)
    if str(parsed) != version:
        raise ValueError(f"输入版本号必须不带 v 前缀且符合规范格式: {version!r}")
    is_prerelease = parsed.is_prerelease
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["name"].lower() != "maibot" or project["version"] != version:
        raise ValueError("输入版本号必须与主程序 pyproject.toml 一致")
    dashboard = next(
        Requirement(item) for item in project["dependencies"] if Requirement(item).name == "maibot-dashboard"
    )
    specs = list(dashboard.specifier)
    if len(specs) != 1 or specs[0].operator != "==":
        raise ValueError("主程序依赖必须使用 == 固定已发布的 Dashboard 版本")
    if not is_prerelease and Version(specs[0].version).is_prerelease:
        raise ValueError("请先运行 Prepare Main Release，固定已发布的 Dashboard 正式版本")
    if not pypi_files("maibot-dashboard", specs[0].version):
        raise ValueError("主程序依赖的 Dashboard 版本尚未发布到 PyPI")
    commit = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    destination.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": version,
        "tag": f"v{version}",
        "commit": commit,
        "prerelease": is_prerelease,
        "files": {},
    }
    (destination / "release.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    notes = release_notes((source / "changelogs/changelog.md").read_text(encoding="utf-8"), version)
    (destination / "notes.md").write_text(notes, encoding="utf-8")


def built_in_plugin_files(source: Path) -> Set[str]:
    root = source / "src/plugins/built_in"
    plugin_dirs = {path.parent for pattern in ("*/plugin.py", "*/_manifest.json") for path in root.glob(pattern)}
    if not plugin_dirs:
        raise ValueError(f"源码中没有内置插件: {root}")
    required: Set[str] = set()
    for plugin_dir in plugin_dirs:
        required.add((plugin_dir / "_manifest.json").relative_to(source).as_posix())
        for path in plugin_dir.rglob("*"):
            if (
                not path.is_file()
                or any(
                    part.startswith(".") or part in {"tests", "__pycache__"}
                    for part in path.relative_to(plugin_dir).parts
                )
                or path.name in {"config.toml", "pyproject.toml", "requirements.txt"}
            ):
                continue
            required.add(path.relative_to(source).as_posix())
    return required


def resource_files(source: Path) -> Dict[str, str]:
    resources: Dict[str, str] = {}
    for directory in ("prompts", "locales"):
        for path in (source / directory).rglob("*"):
            if path.is_file() and path.suffix in {".prompt", ".toml", ".json"}:
                relative = path.relative_to(source).as_posix()
                resources[relative] = f"src/_resources/{relative}"
    for path in (source / "src/desktop_pet").rglob("*"):
        if (
            path.is_file()
            and path.suffix != ".py"
            and not any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(source).parts)
        ):
            relative = path.relative_to(source).as_posix()
            resources[relative] = relative
    return resources


def audit_names(names: List[str], required: Set[str], prefix: str = "") -> None:
    paths = {name.removeprefix(prefix) for name in names}
    for name in paths:
        parts = Path(name).parts
        if (
            "__pycache__" in parts
            or ".." in parts
            or name.startswith(("config/", "data/", "logs/", "temp/", "plugins/", "src/data/"))
        ):
            raise ValueError(f"构建产物包含非发布文件: {name}")
    if not required.issubset(paths):
        raise ValueError(f"构建产物缺少运行资源: {sorted(required - paths)}")
    if not prefix:
        for directory in ("prompts/zh-CN", "prompts/en-US", "prompts/ja-JP", "locales/zh-CN"):
            if not any(name.startswith(f"src/_resources/{directory}/") for name in paths):
                raise ValueError(f"wheel 缺少资源目录: {directory}")


def read_manifest(directory: Path) -> Dict[str, Any]:
    manifest = json.loads((directory / "release.json").read_text(encoding="utf-8"))
    if re.fullmatch(r"[0-9a-f]{40}", manifest["commit"]) is None or manifest["tag"] != f"v{manifest['version']}":
        raise ValueError("发布清单中的提交或 tag 无效")
    return manifest


def distribution_files(directory: Path) -> List[Path]:
    files = list((directory / "dist").iterdir())
    # uv 生成 .gitignore；PyPA 上传时生成对应发行文件的签名证明，它们不属于包清单。
    attestations = {f"{path.name}.publish.attestation" for path in files if path.name.endswith((".whl", ".tar.gz"))}
    return sorted(path for path in files if path.name != ".gitignore" and path.name not in attestations)


def audit_distributions(distributions: List[Path], source: Path, expected_version: str) -> Dict[str, str]:
    """校验 wheel 与 sdist 的必需文件、禁止路径与版本元数据，返回文件名到 SHA256 的映射。"""
    plugin_files = built_in_plugin_files(source)
    resources = resource_files(source)
    required = (
        {
            "src/runtime.py",
            "src/cli/tool.py",
            "src/_resources/pyproject.toml",
            "src/_resources/EULA.md",
            "src/_resources/PRIVACY.md",
            "src/A_memorix/config_schema.json",
        }
        | plugin_files
        | set(resources.values())
    )
    sdist_required = (
        {
            "src/runtime.py",
            "src/cli/tool.py",
            "pyproject.toml",
            "EULA.md",
            "PRIVACY.md",
            "src/A_memorix/config_schema.json",
        }
        | plugin_files
        | set(resources)
    )
    if len(distributions) != 2:
        raise ValueError("必须恰好包含一个 wheel 和一个源码包")
    wheel = next((path for path in distributions if path.suffix == ".whl"), None)
    sdist = next((path for path in distributions if path.name.endswith(".tar.gz")), None)
    if wheel is None or sdist is None:
        raise ValueError("必须恰好包含一个 .whl 和一个 .tar.gz 构建产物")
    with zipfile.ZipFile(wheel) as archive:
        audit_names(archive.namelist(), required)
        metadata_path = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        metadata = BytesParser().parsebytes(archive.read(metadata_path))
        if metadata["Name"].lower() != "maibot" or metadata["Version"] != expected_version:
            raise ValueError("wheel 版本与发布清单不一致")
    with tarfile.open(sdist) as archive:
        audit_names(archive.getnames(), sdist_required, prefix=archive.getnames()[0].split("/")[0] + "/")
    return {path.name: digest(path) for path in distributions}


def audit(directory: Path, source: Path) -> None:
    manifest = read_manifest(directory)
    distributions = distribution_files(directory)
    manifest["files"] = audit_distributions(distributions, source, manifest["version"])
    (directory / "release.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def verify(directory: Path) -> Dict[str, Any]:
    manifest = read_manifest(directory)
    actual = {path.name: digest(path) for path in distribution_files(directory)}
    if len(actual) != 2 or actual != manifest["files"]:
        raise ValueError("发布产物校验和不一致；禁止重新构建后覆盖已上传的版本")
    return manifest


def compare_pypi(local: Dict[str, str], remote: Dict[str, str], complete: bool = False) -> None:
    for filename, checksum in remote.items():
        if local.get(filename) != checksum:
            raise ValueError(f"PyPI 已存在不同内容的文件: {filename}；禁止覆盖该版本")
    if complete and remote != local:
        raise ValueError("PyPI 尚未包含全部发布文件")


def check_pypi(directory: Path, complete: bool) -> None:
    manifest = verify(directory)
    remote: Dict[str, str] = {}
    # 上传后 PyPI 查询可能延迟可见；立即查询一次，再每 10 秒查询，最多等待 3 分钟。
    for attempt in range(19 if complete else 1):
        remote = pypi_files("maibot", manifest["version"])
        compare_pypi(manifest["files"], remote)
        if not complete or remote == manifest["files"]:
            return
        if attempt < 18:
            time.sleep(10)
    compare_pypi(manifest["files"], remote, complete=True)


def smoke(directory: Path) -> None:
    manifest = verify(directory)
    is_prerelease = bool(manifest.get("prerelease", Version(manifest["version"]).is_prerelease))
    work = Path(os.environ["RUNNER_TEMP"]) / "maibot-smoke"
    work.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("MAIBOT_INSTANCE_DIR", None)
    env.pop("MAIBOT_INITIALIZE_ONLY", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["UV_TOOL_DIR"] = str(work / "tools")
    env["UV_TOOL_BIN_DIR"] = str(work / "bin")
    wheel = next((directory / "dist").glob("*.whl")).resolve()
    # 从已校验的 wheel 读取依赖，重试旧产物时也不受当前分支版本变化影响。
    with zipfile.ZipFile(wheel) as archive:
        metadata_path = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        metadata = BytesParser().parsebytes(archive.read(metadata_path))
    requirements = [Requirement(item) for item in metadata.get_all("Requires-Dist", [])]
    dashboard = next(item for item in requirements if canonicalize_name(item.name) == "maibot-dashboard")
    specs = list(dashboard.specifier)
    if len(specs) != 1 or specs[0].operator != "==" or (not is_prerelease and Version(specs[0].version).is_prerelease):
        raise ValueError("发布 wheel 必须固定 Dashboard 正式版本")
    run_with_published_package(
        ["uv", "tool", "install", "--python", "3.13", str(wheel)],
        "maibot-dashboard",
        specs[0].version,
        cwd=work,
        env=env,
        timeout=600,
    )
    executable = work / "bin" / ("maibot.exe" if os.name == "nt" else "maibot")
    instance = work / "instance"
    for args in (["--help"], ["--version"], ["init", "-d", str(instance)]):
        subprocess.run([str(executable), *args], cwd=work, env=env, check=True, timeout=60)
    config_files = sorted((instance / "config").glob("*.toml"))
    if {path.name for path in config_files} != {"bot_config.toml", "model_config.toml"}:
        raise ValueError("init 未生成预期配置")
    original = {path.name: digest(path) for path in config_files}
    subprocess.run([str(executable), "init", "-d", str(instance)], cwd=work, env=env, check=True, timeout=60)
    if original != {path.name: digest(path) for path in config_files} or (instance / "data" / "MaiBot.db").exists():
        raise ValueError("重复初始化修改了配置或创建了数据库")


def is_publish_run(repo: str, run_id: str) -> bool:
    run = json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/actions/runs/{int(run_id)}"], text=True))
    return (
        run["event"] in {"push", "workflow_dispatch"}
        and run["path"] == ".github/workflows/publish-maibot.yml"
        and run["head_repository"] is not None
        and run["head_repository"]["full_name"] == repo
        and run["display_title"].endswith("(publish)")
    )


def find_recoverable_run_id(repo: str, version: str, *, expected_commit: str = "", requested_run: str = "") -> str:
    """若 PyPI 已存在该版本文件，从同仓库未过期 artifact 中筛选与目标提交匹配的最近一次构建 run ID。"""
    if requested_run:
        if not is_publish_run(repo, requested_run):
            raise ValueError(f"Run {requested_run} is not a MaiBot publishing run from {repo}")
        return requested_run
    remote = pypi_files("maibot", version)
    if not remote:
        return ""
    artifact_name = f"maibot-{version}"
    raw = subprocess.check_output(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/actions/artifacts?name={artifact_name}",
        ],
        text=True,
    )
    pages = json.loads(raw)
    candidates: List[Dict[str, Any]] = []
    for page in pages:
        for item in page.get("artifacts", []):
            if (
                isinstance(item, dict)
                and item.get("name") == artifact_name
                and not item.get("expired", False)
                and isinstance(item.get("workflow_run"), dict)
                and item["workflow_run"].get("id") is not None
            ):
                candidates.append(item)
    # A manual publish may run the workflow on main while building a different release ref.
    # The downloaded manifest binds that source commit before publication.
    candidates.sort(
        key=lambda item: (item["workflow_run"].get("head_sha") == expected_commit, item["created_at"]),
        reverse=True,
    )
    for item in candidates:
        run_id = str(item["workflow_run"]["id"])
        if is_publish_run(repo, run_id):
            return run_id
    raise ValueError(f"PyPI already contains maibot=={version}, but its original publishing artifact is unavailable")


def prepare_webui_pkg(version: str, dist_dir: Path, output_dir: Path) -> None:
    """组装 maibot-dashboard 发行包目录（供 Prepare Main Release 与 Publish WebUI Dist 共用）。"""
    parsed_version = Version(version)
    if str(parsed_version) != version:
        raise ValueError(f"WebUI 版本号不符合 PEP 440 规范: {version!r}")
    if not dist_dir.is_dir():
        raise FileNotFoundError(f"WebUI 构建产物目录不存在: {dist_dir}")

    if output_dir.exists():
        shutil.rmtree(output_dir)

    package_dir = output_dir / "maibot_dashboard"
    package_dir.mkdir(parents=True, exist_ok=True)

    (output_dir / "pyproject.toml").write_text(
        f"""[project]
name = "maibot-dashboard"
version = "{version}"
description = "MaiBot WebUI static assets"
readme = "README.md"
license = "GPL-3.0-only"
requires-python = ">=3.10"

[build-system]
requires = ["setuptools>=80.9.0", "wheel"]
build-backend = "setuptools.build_meta"

[tool.setuptools]
include-package-data = true

[tool.setuptools.packages.find]
where = ["."]
include = ["maibot_dashboard"]
exclude = ["maibot_dashboard.dist*"]

[tool.setuptools.package-data]
maibot_dashboard = ["dist/**"]
""",
        encoding="utf-8",
    )
    (output_dir / "README.md").write_text(
        "# MaiBot WebUI Dist\n\n该包仅包含 MaiBot WebUI 的前端构建产物（dist）。\n",
        encoding="utf-8",
    )
    (package_dir / "__init__.py").write_text(
        'from .resources import get_dist_path\n\n__all__ = ["get_dist_path"]\n',
        encoding="utf-8",
    )
    (package_dir / "resources.py").write_text(
        'from pathlib import Path\n\ndef get_dist_path() -> Path:\n    return Path(__file__).parent / "dist"\n',
        encoding="utf-8",
    )
    shutil.copytree(dist_dir, package_dir / "dist", symlinks=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=(
            "prepare",
            "prepare-webui-pkg",
            "audit",
            "verify",
            "smoke",
            "pypi-check",
            "pypi-verify",
            "find-recovery",
        ),
    )
    parser.add_argument("--source", type=Path, default=Path("source"))
    parser.add_argument("--directory", type=Path, default=Path("release-dist"))
    parser.add_argument("--dist", type=Path, default=Path("dashboard/dist"))
    parser.add_argument("--out", type=Path, default=Path(".webui_dist_pkg"))
    parser.add_argument("--version")
    parser.add_argument("--repo", default="")
    parser.add_argument("--expected-commit", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--allow-prerelease", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        if not args.version:
            parser.error("prepare 需要 --version")
        prepare(args.source, args.directory, args.version, allow_prerelease=args.allow_prerelease)
    elif args.command == "prepare-webui-pkg":
        if not args.version:
            parser.error("prepare-webui-pkg 需要 --version")
        prepare_webui_pkg(args.version, args.dist, args.out)
    elif args.command == "audit":
        audit(args.directory, args.source)
    elif args.command == "smoke":
        smoke(args.directory)
    elif args.command == "find-recovery":
        if not args.version or not args.repo:
            parser.error("find-recovery 需要 --version 与 --repo")
        run_id = find_recoverable_run_id(
            args.repo, args.version, expected_commit=args.expected_commit, requested_run=args.run_id
        )
        if run_id:
            print(run_id)
    elif args.command.startswith("pypi-"):
        check_pypi(args.directory, complete=args.command == "pypi-verify")
    else:
        manifest = verify(args.directory)
        if args.version and manifest["version"] != args.version:
            raise ValueError("复用产物的版本与本次输入不一致")
        if os.environ.get("GITHUB_OUTPUT"):
            is_prerelease = bool(manifest.get("prerelease", Version(manifest["version"]).is_prerelease))
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                for key in ("version", "tag", "commit"):
                    output.write(f"{key}={manifest[key]}\n")
                output.write(f"prerelease={'true' if is_prerelease else 'false'}\n")


if __name__ == "__main__":
    main()
