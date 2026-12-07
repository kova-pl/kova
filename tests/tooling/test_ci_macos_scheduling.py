"""Structural invariants for the macOS CI scheduling pilot."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
sys.path.insert(0, str(ROOT / "scripts"))

import ci_macos_admission as admission


def load_workflow(name: str):
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


def run_record(identifier: int, status: str) -> dict[str, object]:
    return {
        "id": identifier,
        "status": status,
        "event": "push",
        "head_branch": "main",
    }


def api_runner(records_for_status):
    def run(command, **kwargs):
        endpoint = command[-1]
        status = "in_progress" if "status=in_progress" in endpoint else "queued"
        records = records_for_status(status)
        payload = [{"total_count": len(records), "workflow_runs": records}]
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(payload), stderr=""
        )

    return run


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class MacosAdmissionTests(unittest.TestCase):
    def test_immediate_admit_when_no_ci_runs_are_active(self):
        self.assertEqual(admission.MAX_WAIT_SECONDS, 1200)
        self.assertEqual(admission.POLL_INTERVAL_SECONDS, 45)
        clock = FakeClock()
        logs: list[str] = []
        status = admission.main(
            ["--repository", "kova-pl/kova"],
            run=api_runner(lambda status: []),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            log=logs.append,
        )
        self.assertEqual(status, 0)
        self.assertEqual(clock.sleeps, [])
        self.assertTrue(any("granted immediately" in line for line in logs))

    def test_deferred_wait_until_ci_runs_finish(self):
        state = {"active": True}
        clock = FakeClock()
        logs: list[str] = []

        def records(status):
            if not state["active"]:
                return []
            return [run_record(100 if status == "in_progress" else 101, status)]

        def sleep(seconds):
            clock.sleep(seconds)
            state["active"] = False

        result = admission.wait_for_admission(
            "kova-pl/kova",
            run=api_runner(records),
            sleep=sleep,
            monotonic=clock.monotonic,
            log=logs.append,
        )
        self.assertTrue(result.admitted)
        self.assertFalse(result.cap_expired)
        self.assertIsNone(result.api_error)
        self.assertEqual(result.deferred_seconds, 45)
        self.assertEqual(result.active_runs, ())
        self.assertEqual(clock.sleeps, [45])
        self.assertTrue(any("100 (in_progress, push, main)" in line for line in logs))
        self.assertTrue(any("after deferring 45s" in line for line in logs))

    def test_bounded_cap_expires_and_admits(self):
        clock = FakeClock()
        logs: list[str] = []
        result = admission.wait_for_admission(
            "kova-pl/kova",
            max_wait_seconds=1200,
            poll_interval_seconds=45,
            run=api_runner(lambda status: [run_record(
                100 if status == "in_progress" else 101, status
            )]),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            log=logs.append,
        )
        self.assertTrue(result.admitted)
        self.assertTrue(result.cap_expired)
        self.assertEqual(result.deferred_seconds, 1200)
        self.assertEqual([run.id for run in result.active_runs], [100, 101])
        self.assertEqual(sum(clock.sleeps), 1200)
        self.assertTrue(all(seconds <= 45 for seconds in clock.sleeps))
        self.assertTrue(any("bounded wait expired after 1200s" in line for line in logs))

    def test_api_failure_warns_and_admits(self):
        clock = FakeClock()
        logs: list[str] = []

        def fail(command, **kwargs):
            raise subprocess.CalledProcessError(
                1, command, output="", stderr="transient GitHub API failure"
            )

        status = admission.main(
            ["--repository", "kova-pl/kova"],
            run=fail,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            log=logs.append,
        )
        self.assertEqual(status, 0)
        self.assertEqual(clock.sleeps, [])
        self.assertTrue(any("API check failed" in line for line in logs))
        self.assertTrue(any("without blocking Nightly" in line for line in logs))

    def test_subprocess_timeout_warns_and_admits(self):
        clock = FakeClock()
        logs: list[str] = []
        timeouts: list[float] = []

        def timeout(command, **kwargs):
            timeouts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        status = admission.main(
            ["--repository", "kova-pl/kova"],
            run=timeout,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            log=logs.append,
        )
        self.assertEqual(status, 0)
        self.assertEqual(timeouts, [admission.REQUEST_TIMEOUT_SECONDS])
        self.assertEqual(clock.sleeps, [])
        self.assertTrue(any("timed out" in line for line in logs))
        self.assertTrue(any("without blocking Nightly" in line for line in logs))

    def test_zero_remaining_budget_admits_without_another_query(self):
        clock = FakeClock()
        logs: list[str] = []
        queries: list[str] = []

        def run(command, **kwargs):
            queries.append(command[-1])
            clock.now += 10.0
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps([{
                    "total_count": 1,
                    "workflow_runs": [run_record(100, "in_progress")],
                }]),
                stderr="",
            )

        result = admission.wait_for_admission(
            "kova-pl/kova",
            max_wait_seconds=10,
            poll_interval_seconds=5,
            run=run,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            log=logs.append,
        )
        self.assertTrue(result.admitted)
        self.assertTrue(result.cap_expired)
        self.assertEqual(result.deferred_seconds, 10)
        self.assertEqual([entry.id for entry in result.active_runs], [100])
        self.assertEqual(len(queries), 1)
        self.assertEqual(clock.sleeps, [])
        self.assertTrue(any("bounded wait expired after 10s" in line for line in logs))


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow jobs")
class CiWorkflowSchedulingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow("ci.yml")
        cls.jobs = cls.workflow["jobs"]

    def test_prebuilt_suites_only_targets_ubuntu(self):
        prebuilt = self.jobs["prebuilt-suites"]
        self.assertIsNone(prebuilt.get("name"))
        self.assertEqual(prebuilt["strategy"]["matrix"]["runner"], ["ubuntu-24.04"])
        self.assertNotIn("macos-15", self.text.split("  prebuilt-suites:\n", 1)[1]
                         .split("\n  linux-x64-build:\n", 1)[0])

    def test_macos_build_folds_prebuilt_smoke_suite_before_expensive_steps(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        names = [step.get("name") for step in steps]
        setup = steps[names.index("Install prebuilt Kova")]
        prepare = steps[names.index("Locate the prebuilt SDK")]
        smoke = steps[names.index("Run prebuilt compiler smoke suites")]
        prebuilt_smoke = next(
            step for step in self.jobs["prebuilt-suites"]["steps"]
            if step.get("name") == "Run prebuilt compiler smoke suites"
        )
        for step in (setup, prepare, smoke):
            self.assertNotIn("continue-on-error", step)
            self.assertNotIn("if", step)
        self.assertEqual(smoke["env"], prebuilt_smoke["env"])
        self.assertEqual(smoke["run"], prebuilt_smoke["run"])
        self.assertLess(names.index("Install prebuilt Kova"), names.index(smoke["name"]))
        self.assertLess(names.index("Locate the prebuilt SDK"), names.index(smoke["name"]))
        self.assertLess(names.index(smoke["name"]), names.index("Install build tools and LLVM"))
        self.assertLess(names.index(smoke["name"]), names.index("Configure and build"))
        self.assertEqual(names.count("Run prebuilt compiler smoke suites"), 1)

    def test_macos_required_gate_waits_for_build_job(self):
        gate = self.jobs["macos-arm64"]
        self.assertIn("macos-arm64-build", gate["needs"])
        self.assertEqual(gate.get("name", "macos-arm64"), "macos-arm64")


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow jobs")
class NightlyWorkflowSchedulingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow("nightly.yml")
        cls.jobs = cls.workflow["jobs"]

    def test_macos_admission_job_contract(self):
        job = self.jobs["macos-admission"]
        self.assertEqual(job["needs"], ["plan"])
        self.assertEqual(job["runs-on"], "ubuntu-24.04")
        self.assertEqual(job["timeout-minutes"], 25)
        self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})
        step = next(
            step for step in job["steps"]
            if step.get("name") == "Wait for active CI runs to drain"
        )
        self.assertIn("python3 scripts/ci_macos_admission.py", step["run"])
        self.assertEqual(step["env"]["MAX_WAIT_SECONDS"], "1200")
        self.assertEqual(step["env"]["POLL_INTERVAL_SECONDS"], "45")
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("cancel-in-progress", job)

    def test_macos_arm64_waits_for_admission_with_planned_sha(self):
        job = self.jobs["macos-arm64"]
        self.assertEqual(job["needs"], ["plan", "macos-admission"])
        self.assertEqual(job["runs-on"], "macos-15")
        checkout = job["steps"][0]
        self.assertEqual(
            checkout["with"]["ref"], "${{ needs.plan.outputs.source-commit }}"
        )
        self.assertNotIn("cancel-in-progress", job)
        names = list(self.jobs)
        self.assertLess(names.index("macos-admission"), names.index("macos-arm64"))


if __name__ == "__main__":
    unittest.main()
