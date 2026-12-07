#!/usr/bin/env python3
"""Configure the Kova ruleset that enables GitHub's merge queue."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any, Callable, Sequence

RULESET_NAME = "Kova merge queue"
RULE_TYPES = (
    "required_status_checks",
    "merge_queue",
    "pull_request",
    "deletion",
    "non_fast_forward",
)
# The platform summary jobs keep these contexts stable across build and test changes.
REQUIRED_CHECKS = (
    "linux-x64",
    "macos-arm64",
    "windows-x64",
    "prebuilt-suites (ubuntu-24.04)",
    "prebuilt-suites (macos-15)",
    "cpp-loc-guard",
)


def build_ruleset_payload(branch: str) -> dict[str, Any]:
    """Return the repository-ruleset payload required by GitHub's API."""
    if not branch:
        raise ValueError("branch must not be empty")
    checks = [{"context": context} for context in REQUIRED_CHECKS]
    return {
        "name": RULESET_NAME,
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": [f"refs/heads/{branch}"], "exclude": []}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": checks,
                },
            },
            {
                "type": "merge_queue",
                "parameters": {
                    "merge_method": "SQUASH",
                    "min_entries_to_merge": 1,
                    "max_entries_to_merge": 5,
                    "max_entries_to_build": 5,
                    "min_entries_to_merge_wait_minutes": 0,
                    "check_response_timeout_minutes": 120,
                    "grouping_strategy": "ALLGREEN",
                },
            },
            {
                "type": "pull_request",
                "parameters": {
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_approving_review_count": 0,
                    "required_review_thread_resolution": False,
                },
            },
            {"type": "deletion"},
            {"type": "non_fast_forward"},
        ],
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub repository in owner/name form")
    parser.add_argument("--branch", required=True, help="Protected branch name")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Print the payload without API calls")
    mode.add_argument("--apply", action="store_true", help="Create or update the repository ruleset")
    return parser.parse_args(argv)


def ruleset_id(rulesets: Any, name: str) -> int | None:
    records = rulesets if isinstance(rulesets, list) else []
    if records and all(isinstance(page, list) for page in records):
        records = [record for page in records for record in page]
    for record in records:
        if isinstance(record, dict) and record.get("name") == name:
            identifier = record.get("id")
            if isinstance(identifier, int):
                return identifier
    return None


def apply_payload(
    repository: str,
    payload: dict[str, Any],
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    run = subprocess.run if run is None else run
    endpoint = f"repos/{repository}/rulesets"
    listed = run(
        ["gh", "api", "--paginate", "--slurp", endpoint],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        rulesets = json.loads(listed.stdout or "[]")
    except json.JSONDecodeError as error:
        raise SystemExit(f"GitHub ruleset list is not valid JSON: {error}") from error
    existing = ruleset_id(rulesets, payload["name"])
    if existing is None:
        command = ["gh", "api", "--method", "POST", endpoint, "--input", "-"]
        request = payload
    else:
        command = ["gh", "api", "--method", "PUT", f"{endpoint}/{existing}", "--input", "-"]
        request = {
            **payload,
            "ruleset_source_type": "Repository",
            "ruleset_source": repository,
        }
    run(command, input=json.dumps(request, sort_keys=True), check=True, text=True)
    return f"{'updated' if existing is not None else 'created'} {endpoint}"


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    payload = build_ruleset_payload(args.branch)
    text = json.dumps(payload, indent=2, sort_keys=True)
    if args.dry_run:
        print(text)
        return 0
    print(apply_payload(args.repo, payload))
    return 0


if __name__ == "__main__":
    sys.exit(main())
