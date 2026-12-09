from pathlib import Path
from unittest.mock import patch

from packaging.version import Version

import hashlib
import pytest
import sys

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_parse_github_repo_slug_variants() -> None:
    import release_cli as cli

    assert cli.parse_github_repo_slug("https://github.com/Mai-with-u/MaiBot.git") == "Mai-with-u/MaiBot"
    assert cli.parse_github_repo_slug("https://github.com/Mai-with-u/MaiBot/") == "Mai-with-u/MaiBot"
    assert cli.parse_github_repo_slug("git@github.com:Mai-with-u/MaiBot.git") == "Mai-with-u/MaiBot"
    assert cli.parse_github_repo_slug("ssh://git@github.com/Mai-with-u/MaiBot.git") == "Mai-with-u/MaiBot"

    with pytest.raises(ValueError):
        cli.parse_github_repo_slug("https://example.com/foo/bar.git")


def test_ensure_changelog_section_is_idempotent(tmp_path: Path) -> None:
    import generate_changelog_draft as gen

    changelog = tmp_path / "changelog.md"
    changelog.write_text("# 更新日志\n\n# [1.4.9] - 2026-11-29\n\n- 旧版本\n", encoding="utf-8")

    with (
        patch.object(gen, "resolve_latest_tag", return_value="v1.4.9"),
        patch.object(gen, "read_commit_subjects", return_value=["feat(core): 新增幂等发版"]),
    ):
        assert (
            gen.ensure_changelog_section(changelog, version="1.4.10", repo=tmp_path, release_date="2026-12-07") is True
        )
        first_text = changelog.read_text(encoding="utf-8")
        assert first_text.startswith("# 更新日志\n\n# [1.4.10] - 2026-12-07\n")
        assert "新增幂等发版" in first_text
        assert "# [1.4.9] - 2026-11-29" in first_text

        # 人工润色后再次执行必须保留人工内容，返回 False
        edited = first_text.replace("新增幂等发版", "人工润色后的发版说明")
        changelog.write_text(edited, encoding="utf-8")
        assert (
            gen.ensure_changelog_section(changelog, version="1.4.10", repo=tmp_path, release_date="2026-12-07") is False
        )
        assert changelog.read_text(encoding="utf-8") == edited


def test_upload_attachments_skips_identical_and_rejects_mismatched(tmp_path: Path) -> None:
    import release_cli as cli
    import release_version as rv

    local_file = tmp_path / "notes-pack.zip"
    local_file.write_bytes(b"same-bytes")

    ctx = cli.ReleaseContext(
        repo_root=tmp_path,
        repo_slug="Mai-with-u/MaiBot",
        gh_user="DrSmoothl",
        source_branch="dev",
        target_version=Version("1.4.10"),
        main_check=rv.MainVersionCheckResult(
            target=Version("1.4.10"),
            already_released=True,
            pypi_exists=True,
            tag_exists=True,
            merged_on_main=True,
            baseline_stable=Version("1.4.10"),
            current_dev_version=Version("1.4.10"),
        ),
        webui_plan=rv.WebUIVersionPlan(
            target=Version("1.10.10"),
            needs_dev_bump=False,
            already_on_pypi=True,
            dashboard_changed_vs_main=False,
            latest_pypi_stable=Version("1.10.10"),
        ),
        pet_desktop_target=None,
        pet_android_target=None,
        attachments=(local_file,),
        source_head="a" * 40,
        main_head="b" * 40,
    )

    def _fake_download_same(_root: Path, *args: str, **_kwargs: object) -> None:
        if args[:2] == ("release", "download"):
            out_dir = Path(args[args.index("--dir") + 1])
            (out_dir / local_file.name).write_bytes(b"same-bytes")

    with (
        patch.object(cli, "_get_github_release", return_value={"assets": [{"name": local_file.name}]}),
        patch.object(cli, "_gh", side_effect=_fake_download_same) as mock_gh,
    ):
        cli._stage_upload_attachments(ctx)
        assert all(call.args[1:3] != ("release", "upload") for call in mock_gh.call_args_list)

    def _fake_download_diff(_root: Path, *args: str, **_kwargs: object) -> None:
        if args[:2] == ("release", "download"):
            out_dir = Path(args[args.index("--dir") + 1])
            (out_dir / local_file.name).write_bytes(b"different-bytes")

    with (
        patch.object(cli, "_get_github_release", return_value={"assets": [{"name": local_file.name}]}),
        patch.object(cli, "_gh", side_effect=_fake_download_diff),
        pytest.raises(ValueError, match="内容不一致"),
    ):
        cli._stage_upload_attachments(ctx)

    # 校验确实计算了 SHA256
    assert cli._file_sha256(local_file) == hashlib.sha256(b"same-bytes").hexdigest()


def test_approve_pending_deployments_calls_github_api_when_allowed(tmp_path: Path) -> None:
    import release_cli as cli

    pending = [
        {
            "environment": {"id": 24282027481, "name": "maibot"},
            "current_user_can_approve": True,
        }
    ]
    with (
        patch.object(cli, "_gh_json", return_value=pending),
        patch.object(cli, "_gh") as mock_gh,
    ):
        cli._approve_pending_deployments(
            tmp_path,
            "Mai-with-u/MaiBot",
            99999,
            Version("1.4.10"),
            auto_approve=True,
            announced_waiting=set(),
        )
        mock_gh.assert_called_once()
        args = mock_gh.call_args.args
        assert "repos/Mai-with-u/MaiBot/actions/runs/99999/pending_deployments" in args
        assert '"state": "approved"' in str(mock_gh.call_args.kwargs["stdin_text"])


def test_is_publish_run_for_version_avoids_substring_and_validate_collisions() -> None:
    import release_cli as cli

    sha = "a" * 40
    assert cli._is_publish_run_for_version(
        {"display_title": "Publish MaiBot 1.4.10 (publish)", "event": "workflow_dispatch", "head_sha": "b" * 40},
        Version("1.4.10"),
        sha,
    )
    # 不得把 1.4.10 误匹配给 1.4.1
    assert not cli._is_publish_run_for_version(
        {"display_title": "Publish MaiBot 1.4.10 (publish)", "event": "workflow_dispatch", "head_sha": "b" * 40},
        Version("1.4.1"),
        sha,
    )
    # 不得把 validate-only run 误判为 publish run
    assert not cli._is_publish_run_for_version(
        {"display_title": "Publish MaiBot 1.4.10 (validate)", "event": "workflow_dispatch", "head_sha": sha},
        Version("1.4.10"),
        sha,
    )


def test_publish_run_completed_all_steps_requires_pet_clients_for_stable(tmp_path: Path) -> None:
    import release_cli as cli

    partial_jobs = {
        "jobs": [
            {"name": "publish-pypi", "conclusion": "success"},
            {"name": "create-release", "conclusion": "success"},
            {"name": "publish-pet-clients / Build android pet", "conclusion": "failure"},
        ]
    }
    full_jobs = {
        "jobs": [
            {"name": "publish-pypi", "conclusion": "success"},
            {"name": "create-release", "conclusion": "success"},
            {"name": "publish-pet-clients / Attach successful builds to the existing release", "conclusion": "success"},
        ]
    }
    with patch.object(cli, "_gh_json", return_value=partial_jobs):
        assert cli._publish_run_completed_all_steps(tmp_path, "Mai-with-u/MaiBot", 1, is_prerelease=False) is False
    with patch.object(cli, "_gh_json", return_value=full_jobs):
        assert cli._publish_run_completed_all_steps(tmp_path, "Mai-with-u/MaiBot", 1, is_prerelease=False) is True


def test_release_pr_requires_both_commit_statuses(tmp_path: Path) -> None:
    import release_cli as cli

    statuses = [{"context": "Release validation", "state": "success"}]
    with patch.object(cli, "_gh_json", return_value={"statuses": statuses}):
        assert cli._unmet_release_checks(tmp_path, "Mai-with-u/MaiBot", "abc") == {"Dependency Review": "missing"}
        statuses.append({"context": "Dependency Review", "state": "failure"})
        assert cli._unmet_release_checks(tmp_path, "Mai-with-u/MaiBot", "abc") == {"Dependency Review": "failure"}
        statuses[-1]["state"] = "success"
        assert cli._unmet_release_checks(tmp_path, "Mai-with-u/MaiBot", "abc") == {}
