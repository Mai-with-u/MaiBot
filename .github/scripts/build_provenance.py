"""Record the selected build revision alongside the GitHub workflow invocation in SLSA v1 provenance."""

from collections.abc import Mapping
from pathlib import Path

import json
import os
import re
import sys


def _require_env(env: Mapping[str, str], name: str) -> str:
    """Return a required non-empty GitHub Actions environment variable."""

    value = env.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def build_predicate(env: Mapping[str, str], workflow_file: str) -> dict[str, object]:
    """Build an SLSA v1 provenance predicate conforming to GitHub's workflow/v1 contract."""

    workflow_name = workflow_file.strip()
    if not workflow_name:
        raise ValueError("Missing workflow filename argument")

    source = _require_env(env, "SOURCE_COMMIT")
    if not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError(f"Invalid source commit: {source!r}")

    server_url = _require_env(env, "GITHUB_SERVER_URL")
    repository = _require_env(env, "GITHUB_REPOSITORY")
    workflow_ref_full = _require_env(env, "GITHUB_WORKFLOW_REF")
    github_ref = _require_env(env, "GITHUB_REF")
    github_sha = _require_env(env, "GITHUB_SHA")
    event_name = _require_env(env, "GITHUB_EVENT_NAME")
    repository_id = _require_env(env, "GITHUB_REPOSITORY_ID")
    repository_owner_id = _require_env(env, "GITHUB_REPOSITORY_OWNER_ID")
    runner_environment = _require_env(env, "RUNNER_ENVIRONMENT")
    run_id = _require_env(env, "GITHUB_RUN_ID")
    run_attempt = _require_env(env, "GITHUB_RUN_ATTEMPT")

    repo = f"{server_url}/{repository}"
    workflow_tail = workflow_ref_full.removeprefix(f"{repository}/")
    if "@" not in workflow_tail:
        raise ValueError(f"Invalid GITHUB_WORKFLOW_REF: {workflow_ref_full!r}")
    workflow, ref = workflow_tail.split("@", 1)

    inputs: list[dict[str, object]] = [
        {"uri": f"git+{repo}@{github_ref}", "digest": {"gitCommit": github_sha}},
    ]
    if source != github_sha:
        inputs.append({"name": "build source", "uri": f"git+{repo}@{source}", "digest": {"gitCommit": source}})
    artifact_run = env.get("ARTIFACT_RUN", "").strip()
    if artifact_run and artifact_run != run_id:
        inputs.append({"name": "validated distribution artifact", "uri": f"{repo}/actions/runs/{int(artifact_run)}"})

    return {
        "buildDefinition": {
            "buildType": "https://actions.github.io/buildtypes/workflow/v1",
            "externalParameters": {"workflow": {"ref": github_ref, "repository": repo, "path": workflow}},
            "internalParameters": {
                "github": {
                    "event_name": event_name,
                    "repository_id": repository_id,
                    "repository_owner_id": repository_owner_id,
                    "runner_environment": runner_environment,
                }
            },
            "resolvedDependencies": inputs,
        },
        "runDetails": {
            "builder": {"id": f"{repo}/.github/workflows/{workflow_name}@{ref}"},
            "metadata": {
                "invocationId": f"{repo}/actions/runs/{run_id}/attempts/{run_attempt}",
            },
        },
    }


def main(argv: list[str] | None = None) -> None:
    """Write SLSA provenance predicate JSON into RUNNER_TEMP."""

    args = sys.argv if argv is None else argv
    if len(args) < 2:
        raise ValueError("Missing workflow filename argument")

    runner_temp = _require_env(os.environ, "RUNNER_TEMP")
    predicate = build_predicate(os.environ, args[1])
    Path(runner_temp, "provenance.json").write_text(json.dumps(predicate), encoding="utf-8")


if __name__ == "__main__":
    main()
