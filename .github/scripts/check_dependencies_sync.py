"""校验 pyproject.toml 与 requirements.txt 的运行时依赖保持同步。"""

from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import argparse
import re
import sys
import tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[2]
INLINE_COMMENT_RE = re.compile(r"(?:^|\s+)#.*$")


def _normalize_requirement(raw: str) -> str:
    req = Requirement(raw)
    name = canonicalize_name(req.name)
    extras = f"[{','.join(sorted(e.lower() for e in req.extras))}]" if req.extras else ""
    specifier = str(req.specifier)
    url = f" @ {req.url}" if req.url else ""
    marker = f"; {req.marker}" if req.marker else ""
    return f"{name}{extras}{specifier}{url}{marker}"


def _build_normalized_map(entries: Iterable[str], source_label: str) -> Dict[str, str]:
    normalized: Dict[str, str] = {}
    for raw in entries:
        key = _normalize_requirement(raw)
        if key in normalized:
            raise ValueError(f"{source_label} 中存在重复依赖声明: {raw!r} 与 {normalized[key]!r}")
        normalized[key] = raw
    return normalized


def _parse_pyproject_dependencies(pyproject_path: Path) -> List[str]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    dependencies = data["project"]["dependencies"]
    return [item.strip() for item in dependencies if item.strip()]


def _parse_requirements_txt(requirements_path: Path) -> List[str]:
    entries: List[str] = []
    for line in requirements_path.read_text(encoding="utf-8").splitlines():
        cleaned = INLINE_COMMENT_RE.sub("", line).strip()
        if cleaned:
            entries.append(cleaned)
    return entries


def compare_dependencies(pyproject_path: Path, requirements_path: Path) -> Tuple[List[str], List[str]]:
    pyproject_map = _build_normalized_map(_parse_pyproject_dependencies(pyproject_path), str(pyproject_path))
    requirements_map = _build_normalized_map(_parse_requirements_txt(requirements_path), str(requirements_path))

    only_in_pyproject = sorted(pyproject_map[key] for key in pyproject_map.keys() - requirements_map.keys())
    only_in_requirements = sorted(requirements_map[key] for key in requirements_map.keys() - pyproject_map.keys())
    return only_in_pyproject, only_in_requirements


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="校验 pyproject.toml 与 requirements.txt 依赖是否同步")
    parser.add_argument("--pyproject", type=Path, default=PROJECT_ROOT / "pyproject.toml")
    parser.add_argument("--requirements", type=Path, default=PROJECT_ROOT / "requirements.txt")
    args = parser.parse_args(argv)

    try:
        only_in_pyproject, only_in_requirements = compare_dependencies(args.pyproject, args.requirements)
    except ValueError as exc:
        print(f"依赖校验失败：{exc}", file=sys.stderr)
        return 1

    if only_in_pyproject or only_in_requirements:
        print("检测到 pyproject.toml 与 requirements.txt 依赖不同步：", file=sys.stderr)
        if only_in_pyproject:
            print("  仅存在于 pyproject.toml：", file=sys.stderr)
            for item in only_in_pyproject:
                print(f"    + {item}", file=sys.stderr)
        if only_in_requirements:
            print("  仅存在于 requirements.txt：", file=sys.stderr)
            for item in only_in_requirements:
                print(f"    - {item}", file=sys.stderr)
        print("请同步更新两个文件后再提交。", file=sys.stderr)
        return 1

    print("pyproject.toml 与 requirements.txt 依赖完全同步。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
