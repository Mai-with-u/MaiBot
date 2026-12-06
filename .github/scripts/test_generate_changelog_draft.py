from pathlib import Path

import sys

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_build_changelog_draft_groups_features_and_fixes_and_filters_noise() -> None:
    import generate_changelog_draft as gen

    commits = [
        ("feat(maisaka): 支持多图上下文懒加载 (#2601)", "feat(maisaka): 支持多图上下文懒加载 (#2601)"),
        ("fix(webui): 修复日志页清空后无法撤销", "fix(webui): 修复日志页清空后无法撤销"),
        ("perf(db): 优化 SQLite 连接池页缓存", "perf(db): 优化 SQLite 连接池页缓存"),
        (
            "chore: 更新 dashboard dev 依赖至 1.10.9.dev20261206631",
            "chore: 更新 dashboard dev 依赖至 1.10.9.dev20261206631",
        ),
        (
            "build(deps): bump cookie in /pet-clients/desktop/src-tauri",
            "build(deps): bump cookie in /pet-clients/desktop/src-tauri",
        ),
        ("chore(release): bump version to 1.5.0", "chore(release): bump version to 1.5.0"),
        ("style(dashboard): 格式化样式表", "style(dashboard): 格式化样式表"),
        ("ci: 增加 Pyright 类型门禁", "ci: 增加 Pyright 类型门禁"),
        ("Merge branch 'dev' into dev", "Merge branch 'dev' into dev"),
    ]
    subjects = [c[0] for c in commits]
    draft = gen.build_changelog_draft(subjects, version="1.5.0", release_date="2026-12-06")

    assert "# [1.5.0] - 2026-12-06" in draft
    assert "## 主要功能" in draft
    assert "## 细节与修复" in draft
    assert "支持多图上下文懒加载" in draft
    assert "修复日志页清空后无法撤销" in draft
    assert "优化 SQLite 连接池页缓存" in draft
    assert "增加 Pyright 类型门禁" in draft
    # 依赖更新、版本号提升、纯格式化与合并提交按 AGENTS.md 规则不写入 changelog
    assert "dashboard dev 依赖" not in draft
    assert "bump cookie" not in draft
    assert "bump version" not in draft
    assert "格式化样式表" not in draft
    assert "Merge branch" not in draft


def test_build_changelog_draft_handles_empty_sections() -> None:
    import generate_changelog_draft as gen

    draft = gen.build_changelog_draft(["fix(core): 修复边界空指针"], version="1.4.10", release_date="2026-12-06")
    assert "# [1.4.10] - 2026-12-06" in draft
    assert "## 主要功能" not in draft
    assert "## 细节与修复" in draft
    assert "- **core**：修复边界空指针" in draft


def test_select_latest_stable_tag_prefers_stable_over_prerelease() -> None:
    import generate_changelog_draft as gen

    assert gen.select_latest_stable_tag(["v1.5.0rc2", "v1.5.0rc1", "v1.4.9", "v1.4.8"]) == "v1.4.9"
    assert gen.select_latest_stable_tag(["v1.5.0rc1"]) == "v1.5.0rc1"
