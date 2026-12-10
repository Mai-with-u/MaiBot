"""Write job step outcomes and JUnit case counts to the GitHub Actions summary."""

from glob import glob
from html import escape
from pathlib import Path
from typing import Dict
import argparse
import os
import xml.etree.ElementTree as ET


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("title")
    parser.add_argument("--junit", help="Glob for JUnit XML reports")
    parser.add_argument("--allow-no-tests", action="store_true", help="Allow a suite with no test sources")
    args = parser.parse_args()
    lines = [f"## {args.title}", "", "| Check | Result |", "| --- | --- |"]
    for step in os.environ["CI_STEPS"].strip().splitlines():
        name, outcome = step.split("|", 1)
        lines.append(f"| {name} | {outcome} |")

    missing_report = False
    if args.junit:
        files = sorted(glob(args.junit, recursive=True))
        counts: Dict[str, int] = dict.fromkeys(("passed", "failure", "error", "skipped"), 0)
        failed = []
        for path in files:
            for case in ET.parse(path).iter("testcase"):
                state = next((tag for tag in ("error", "failure", "skipped") if case.find(tag) is not None), "passed")
                counts[state] += 1
                if state in ("error", "failure") and len(failed) < 10:
                    identifier = "::".join(filter(None, (case.get("classname"), case.get("name"))))
                    display_name = escape(" ".join(identifier.split())[:300])
                    failed.append(f"- <code>{display_name}</code>")
        if files:
            lines += [
                "",
                "| Cases | Passed | Failed | Errors | Skipped |",
                "| ---: | ---: | ---: | ---: | ---: |",
                f"| {sum(counts.values())} | {counts['passed']} | {counts['failure']} | {counts['error']} | {counts['skipped']} |",
            ]
            if failed:
                lines += ["", "First failing cases", "", *failed]
        else:
            missing_report = not args.allow_no_tests
            lines += ["", "No JUnit report was produced. See the step results above."]
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        summary.write("\n".join(lines) + "\n")
    if missing_report:
        raise SystemExit(f"Expected a JUnit report at {args.junit}")


if __name__ == "__main__":
    main()
