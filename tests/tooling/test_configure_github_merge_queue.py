"""Tests for the GitHub merge queue ruleset configuration."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import configure_github_merge_queue as merge_queue


def load_yaml_text(text: str):
    try:
        import yaml
    except ImportError:
        return None
    return yaml.safe_load(text)


def structural_workflow_check(text: str, name: str) -> None:
    """Provide a useful validation fallback when PyYAML is unavailable."""
    if load_yaml_text(text) is not None:
        return
    assert re.search(r"(?m)^name: .+$", text), name
    trigger = re.search(r"(?m)^(?:on|'on'|\"on\"):$", text)
    assert trigger, f"{name} has no 'on' block"
    jobs = re.search(r"(?m)^jobs:$", text)
    assert jobs, f"{name} has no jobs block"
    job_body = text[jobs.end():]
    assert re.search(r"(?m)^    (steps|uses):", job_body), f"{name} has no job steps or reusable workflow"


class RulesetPayloadTests(unittest.TestCase):
    def test_payload_matches_required_checks_and_merge_queue_policy(self):
        self.assertEqual(merge_queue.REQUIRED_CHECKS, (
            "linux-x64",
            "macos-arm64",
            "windows-x64",
            "prebuilt-suites (ubuntu-24.04)",
            "cpp-loc-guard",
        ))
        payload = merge_queue.build_ruleset_payload("main")
        self.assertEqual(payload["name"], "Kova merge queue")
        self.assertEqual(payload["enforcement"], "active")
        self.assertEqual(payload["conditions"]["ref_name"]["include"],
                         ["refs/heads/main"])
        rules = {rule["type"]: rule for rule in payload["rules"]}
        self.assertEqual(tuple(rules), merge_queue.RULE_TYPES)
        checks = rules["required_status_checks"]["parameters"]
        self.assertTrue(checks["strict_required_status_checks_policy"])
        self.assertEqual([entry["context"] for entry in checks["required_status_checks"]],
                         list(merge_queue.REQUIRED_CHECKS))
        queue = rules["merge_queue"]["parameters"]
        self.assertEqual(queue, {
            "merge_method": "SQUASH",
            "min_entries_to_merge": 1,
            "max_entries_to_merge": 5,
            "max_entries_to_build": 5,
            "min_entries_to_merge_wait_minutes": 0,
            "check_response_timeout_minutes": 120,
            "grouping_strategy": "ALLGREEN",
        })
        pull_request = rules["pull_request"]["parameters"]
        self.assertFalse(pull_request["dismiss_stale_reviews_on_push"])
        self.assertEqual(rules["deletion"], {"type": "deletion"})
        self.assertEqual(rules["non_fast_forward"], {"type": "non_fast_forward"})

    def test_dry_run_prints_payload_without_network(self):
        output = io.StringIO()
        with redirect_stdout(output):
            status = merge_queue.main(["--repo", "kova-pl/kova", "--branch", "main", "--dry-run"])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue()),
                         merge_queue.build_ruleset_payload("main"))

    def test_apply_uses_post_or_put_with_the_generated_payload(self):
        calls = []

        def fake_run(command, check, capture_output=False, text=False, input=None):
            calls.append((command, input))
            if command[:4] == ["gh", "api", "--paginate", "--slurp"]:
                return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

        merge_queue.apply_payload("kova-pl/kova", merge_queue.build_ruleset_payload("main"),
                                  run=fake_run)
        self.assertEqual(calls[0][0],
                         ["gh", "api", "--paginate", "--slurp", "repos/kova-pl/kova/rulesets"])
        self.assertEqual(calls[1][0][:5],
                         ["gh", "api", "--method", "POST", "repos/kova-pl/kova/rulesets"])
        self.assertEqual(json.loads(calls[1][1]),
                         merge_queue.build_ruleset_payload("main"))


class WorkflowContractTests(unittest.TestCase):
    def test_structural_fallback_accepts_trigger_keys_and_rejects_missing_blocks(self):
        workflow = "name: Test\n{}\n  push:\njobs:\n  test:\n    steps:\n"
        with patch(__name__ + ".load_yaml_text", return_value=None):
            for trigger in ("on:", "'on':", '"on":'):
                with self.subTest(trigger=trigger):
                    structural_workflow_check(workflow.format(trigger), "test.yml")
            for broken in (
                workflow.format("trigger:"),
                workflow.format("on:").replace("jobs:", "tasks:"),
                workflow.format("on:").replace("    steps:", "    commands:"),
            ):
                with self.subTest(broken=broken), self.assertRaises(AssertionError):
                    structural_workflow_check(broken, "test.yml")

    def test_all_workflows_parse_or_pass_structural_fallback(self):
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            with self.subTest(path=path.name):
                structural_workflow_check(path.read_text(), path.name)

    def test_gate_workflows_trigger_for_pull_requests_and_merge_queue(self):
        for name in ("ci.yml", "cpp-loc-guard.yml"):
            text = (ROOT / ".github/workflows" / name).read_text()
            data = load_yaml_text(text)
            if data is not None:
                triggers = {
                    "merge_group": {"types": ["checks_requested"]},
                    "pull_request": {
                        "branches": ["main"],
                        "types": ["opened", "reopened", "synchronize", "ready_for_review"],
                    },
                }
                if name == "ci.yml":
                    triggers["workflow_dispatch"] = None
                else:
                    triggers["push"] = {"branches": ["main"]}
                self.assertEqual({event: config for event, config in data["on"].items()
                                  if event != "workflow_call"}, triggers, name)
                self.assertEqual(data["concurrency"], {
                    "group": "${{ github.workflow }}-${{ github.ref }}"
                             "${{ github.event_name != 'pull_request' && "
                             "format('-{0}-{1}', github.run_id, github.run_attempt) || '' }}",
                    "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
                })
            if name == "ci.yml":
                self.assertNotIn("  push:\n", text)
            else:
                self.assertIn("  push:\n", text)
            self.assertIn("merge_group:\n    types: [checks_requested]", text)
            self.assertIn("timeout-minutes: 120", text)
        self.assertIn("kova-pl/setup-kova@2bf334b35569735509fa4dd5aec65193d5d4ee77 # v0.4.5",
                      (ROOT / ".github/workflows/ci.yml").read_text())

    def test_governance_gate_triggers_and_pin(self):
        text = (ROOT / ".github/workflows/governance-gate.yml").read_text()
        self.assertRegex(text, r"(?m)^  push:\n    branches: \[main\]$")
        self.assertRegex(text, r"(?m)^  pull_request:$")
        self.assertRegex(text, r"(?m)^  merge_group:$")
        self.assertIn("uses: kova-pl/.github/.github/workflows/governance-gate.yml@"
                      "8ad3fae2ab9018491ec730c426a4e0063c898704 # main", text)

    def test_loc_guard_allows_merge_groups_and_skips_drafts_and_deleted_pushes(self):
        path = ROOT / ".github/workflows/cpp-loc-guard.yml"
        data = load_yaml_text(path.read_text())
        if data is None:
            self.skipTest("PyYAML is required to validate job conditions")
        self.assertEqual(data["jobs"]["cpp-loc-guard"]["if"],
                         "github.event_name == 'merge_group' || "
                         "(github.event_name == 'pull_request' && !github.event.pull_request.draft) || "
                         "(github.event_name == 'push' && !github.event.deleted)")

    def test_nightly_workflow_contract(self):
        path = ROOT / ".github/workflows/nightly.yml"
        text = path.read_text()
        data = load_yaml_text(text)
        build_text = (ROOT / ".github/workflows/_nightly-build.yml").read_text()
        build_data = load_yaml_text(build_text)
        self.assertIn("cron: '0 18 * * *'", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("date_stamp:", text)
        self.assertIn("include: ${{ fromJson(needs.discover.outputs.matrix) }}", text)
        self.assertIn("uses: ./.github/workflows/_nightly-build.yml", text)
        self.assertNotIn("CMAKE_BUILD_PARALLEL_LEVEL", build_text)
        self.assertEqual(build_text.count("timeout-minutes: 120"), 6)
        for job in ("plan", "linux", "linux-x64-cold-seed", "macos-arm64", "windows-x64",
                    "verify-bundle", "publish"):
            self.assertIn(f"  {job}:", build_text)
        for token in (
            "linux-x86_64",
            "linux-aarch64",
            "macos-arm64",
            "windows-x86_64",
            "verify_bootstrap.sh",
            "verify_bootstrap.ps1",
            "verify_stage1_parity.sh",
            "package_release.sh",
            "package_release.ps1",
            "manifest.json",
            "SHA256SUMS.txt",
            "--prerelease",
            "--latest=false",
            "--generate-notes",
            "nightly-metadata/$tag/manifest.json",
            "release/SHA256SUMS.txt",
        ):
            self.assertIn(token, build_text)
        if data is not None:
            self.assertEqual(data["on"]["schedule"], [{"cron": "0 18 * * *"}])
            self.assertIn("workflow_dispatch", data["on"])
            nightly = data["jobs"]["nightly"]
            self.assertEqual(nightly["strategy"]["matrix"]["include"],
                             "${{ fromJson(needs.discover.outputs.matrix) }}")
            self.assertEqual(nightly["needs"], "discover")
            self.assertEqual(set(nightly["with"]), set(build_data["on"]["workflow_call"]["inputs"]))
            self.assertEqual(build_data["permissions"], {"actions": "read", "contents": "read"})
            self.assertEqual(build_data["jobs"]["publish"]["permissions"], {"contents": "write"})
            for job in ("linux", "linux-x64-cold-seed", "macos-arm64", "windows-x64",
                        "verify-bundle", "publish"):
                self.assertEqual(build_data["jobs"][job]["timeout-minutes"], 120)
            self.assertEqual(build_data["jobs"]["publish"]["needs"], ["plan", "verify-bundle"])

    def test_required_checks_match_workflow_job_names(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        loc = (ROOT / ".github/workflows/cpp-loc-guard.yml").read_text()
        ci_workflow = load_yaml_text(ci)
        if ci_workflow is not None:
            jobs = ci_workflow["jobs"]
            required = []
            for platform, extra in {
                "linux-x64": {"linux-x64-tests", "linux-x64-extras", "linux-x64-cold-seed"},
                "macos-arm64": {"macos-arm64-tests"},
                "windows-x64": {"windows-x64-tests"},
            }.items():
                gate = jobs[platform]
                self.assertEqual(gate["if"], "always() && inputs.warm_only != true")
                self.assertEqual(set(gate["needs"]), {f"{platform}-build", "ci-escalation"} | extra)
                self.assertNotIn("strategy", gate)
                required.append(gate.get("name", platform))
            cold_seed = jobs["linux-x64-cold-seed"]
            self.assertEqual(cold_seed["needs"], "ci-escalation")
            self.assertEqual(cold_seed["if"],
                             "inputs.warm_only != true && "
                             "(github.event_name != 'pull_request' || !github.event.pull_request.draft) "
                             "&& needs.ci-escalation.outputs.cold_seed == 'true'")
            prebuilt = jobs["prebuilt-suites"]
            self.assertEqual(prebuilt["strategy"]["matrix"]["runner"], ["ubuntu-24.04"])
            for runner in prebuilt["strategy"]["matrix"]["runner"]:
                required.append(f"{prebuilt.get('name', 'prebuilt-suites')} ({runner})")
            guard = load_yaml_text(loc)["jobs"]["cpp-loc-guard"]
            required.append(guard.get("name", "cpp-loc-guard"))
            self.assertCountEqual(required, merge_queue.REQUIRED_CHECKS)
            return

        self.assertIn("  linux-x64:", ci)
        self.assertIn("  macos-arm64:", ci)
        self.assertIn("  windows-x64:", ci)
        self.assertIn("  prebuilt-suites:", ci)
        self.assertIn("  cpp-loc-guard:", loc)
        for check in merge_queue.REQUIRED_CHECKS:
            self.assertTrue(
                f"  {check}:" in ci or check.startswith("prebuilt-suites ") or
                check == "cpp-loc-guard",
                check,
            )


if __name__ == "__main__":
    unittest.main()
