"""Unit tests for build_provenance.py."""

from pathlib import Path

import json
import pytest

import build_provenance


def _base_env(tmp_path: Path) -> dict[str, str]:
    sha = "a" * 40
    return {
        "SOURCE_COMMIT": sha,
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "Mai-with-u/MaiBot",
        "GITHUB_WORKFLOW_REF": "Mai-with-u/MaiBot/.github/workflows/prepare-main-release.yml@refs/heads/dev",
        "GITHUB_REF": "refs/heads/dev",
        "GITHUB_SHA": sha,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY_ID": "123456",
        "GITHUB_REPOSITORY_OWNER_ID": "654321",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "GITHUB_RUN_ID": "48972377999",
        "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_TEMP": str(tmp_path),
    }


def test_main_writes_complete_workflow_v1_predicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _base_env(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ARTIFACT_RUN", raising=False)

    build_provenance.main(["build_provenance.py", "prepare-main-release.yml"])

    data = json.loads((tmp_path / "provenance.json").read_text(encoding="utf-8"))
    assert data == {
        "buildDefinition": {
            "buildType": "https://actions.github.io/buildtypes/workflow/v1",
            "externalParameters": {
                "workflow": {
                    "ref": "refs/heads/dev",
                    "repository": "https://github.com/Mai-with-u/MaiBot",
                    "path": ".github/workflows/prepare-main-release.yml",
                }
            },
            "internalParameters": {
                "github": {
                    "event_name": "workflow_dispatch",
                    "repository_id": "123456",
                    "repository_owner_id": "654321",
                    "runner_environment": "github-hosted",
                }
            },
            "resolvedDependencies": [
                {
                    "uri": "git+https://github.com/Mai-with-u/MaiBot@refs/heads/dev",
                    "digest": {"gitCommit": "a" * 40},
                }
            ],
        },
        "runDetails": {
            "builder": {
                "id": "https://github.com/Mai-with-u/MaiBot/.github/workflows/prepare-main-release.yml@refs/heads/dev"
            },
            "metadata": {
                "invocationId": "https://github.com/Mai-with-u/MaiBot/actions/runs/48972377999/attempts/1"
            },
        },
    }


def test_build_predicate_records_distinct_source_commit_and_artifact_run(tmp_path: Path) -> None:
    env = _base_env(tmp_path)
    source_sha = "b" * 40
    env["SOURCE_COMMIT"] = source_sha
    env["ARTIFACT_RUN"] = "48999999999"

    data = build_provenance.build_predicate(env, "publish-maibot.yml")

    deps = data["buildDefinition"]["resolvedDependencies"]  # type: ignore[index]
    assert deps == [
        {
            "uri": "git+https://github.com/Mai-with-u/MaiBot@refs/heads/dev",
            "digest": {"gitCommit": "a" * 40},
        },
        {
            "name": "build source",
            "uri": f"git+https://github.com/Mai-with-u/MaiBot@{source_sha}",
            "digest": {"gitCommit": source_sha},
        },
        {
            "name": "validated distribution artifact",
            "uri": "https://github.com/Mai-with-u/MaiBot/actions/runs/48999999999",
        },
    ]


@pytest.mark.parametrize(
    ("mutator", "expected_msg"),
    [
        (lambda env: env.pop("RUNNER_ENVIRONMENT"), "RUNNER_ENVIRONMENT"),
        (lambda env: env.__setitem__("RUNNER_ENVIRONMENT", "   "), "RUNNER_ENVIRONMENT"),
        (lambda env: env.__setitem__("SOURCE_COMMIT", "not-a-sha"), "Invalid source commit"),
    ],
)
def test_main_rejects_missing_or_invalid_fields_without_writing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutator: object,
    expected_msg: str,
) -> None:
    env = _base_env(tmp_path)
    mutator(env)  # type: ignore[operator]
    for key in list(_base_env(tmp_path).keys()):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(ValueError, match=expected_msg):
        build_provenance.main(["build_provenance.py", "prepare-main-release.yml"])

    assert not (tmp_path / "provenance.json").exists()
