"""从 Git 提交历史生成符合 MaiBot 规范的 Changelog 草稿。"""

from datetime import date
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import argparse
import re
import subprocess


CONVENTIONAL_RE = re.compile(r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?:\s*(?P<subject>.+)$")
MERGE_RE = re.compile(r"^merge\b", re.IGNORECASE)
IGNORED_SCOPES = {"deps", "deps-dev", "release"}
IGNORED_SUBJECT_PATTERNS = (
    re.compile(r"更新\s+dashboard\s+dev\s+依赖", re.IGNORECASE),
    re.compile(r"^bump\s+version\b", re.IGNORECASE),
    re.compile(r"^bump\s+\S+\s+from\s+\S+\s+to\s+\S+", re.IGNORECASE),
    re.compile(r"^(?:版本号提升|提升版本号|更新项目依赖|更新依赖版本)"),
    re.compile(r"^发布\s+\d+\.\d+\.\d+"),
)
IGNORED_TYPES = {"style"}


def _should_ignore(commit_type: Optional[str], scope: Optional[str], subject: str) -> bool:
    stripped = subject.strip()
    if not stripped or MERGE_RE.search(stripped):
        return True
    if commit_type and commit_type.lower() in IGNORED_TYPES:
        return True
    if scope and scope.strip().lower() in IGNORED_SCOPES:
        return True
    return any(pattern.search(stripped) for pattern in IGNORED_SUBJECT_PATTERNS)


def _format_entry(scope: Optional[str], subject: str) -> str:
    clean_scope = scope.strip() if scope else ""
    clean_subject = subject.strip()
    if clean_scope:
        return f"- **{clean_scope}**：{clean_subject}"
    return f"- {clean_subject}"


def classify_commits(subjects: Sequence[str]) -> Tuple[List[str], List[str]]:
    """将提交标题拆分为“主要功能”与“细节与修复”，过滤依赖与版本号噪音。"""
    features: List[str] = []
    details: List[str] = []

    for raw in subjects:
        line = raw.strip()
        if not line or MERGE_RE.search(line):
            continue

        match = CONVENTIONAL_RE.match(line)
        if match is not None:
            commit_type = match.group("type").lower()
            scope = match.group("scope")
            subject = match.group("subject").strip()
            if _should_ignore(commit_type, scope, subject):
                continue
            entry = _format_entry(scope, subject)
            if commit_type == "feat":
                features.append(entry)
            else:
                details.append(entry)
        else:
            if _should_ignore(None, None, line):
                continue
            details.append(f"- {line}")

    return features, details


def build_changelog_draft(
    subjects: Sequence[str],
    *,
    version: str,
    release_date: Optional[str] = None,
) -> str:
    """生成可直接粘贴至 changelogs/changelog.md 顶部的 Markdown 草稿。"""
    resolved_date = release_date or date.today().isoformat()
    features, details = classify_commits(subjects)

    lines: List[str] = [f"# [{version}] - {resolved_date}", ""]
    if features:
        lines.append("## 主要功能")
        lines.append("")
        lines.extend(features)
        lines.append("")
    if details:
        lines.append("## 细节与修复")
        lines.append("")
        lines.extend(details)
        lines.append("")
    if not features and not details:
        lines.append("（所选提交区间内无符合记录条件的变更）")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


STABLE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")


def select_latest_stable_tag(tags: Sequence[str]) -> str:
    """从按时间降序排列的 tag 列表中优先选择最近一个正式版 vX.Y.Z tag。"""
    cleaned = [tag.strip() for tag in tags if tag.strip()]
    for tag in cleaned:
        if STABLE_TAG_RE.fullmatch(tag):
            return tag
    if cleaned:
        return cleaned[0]
    raise ValueError("未找到可用的 v*.*.* 发布 tag，请通过 --from-ref 手动指定起始引用")


def resolve_latest_tag(repo: Path) -> str:
    """查找当前历史中最近一个正式版基线引用（兼容 Squash 合并后 tag 不在 dev 祖先链的场景）。"""
    all_tags_output = subprocess.check_output(
        ["git", "-C", str(repo), "tag", "--sort=-v:refname", "--list", "v*.*.*"],
        text=True,
    )
    all_tags = [line.strip() for line in all_tags_output.splitlines() if line.strip()]
    if all_tags:
        latest = select_latest_stable_tag(all_tags)
        is_ancestor = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", latest, "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if is_ancestor.returncode == 0:
            return latest
        # main 采用 Squash 合并时，vX.Y.Z tag 不在 dev 祖先链中；尝试定位 dev 上对应的发版准备提交作为切点。
        prep_commit = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "log",
                "-n",
                "1",
                "--fixed-strings",
                f"--grep=准备发布 {latest}",
                "--format=%H",
                "HEAD",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if prep_commit.returncode == 0 and prep_commit.stdout.strip():
            return prep_commit.stdout.strip()

    output = subprocess.check_output(
        ["git", "-C", str(repo), "tag", "--merged", "HEAD", "--sort=-creatordate", "--list", "v*.*.*"],
        text=True,
    )
    tags = [line for line in output.splitlines() if line.strip()]
    if tags:
        return select_latest_stable_tag(tags)
    return subprocess.check_output(
        ["git", "-C", str(repo), "describe", "--tags", "--abbrev=0", "--match", "v*.*.*"],
        text=True,
    ).strip()


def read_commit_subjects(repo: Path, from_ref: str, to_ref: str) -> List[str]:
    """读取 from_ref..to_ref 区间内的非合并提交标题。"""
    output = subprocess.check_output(
        ["git", "-C", str(repo), "log", "--no-merges", "--pretty=format:%s", f"{from_ref}..{to_ref}"],
        text=True,
    )
    return [line for line in output.splitlines() if line.strip()]


def has_changelog_section(changelog_text: str, version: str) -> bool:
    """检查 changelog 中是否已存在指定版本的章节标题（# [version]）。"""
    prefix = f"# [{version}]"
    for line in changelog_text.splitlines():
        stripped = line.strip()
        if stripped == prefix or stripped.startswith(f"{prefix} "):
            return True
    return False


def insert_changelog_section(changelog_text: str, draft: str) -> str:
    """将新版本草稿幂等地插入到顶层标题（如 # 更新日志）之后、首个历史版本之前。"""
    normalized_draft = draft.strip() + "\n"
    lines = changelog_text.splitlines(keepends=True)
    insert_at = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("# ["):
            insert_at = idx
            break
        if idx == 0 and stripped.startswith("# ") and not stripped.startswith("# ["):
            insert_at = 1
            while insert_at < len(lines) and not lines[insert_at].strip():
                insert_at += 1
            break

    before = "".join(lines[:insert_at])
    after = "".join(lines[insert_at:])
    if before and not before.endswith("\n\n"):
        before = before.rstrip("\r\n") + "\n\n"
    if after:
        return f"{before}{normalized_draft}\n{after.lstrip()}"
    return f"{before}{normalized_draft}"


def ensure_changelog_section(
    changelog_path: Path,
    *,
    version: str,
    repo: Path,
    from_ref: str = "",
    to_ref: str = "HEAD",
    release_date: Optional[str] = None,
) -> bool:
    """若 changelog 尚无该版本章节则自动生成并插入；已有章节时保持原样（幂等）。"""
    existing = changelog_path.read_text(encoding="utf-8")
    if has_changelog_section(existing, version):
        return False

    resolved_from = from_ref or resolve_latest_tag(repo)
    subjects = read_commit_subjects(repo, resolved_from, to_ref)
    draft = build_changelog_draft(subjects, version=version, release_date=release_date)
    updated = insert_changelog_section(existing, draft)
    changelog_path.write_text(updated, encoding="utf-8")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="目标版本号，例如 1.5.0 或 1.5.0rc1")
    parser.add_argument("--from-ref", default="", help="起始 ref（默认自动取最近一个 v*.*.* tag）")
    parser.add_argument("--to-ref", default="HEAD", help="结束 ref（默认 HEAD）")
    parser.add_argument("--date", dest="release_date", default="", help="发布日期 YYYY-MM-DD（默认今天）")
    parser.add_argument("--repo", type=Path, default=Path("."), help="Git 仓库路径")
    parser.add_argument("--output", type=Path, default=None, help="可选输出文件路径，不填则打印到标准输出")
    args = parser.parse_args()

    from_ref = args.from_ref or resolve_latest_tag(args.repo)
    subjects = read_commit_subjects(args.repo, from_ref, args.to_ref)
    draft = build_changelog_draft(
        subjects,
        version=args.version,
        release_date=args.release_date or None,
    )
    if args.output is not None:
        args.output.write_text(draft, encoding="utf-8")
    else:
        print(draft, end="")


if __name__ == "__main__":
    main()
