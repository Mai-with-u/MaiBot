from pathlib import Path

from packaging.version import Version

import json
import pytest
import subprocess
import sys
import tomllib

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_parse_release_version_accepts_canonical_and_single_v() -> None:
    import release_version as rv

    assert rv.parse_release_version("1.4.10") == Version("1.4.10")
    assert rv.parse_release_version("v1.4.10") == Version("1.4.10")
    assert rv.parse_release_version("V2.0.0") == Version("2.0.0")
    assert rv.parse_release_version("v1.5.0rc1", allow_prerelease=True) == Version("1.5.0rc1")
    assert rv.parse_release_version("1.5.0a2", allow_prerelease=True) == Version("1.5.0a2")


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "v",
        "vv1.4.10",
        "1.4",
        "1.4.10.1",
        "1.04.10",
        "v1.4.10 ",
        "1.4 .10",
        "1.4.10-rc1",
        "1.4.10rc1",
        "1.4.10.post1",
        "1.4.10.dev1",
        "1.4.10+local",
        "1!1.4.10",
        "latest",
        "v1.4.10;rm -rf /",
    ],
)
def test_parse_release_version_rejects_malformed_inputs(bad_input: str) -> None:
    import release_version as rv

    with pytest.raises(ValueError):
        rv.parse_release_version(bad_input)


def test_parse_release_version_rejects_noncanonical_prerelease() -> None:
    import release_version as rv

    with pytest.raises(ValueError):
        rv.parse_release_version("1.5.0-rc1", allow_prerelease=True)
    with pytest.raises(ValueError):
        rv.parse_release_version("1.5.0rc01", allow_prerelease=True)


def test_structured_pyproject_bump_preserves_comments_and_is_idempotent(tmp_path: Path) -> None:
    import release_version as rv

    pyproject = tmp_path / "pyproject.toml"
    original = (
        "# 顶部注释\n"
        "[project]\n"
        'name = "MaiBot"\n'
        'version = "1.4.9"  # 行尾注释\n'
        'dependencies = ["maibot-dashboard>=1.10.9.dev0"]\n'
    )
    pyproject.write_text(original, encoding="utf-8")

    assert rv.write_pyproject_version(pyproject, Version("1.4.10")) is True
    # 再次写入相同版本必须幂等返回 False
    assert rv.write_pyproject_version(pyproject, Version("1.4.10")) is False

    updated = pyproject.read_text(encoding="utf-8")
    assert "# 顶部注释" in updated
    assert "# 行尾注释" in updated
    assert tomllib.loads(updated)["project"]["version"] == "1.4.10"


def test_structured_package_json_and_pet_bumps_are_idempotent(tmp_path: Path) -> None:
    import release_version as rv

    pkg = tmp_path / "package.json"
    pkg.write_text('{\n  "name": "maibot-dashboard",\n  "version": "1.10.9"\n}\n', encoding="utf-8")
    assert rv.write_package_json_version(pkg, Version("1.10.10")) is True
    assert rv.write_package_json_version(pkg, Version("1.10.10")) is False
    assert json.loads(pkg.read_text(encoding="utf-8"))["version"] == "1.10.10"

    (tmp_path / "pet-clients/desktop/src-tauri").mkdir(parents=True)
    (tmp_path / "pet-clients/desktop/package.json").write_text(
        '{"name": "pet", "version": "1.0.1"}\n', encoding="utf-8"
    )
    (tmp_path / "pet-clients/desktop/src-tauri/tauri.conf.json").write_text(
        '{"productName": "pet", "version": "1.0.1"}\n', encoding="utf-8"
    )
    (tmp_path / "pet-clients/desktop/src-tauri/Cargo.toml").write_text(
        '[package]\nname = "maibot-desktop-pet"\nversion = "1.0.1"\n', encoding="utf-8"
    )
    (tmp_path / "pet-clients/desktop/src-tauri/Cargo.lock").write_text(
        '[[package]]\nname = "maibot-desktop-pet"\nversion = "1.0.1"\n\n'
        '[[package]]\nname = "other"\nversion = "0.1.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\n',
        encoding="utf-8",
    )

    changed = rv.write_pet_desktop_version(tmp_path, Version("1.0.2"))
    assert len(changed) == 4
    assert rv.write_pet_desktop_version(tmp_path, Version("1.0.2")) == []
    assert (
        tomllib.loads((tmp_path / "pet-clients/desktop/src-tauri/Cargo.lock").read_text(encoding="utf-8"))["package"][
            0
        ]["version"]
        == "1.0.2"
    )

    (tmp_path / "pet-clients/android/app").mkdir(parents=True)
    gradle = tmp_path / "pet-clients/android/app/build.gradle"
    gradle.write_text(
        'android {\n    defaultConfig {\n        versionCode 3\n        versionName "1.0.2"\n    }\n}\n',
        encoding="utf-8",
    )
    assert rv.write_pet_android_version(tmp_path, Version("1.0.3")) is True
    assert rv.write_pet_android_version(tmp_path, Version("1.0.3")) is False
    gradle_after = gradle.read_text(encoding="utf-8")
    assert "versionCode 4" in gradle_after
    assert 'versionName "1.0.3"' in gradle_after


def test_main_version_monotonicity_blocks_downgrade_and_large_jump() -> None:
    import release_version as rv

    pypi = rv.PyPIReleaseIndex(
        package="maibot",
        all_versions={Version("1.4.8"), Version("1.4.9")},
        stable_versions=(Version("1.4.8"), Version("1.4.9")),
    )

    # 严格递增通过
    ok = rv.validate_main_version_monotonicity(
        target=Version("1.4.10"),
        current_dev_version=Version("1.4.9"),
        origin_main_version=Version("1.4.9"),
        git_stable_tags=[Version("1.4.8"), Version("1.4.9")],
        pypi_index=pypi,
        tag_exists=False,
    )
    assert ok.already_released is False
    assert ok.baseline_stable == Version("1.4.9")

    # 降级回退到已发布的旧版本必须拦截
    with pytest.raises(ValueError, match="只升不降"):
        rv.validate_main_version_monotonicity(
            target=Version("1.4.8"),
            current_dev_version=Version("1.4.9"),
            origin_main_version=Version("1.4.9"),
            git_stable_tags=[Version("1.4.8"), Version("1.4.9")],
            pypi_index=pypi,
            tag_exists=True,
        )

    # 低于当前 dev 版本号拦截
    with pytest.raises(ValueError, match="低于当前 dev"):
        rv.validate_main_version_monotonicity(
            target=Version("1.4.10"),
            current_dev_version=Version("1.4.11"),
            origin_main_version=Version("1.4.9"),
            git_stable_tags=[Version("1.4.9")],
            pypi_index=pypi,
            tag_exists=False,
        )

    # 异常大跨度拦截（防止手滑把 1.4.10 输成 1.40.0、9.0.0、2.99.0 或 1.5.999）
    for bad_jump in ("9.0.0", "2.99.0", "1.5.999"):
        with pytest.raises(ValueError, match="allow-large-jump"):
            rv.validate_main_version_monotonicity(
                target=Version(bad_jump),
                current_dev_version=Version("1.4.9"),
                origin_main_version=Version("1.4.9"),
                git_stable_tags=[Version("1.4.9")],
                pypi_index=pypi,
                tag_exists=False,
            )

    # 预发布降级拦截（1.5.0rc2 已上 PyPI 时拒绝 1.5.0a1）
    pypi_with_pre = rv.PyPIReleaseIndex(
        package="maibot",
        all_versions={Version("1.4.9"), Version("1.5.0rc2")},
        stable_versions=(Version("1.4.9"),),
    )
    with pytest.raises(ValueError, match="只升不降"):
        rv.validate_main_version_monotonicity(
            target=Version("1.5.0a1"),
            current_dev_version=Version("1.4.9"),
            origin_main_version=Version("1.4.9"),
            git_stable_tags=[Version("1.4.9")],
            pypi_index=pypi_with_pre,
            tag_exists=False,
            allow_prerelease=True,
        )

    # 已 Squash 合并到 main 但 PyPI 尚未上传的半途中断态 -> 允许幂等续跑
    merged_before_pypi = rv.validate_main_version_monotonicity(
        target=Version("1.4.10"),
        current_dev_version=Version("1.4.10"),
        origin_main_version=Version("1.4.10"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi,
        tag_exists=False,
    )
    assert merged_before_pypi.already_released is False
    assert merged_before_pypi.merged_on_main is True
    assert merged_before_pypi.pypi_exists is False

    # 显式 --allow-large-jump 放行
    jumped = rv.validate_main_version_monotonicity(
        target=Version("9.0.0"),
        current_dev_version=Version("1.4.9"),
        origin_main_version=Version("1.4.9"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi,
        tag_exists=False,
        allow_large_jump=True,
    )
    assert jumped.target == Version("9.0.0")

    # 最新版本同时已在 PyPI 与 Tag 中存在 -> 幂等续跑态
    resumed = rv.validate_main_version_monotonicity(
        target=Version("1.4.9"),
        current_dev_version=Version("1.4.9"),
        origin_main_version=Version("1.4.9"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi,
        tag_exists=True,
    )
    assert resumed.already_released is True


def test_webui_version_plan_and_immutability_guardrail() -> None:
    import release_version as rv

    pypi = rv.PyPIReleaseIndex(
        package="maibot-dashboard",
        all_versions={Version("1.10.9")},
        stable_versions=(Version("1.10.9"),),
    )

    # 1) dev 已经领先于 PyPI（1.10.10 > 1.10.9） -> 直接沿用，不重复跳号
    plan1 = rv.resolve_and_validate_webui_version(
        requested=None,
        current_dev_version=Version("1.10.10"),
        pypi_index=pypi,
        dev_dashboard_tree="tree_new",
        main_dashboard_tree="tree_old",
    )
    assert plan1.target == Version("1.10.10")
    assert plan1.needs_dev_bump is False

    # 2) dev 停留在 1.10.9 且 dashboard/ 有改动 -> 自动 patch + 1
    plan2 = rv.resolve_and_validate_webui_version(
        requested=None,
        current_dev_version=Version("1.10.9"),
        pypi_index=pypi,
        dev_dashboard_tree="tree_new",
        main_dashboard_tree="tree_old",
    )
    assert plan2.target == Version("1.10.10")
    assert plan2.needs_dev_bump is True

    # 3) dashboard/ 无改动 -> 允许复用 PyPI 已有 1.10.9
    plan3 = rv.resolve_and_validate_webui_version(
        requested=None,
        current_dev_version=Version("1.10.9"),
        pypi_index=pypi,
        dev_dashboard_tree="tree_same",
        main_dashboard_tree="tree_same",
    )
    assert plan3.target == Version("1.10.9")
    assert plan3.already_on_pypi is True

    # 4) 显式指定已发布版本但 dashboard/ 有新改动 -> 拦截防止发旧前端
    with pytest.raises(ValueError, match="PyPI 不允许覆盖已发布包"):
        rv.resolve_and_validate_webui_version(
            requested="1.10.9",
            current_dev_version=Version("1.10.9"),
            pypi_index=pypi,
            dev_dashboard_tree="tree_new",
            main_dashboard_tree="tree_old",
        )

    # 5) 重试场景：1.10.10 已上传到 PyPI，但当前 dev dashboard/ 树与 release 分支完全一致 -> 允许幂等重试
    pypi_retry = rv.PyPIReleaseIndex(
        package="maibot-dashboard",
        all_versions={Version("1.10.9"), Version("1.10.10")},
        stable_versions=(Version("1.10.9"), Version("1.10.10")),
    )
    plan_retry = rv.resolve_and_validate_webui_version(
        requested="1.10.10",
        current_dev_version=Version("1.10.10"),
        pypi_index=pypi_retry,
        dev_dashboard_tree="tree_new",
        main_dashboard_tree="tree_old",
        release_branch_dashboard_tree="tree_new",
    )
    assert plan_retry.target == Version("1.10.10")
    assert plan_retry.already_on_pypi is True


def test_validate_attachments_guardrails(tmp_path: Path) -> None:
    import release_version as rv

    valid = tmp_path / "extra.zip"
    valid.write_bytes(b"payload")
    assert rv.validate_attachments([valid]) == [valid.resolve()]

    empty = tmp_path / "empty.zip"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="为空"):
        rv.validate_attachments([empty])

    with pytest.raises(ValueError, match="不存在"):
        rv.validate_attachments([tmp_path / "missing.zip"])

    sub = tmp_path / "sub"
    sub.mkdir()
    dup = sub / "extra.zip"
    dup.write_bytes(b"other")
    with pytest.raises(ValueError, match="同名附件"):
        rv.validate_attachments([valid, dup])

    with pytest.raises(ValueError, match="冲突"):
        rv.validate_attachments([valid], reserved_names=["extra.zip"])


def test_resolve_auto_target_version_bumps_patch_and_stays_idempotent() -> None:
    import release_version as rv

    pypi_149 = rv.PyPIReleaseIndex("maibot", {Version("1.4.9")}, (Version("1.4.9"),))

    # 1) 常规发版：main / dev / PyPI / Tag 均为 1.4.9 -> 自动补全小版本 1.4.10
    ver, _ = rv.resolve_auto_target_version(
        current_dev_version=Version("1.4.9"),
        origin_main_version=Version("1.4.9"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi_149,
        tag_exists_fn=lambda tag: tag == "v1.4.9",
    )
    assert ver == Version("1.4.10")

    # 2) 中途失败重跑（dev 已 bump 到 1.4.10，如修完 lint 后再次运行 uv run release）-> 沿用 1.4.10 不跳号
    ver, _ = rv.resolve_auto_target_version(
        current_dev_version=Version("1.4.10"),
        origin_main_version=Version("1.4.9"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi_149,
        tag_exists_fn=lambda tag: tag == "v1.4.9",
    )
    assert ver == Version("1.4.10")

    # 3) 已 Squash 合并到 main 但 PyPI/Tag 尚未完成 -> 自动续跑 1.4.10
    ver, _ = rv.resolve_auto_target_version(
        current_dev_version=Version("1.4.10"),
        origin_main_version=Version("1.4.10"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi_149,
        tag_exists_fn=lambda tag: tag == "v1.4.9",
    )
    assert ver == Version("1.4.10")

    # 4) PyPI 已传 1.4.10 但 Git Tag 还没建 -> 自动续跑 1.4.10
    pypi_1410 = rv.PyPIReleaseIndex(
        "maibot", {Version("1.4.9"), Version("1.4.10")}, (Version("1.4.9"), Version("1.4.10"))
    )
    ver, _ = rv.resolve_auto_target_version(
        current_dev_version=Version("1.4.10"),
        origin_main_version=Version("1.4.10"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi_1410,
        tag_exists_fn=lambda tag: tag == "v1.4.9",
    )
    assert ver == Version("1.4.10")

    # 5) 1.4.10 已完整发布（PyPI + Tag 齐备）-> 下一轮自动递增至 1.4.11
    ver, _ = rv.resolve_auto_target_version(
        current_dev_version=Version("1.4.10"),
        origin_main_version=Version("1.4.10"),
        git_stable_tags=[Version("1.4.9"), Version("1.4.10")],
        pypi_index=pypi_1410,
        tag_exists_fn=lambda tag: tag in ("v1.4.9", "v1.4.10"),
    )
    assert ver == Version("1.4.11")

    # 6) 用户手动在 dev 推进了中版本 1.5.0 -> 沿用 1.5.0
    ver, _ = rv.resolve_auto_target_version(
        current_dev_version=Version("1.5.0"),
        origin_main_version=Version("1.4.9"),
        git_stable_tags=[Version("1.4.9")],
        pypi_index=pypi_149,
        tag_exists_fn=lambda tag: tag == "v1.4.9",
    )
    assert ver == Version("1.5.0")


def test_check_release_branch_cli_exit_codes(tmp_path: Path) -> None:
    import release_version as rv

    def _git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    _git("init", "-q", "-b", "main")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test")
    (tmp_path / "pyproject.toml").write_text('version = "1.4.10"\n', encoding="utf-8")
    _git("add", ".")
    _git("commit", "-q", "-m", "main base")
    main_head = _git("rev-parse", "HEAD")

    _git("checkout", "-q", "-b", "dev")
    (tmp_path / "pyproject.toml").write_text('version = "1.4.11"\n', encoding="utf-8")
    _git("add", ".")
    _git("commit", "-q", "-m", "dev head")
    dev_head = _git("rev-parse", "HEAD")

    assert (
        rv.main(
            [
                "check-release-branch",
                "--repo",
                str(tmp_path),
                "--candidate",
                dev_head,
                "--dev",
                dev_head,
                "--main",
                main_head,
            ]
        )
        == 0
    )
    assert (
        rv.main(
            [
                "check-release-branch",
                "--repo",
                str(tmp_path),
                "--candidate",
                main_head,
                "--dev",
                dev_head,
                "--main",
                main_head,
            ]
        )
        == 1
    )
