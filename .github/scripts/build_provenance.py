"""Record the selected build revision alongside the GitHub workflow invocation in SLSA v1 provenance."""

from pathlib import Path
import json
import os
import re
import sys


def main() -> None:
    env = os.environ
    source = env["SOURCE_COMMIT"]
    if not re.fullmatch(r"[a-f0-9]{40}", source):
        raise ValueError(f"Invalid source commit: {source!r}")
    repo = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}"
    workflow, ref = env["GITHUB_WORKFLOW_REF"].removeprefix(env["GITHUB_REPOSITORY"] + "/").split("@", 1)
    inputs = [{"uri": f"git+{repo}@{env['GITHUB_REF']}", "digest": {"gitCommit": env["GITHUB_SHA"]}}]
    if source != env["GITHUB_SHA"]:
        inputs.append({"name": "build source", "uri": f"git+{repo}@{source}", "digest": {"gitCommit": source}})
    artifact_run = env.get("ARTIFACT_RUN")
    if artifact_run and artifact_run != env["GITHUB_RUN_ID"]:
        inputs.append({"name": "validated distribution artifact", "uri": f"{repo}/actions/runs/{int(artifact_run)}"})
    predicate = {
        "buildDefinition": {
            "buildType": "https://actions.github.io/buildtypes/workflow/v1",
            "externalParameters": {"workflow": {"ref": ref, "repository": repo, "path": workflow}},
            "internalParameters": {
                "github": {
                    "event_name": env["GITHUB_EVENT_NAME"],
                    "repository_id": env["GITHUB_REPOSITORY_ID"],
                    "repository_owner_id": env["GITHUB_REPOSITORY_OWNER_ID"],
                }
            },
            "resolvedDependencies": inputs,
        },
        "runDetails": {
            "builder": {"id": f"{repo}/.github/workflows/{sys.argv[1]}@{ref}"},
            "metadata": {
                "invocationId": f"{repo}/actions/runs/{env['GITHUB_RUN_ID']}/attempts/{env['GITHUB_RUN_ATTEMPT']}"
            },
        },
    }
    Path(env["RUNNER_TEMP"], "provenance.json").write_text(json.dumps(predicate), encoding="utf-8")


if __name__ == "__main__":
    main()
