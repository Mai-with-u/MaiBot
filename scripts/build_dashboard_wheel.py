"""将已编译的 dashboard/dist 打包为离线可安装的 maibot-dashboard PEP 427 wheel。"""

from pathlib import Path
from typing import List, Tuple

import argparse
import base64
import hashlib
import json
import re
import tomllib
import zipfile


EXACT_DASHBOARD_PIN_RE = re.compile(r"^maibot[-_]dashboard\s*==\s*(?P<version>[^,;\s]+)$", re.IGNORECASE)
INIT_PY = 'from .resources import get_dist_path\n\n__all__ = ["get_dist_path"]\n'
RESOURCES_PY = 'from pathlib import Path\n\n\ndef get_dist_path() -> Path:\n    return Path(__file__).parent / "dist"\n'


def resolve_wheel_version(pyproject_path: Path, package_json_path: Path) -> str:
    """解析目标 wheel 版本：若 pyproject.toml 使用 == 精确锁定则沿用该版本，否则读取 dashboard/package.json。"""
    pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    dependencies = pyproject_data.get("project", {}).get("dependencies", [])
    for item in dependencies:
        if not isinstance(item, str):
            continue
        match = EXACT_DASHBOARD_PIN_RE.match(item.strip())
        if match is not None:
            return match.group("version")

    package_data = json.loads(package_json_path.read_text(encoding="utf-8"))
    version = str(package_data.get("version", "")).strip()
    if not version:
        raise ValueError(f"{package_json_path} 缺少有效的 version 字段")
    return version


def _record_digest(payload: bytes) -> str:
    digest = hashlib.sha256(payload).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"sha256={encoded}"


def build_wheel(dist_dir: Path, output_dir: Path, version: str) -> Path:
    """仅使用标准库将前端静态产物目录打包为 py3-none-any wheel。"""
    if not (dist_dir / "index.html").is_file():
        raise ValueError(f"前端构建目录缺少 index.html: {dist_dir}")

    normalized_version = re.sub(r"[^\w\d.]+", "_", version.strip())
    if not normalized_version:
        raise ValueError(f"无效的 wheel 版本号: {version}")

    output_dir.mkdir(parents=True, exist_ok=True)
    dist_info = f"maibot_dashboard-{normalized_version}.dist-info"
    wheel_path = output_dir / f"maibot_dashboard-{normalized_version}-py3-none-any.whl"

    metadata_bytes = (
        "Metadata-Version: 2.1\n"
        "Name: maibot-dashboard\n"
        f"Version: {version.strip()}\n"
        "Summary: MaiBot WebUI static assets\n"
        "Requires-Python: >=3.10\n"
    ).encode("utf-8")
    wheel_meta_bytes = (
        "Wheel-Version: 1.0\nGenerator: maibot-build-dashboard-wheel\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    ).encode("utf-8")

    entries: List[Tuple[str, bytes]] = [
        ("maibot_dashboard/__init__.py", INIT_PY.encode("utf-8")),
        ("maibot_dashboard/resources.py", RESOURCES_PY.encode("utf-8")),
    ]
    for path in sorted(dist_dir.rglob("*")):
        if path.is_file():
            rel = path.relative_to(dist_dir).as_posix()
            entries.append((f"maibot_dashboard/dist/{rel}", path.read_bytes()))
    entries.append((f"{dist_info}/METADATA", metadata_bytes))
    entries.append((f"{dist_info}/WHEEL", wheel_meta_bytes))

    record_lines: List[str] = []
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for arcname, data in entries:
            archive.writestr(arcname, data)
            record_lines.append(f"{arcname},{_record_digest(data)},{len(data)}")
        record_path = f"{dist_info}/RECORD"
        record_lines.append(f"{record_path},,")
        archive.writestr(record_path, ("\n".join(record_lines) + "\n").encode("utf-8"))

    return wheel_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True, help="已编译的前端 dist 目录")
    parser.add_argument("--output", type=Path, required=True, help="wheel 输出目录")
    parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"), help="主程序 pyproject.toml 路径")
    parser.add_argument(
        "--package-json",
        type=Path,
        default=Path("dashboard/package.json"),
        help="dashboard/package.json 路径",
    )
    parser.add_argument("--version", default="", help="可选显式覆盖版本号")
    args = parser.parse_args()

    version = args.version.strip() or resolve_wheel_version(args.pyproject, args.package_json)
    wheel_path = build_wheel(args.dist, args.output, version)
    print(wheel_path)


if __name__ == "__main__":
    main()
