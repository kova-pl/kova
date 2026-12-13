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


class CguCodegenCtestSchedulingTests(unittest.TestCase):
    def test_cgu_codegen_is_run_serial_outside_linux_shard_costs(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        shard_cost = (
            "    set_tests_properties(kova_cgu_codegen_tests "
            "PROPERTIES COST 25 PROCESSORS 4)\n"
        )
        run_serial = (
            "if(TEST kova_cgu_codegen_tests)\n"
            "    # test_parallel_cache_and_execution asserts an incremental codegen\n"
            "    # wall-clock budget and needs exclusive runner CPUs under ctest --parallel.\n"
            "    set_tests_properties(kova_cgu_codegen_tests "
            "PROPERTIES RUN_SERIAL TRUE)\n"
            "endif()\n"
        )
        self.assertEqual(cmake.count(shard_cost), 1)
        self.assertEqual(cmake.count(run_serial), 1)
        shard_close = cmake.index("endif()\n", cmake.index(shard_cost))
        self.assertLess(shard_close, cmake.index(run_serial))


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

    def test_macos_build_runs_smoke_suite_with_or_without_stage0(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        names = [step.get("name") for step in steps]
        setup = steps[names.index("Install prebuilt Kova")]
        prepare = steps[names.index("Locate the prebuilt SDK")]
        smoke = steps[names.index("Run compiler smoke suites")]
        prebuilt_smoke = next(
            step for step in self.jobs["prebuilt-suites"]["steps"]
            if step.get("name") == "Run prebuilt compiler smoke suites"
        )
        self.assertIn("steps.restore-stage1-exe.outputs.hit != 'true'", setup["if"])
        self.assertEqual(prepare["if"], "steps.setup-kova.outcome == 'success'")
        self.assertNotIn("continue-on-error", smoke)
        self.assertEqual(smoke["if"], "inputs.warm_only != true")
        for name in ("KOVA", "KOVA_BIN"):
            self.assertIn("steps.prebuilt.outputs.kova ||", smoke["env"][name])
            self.assertIn("env.BUILD_DIR", smoke["env"][name])
        self.assertEqual(smoke["env"]["KEEL_SOURCE_ROOT"], "${{ github.workspace }}")
        self.assertEqual(smoke["run"], prebuilt_smoke["run"])
        self.assertLess(names.index("Install prebuilt Kova"), names.index(smoke["name"]))
        self.assertLess(names.index("Locate the prebuilt SDK"), names.index(smoke["name"]))
        tools = steps[names.index("Install macOS build dependencies")]
        self.assertIn("xcrun --sdk macosx --show-sdk-path", tools["run"])
        self.assertIn("SDKROOT=", tools["run"])
        self.assertLess(names.index("Configure and build"), names.index(smoke["name"]))
        self.assertEqual(names.count(smoke["name"]), 1)

    def test_macos_tests_check_direct_needs_despite_skipped_admission(self):
        job = self.jobs["macos-arm64-tests"]
        self.assertEqual(job["needs"], ["ci-escalation", "macos-arm64-build"])
        self.assertEqual(
            job["if"],
            "always() && !cancelled() && "
            "needs.ci-escalation.result == 'success' && "
            "needs.macos-arm64-build.result == 'success' && "
            "inputs.warm_only != true && "
            "needs.ci-escalation.outputs.run_macos == 'true'",
        )

    def test_macos_runner_allocation_is_one_build_plus_three_shards(self):
        runners = {name for name, job in self.jobs.items() if job.get("runs-on") == "macos-15"}
        self.assertEqual(runners, {"macos-arm64-build", "macos-arm64-tests"})
        build = self.jobs["macos-arm64-build"]
        self.assertNotIn("strategy", build)
        steps = {step.get("name"): step for step in build["steps"]}
        self.assertIn("scripts/ci_macos_ctest.cmake", steps["Configure and build"]["run"])
        self.assertIn("build-cas.tar", steps["Snapshot the macOS build CAS"]["run"])
        tests = self.jobs["macos-arm64-tests"]
        self.assertEqual(tests["strategy"], {"fail-fast": False, "matrix": {"shard": [1, 2, 3]}})
        self.assertEqual(tests["env"]["KOVA_CACHE_GC_INTERVAL_SECONDS"], "disabled")
        self.assertEqual(tests["env"]["KEEL_CGU_JOBS"], "2")
        steps = tests["steps"]
        ctest, = [step for step in steps if step.get("id") == "ctest"]
        self.assertIn("scripts/run_ctest_shard.py", ctest["run"])
        self.assertIn('--shard "$SHARD" --count "$SHARD_COUNT" --jobs 3', ctest["run"])
        self.assertEqual(ctest["env"], {"SHARD": "${{ matrix.shard }}", "SHARD_COUNT": "${{ strategy.job-total }}"})
        self.assertNotIn("continue-on-error", ctest)
        restore, = [step for step in steps if "build-cas.tar" in step.get("run", "")]
        self.assertLess(steps.index(restore), steps.index(ctest))

    def test_macos_extras_run_once_even_after_ctest_failure(self):
        steps = self.jobs["macos-arm64-tests"]["steps"]
        ctest, = [step for step in steps if step.get("id") == "ctest"]
        for command, condition in (
            ("scripts/discover_kova_tests.py", ""),
            ("editors/vscode/test_lsp_stdio.mjs", " && matrix.shard == 1"),
        ):
            step, = [step for step in steps if command in step.get("run", "")]
            self.assertGreater(steps.index(step), steps.index(ctest))
            self.assertEqual(step["if"], "${{ !cancelled() && steps.ctest.outcome != 'skipped'"
                             + condition + " }}")
            self.assertNotIn("continue-on-error", step)

    def test_windows_tests_keep_three_shards_and_cgu_isolation(self):
        job = self.jobs["windows-x64-tests"]
        self.assertFalse(job["strategy"]["fail-fast"])
        self.assertEqual(job["strategy"]["matrix"]["shard"], [1, 2, 3])
        step = next(
            step for step in job["steps"]
            if step.get("name") == "Test Stage-1, external std imports, and native libraries"
        )
        self.assertEqual(step["env"]["SHARD"], "${{ matrix.shard }}")
        self.assertNotIn("continue-on-error", step)
        self.assertIn(
            'if [[ "$SHARD" == 1 ]]; then\n'
            '  ctest --preset "$preset" -R "$cgu"\n'
            'else\n'
            '  ctest --preset "$preset" -E "$cgu" -I "$((SHARD - 1)),,2"\n'
            'fi',
            step["run"],
        )

    def test_macos_required_gate_waits_for_build_job(self):
        gate = self.jobs["macos-arm64"]
        self.assertEqual(gate["needs"], ["ci-escalation", "macos-arm64-build", "macos-arm64-tests"])
        self.assertEqual(gate.get("name", "macos-arm64"), "macos-arm64")
        self.assertEqual(gate["runs-on"], "ubuntu-24.04")
        self.assertEqual(gate["if"], "always() && inputs.warm_only != true")
        gate_step = next(
            step for step in gate["steps"]
            if step.get("name") == "Require every platform job to match the CI decision"
        )
        self.assertNotIn("if", gate_step)
        self.assertNotIn("continue-on-error", gate_step)
        self.assertEqual(
            gate_step["env"]["PLATFORM_RESULTS"], "build=${{ needs.macos-arm64-build.result }} tests=${{ needs.macos-arm64-tests.result }}"
        )
        self.assertIn('if [[ "$result" != *="$expected" ]]', gate_step["run"])


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow jobs")
class NightlyWorkflowSchedulingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow("_nightly-build.yml")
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

    def test_nightly_ctest_parallelism_and_conformance_gate(self):
        for job_name, parallel in (
            ("linux", "--parallel 4"),
            ("macos-arm64", "--parallel 3"),
            ("windows-x64", "--parallel 4"),
        ):
            with self.subTest(job=job_name):
                steps = self.jobs[job_name]["steps"]
                ctest_steps = [
                    step for step in steps
                    if step.get("name") == "Test the public Stage-1 compiler and native libraries"
                ]
                self.assertEqual(len(ctest_steps), 1)
                self.assertIn("ctest --test-dir", ctest_steps[0]["run"])
                self.assertIn(parallel, ctest_steps[0]["run"])
                self.assertIn("--output-on-failure", ctest_steps[0]["run"])

        conformance = [
            step for job in self.jobs.values() for step in job["steps"]
            if step.get("name") == "Verify public Stage-1 conformance"
        ]
        self.assertEqual(len(conformance), 2)
        for step in conformance:
            self.assertIn("--gate=all", step["run"])
        self.assertFalse(any(
            step.get("name") == "Verify Stage-1 core conformance"
            or "--gate=stage1-core" in step.get("run", "")
            for job in self.jobs.values()
            for step in job["steps"]
        ))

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

    def test_macos_prebuilt_stage0_contract(self):
        macos = self.jobs["macos-arm64"]
        steps = macos["steps"]
        configure_indexes = [
            index for index, step in enumerate(steps)
            if step.get("name") == "Configure and build"
        ]
        self.assertEqual(len(configure_indexes), 1)
        configure_index = configure_indexes[0]
        configure = steps[configure_index]

        step_ids = [step.get("id") for step in steps]
        self.assertEqual(step_ids.count("setup-kova"), 1)
        self.assertEqual(step_ids.count("prebuilt"), 1)
        setup_kova_index = step_ids.index("setup-kova")
        prebuilt_index = step_ids.index("prebuilt")
        self.assertLess(setup_kova_index, prebuilt_index)
        self.assertLess(prebuilt_index, configure_index)

        self.assertEqual(
            configure["env"]["PREBUILT_KOVA"],
            "${{ steps.prebuilt.outputs.kova }}",
        )
        verification_steps = [
            step for step in steps
            if step.get("name") == "Verify public compiler bootstrap fixed point"
        ]
        self.assertEqual(len(verification_steps), 1)
        verification = verification_steps[0]
        self.assertNotIn("if", verification)
        self.assertNotIn("continue-on-error", verification)
        self.assertEqual(
            verification["run"],
            'bash scripts/verify_bootstrap.sh "$BUILD_DIR"',
        )

        cold_seed = next(
            step for step in self.jobs["linux-x64-cold-seed"]["steps"]
            if step.get("name") == "Verify cold-seed bootstrap fixed point"
        )
        self.assertIn(
            "-DKOVA_PREBUILT_COMPILER= -DKEEL_PREBUILT_STAGE1_COMPILER=",
            cold_seed["run"],
        )
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", cold_seed["run"])


if __name__ == "__main__":
    unittest.main()
