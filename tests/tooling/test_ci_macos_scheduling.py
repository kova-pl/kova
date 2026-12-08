"""Structural invariants for the macOS CI scheduling pilot."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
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


def shell_continued_command(run: str, command: str) -> str:
    lines = run.splitlines()
    for index, line in enumerate(lines):
        if not line.strip().startswith(command):
            continue
        block = [line]
        while block[-1].rstrip().endswith("\\"):
            index += 1
            if index == len(lines):
                raise AssertionError(f"unterminated shell command: {command}")
            block.append(lines[index])
        return "\n".join(block)
    raise AssertionError(f"shell command not found: {command}")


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
            "    set_tests_properties(keelc_cgu_codegen_tests "
            "PROPERTIES COST 25 PROCESSORS 4)\n"
        )
        run_serial = (
            "if(TEST keelc_cgu_codegen_tests)\n"
            "    # test_parallel_cache_and_execution asserts an incremental codegen\n"
            "    # wall-clock budget and needs exclusive runner CPUs under ctest --parallel.\n"
            "    set_tests_properties(keelc_cgu_codegen_tests "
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
        self.assertLess(names.index(smoke["name"]), names.index("Install macOS build dependencies"))
        tools = steps[names.index("Install macOS build dependencies")]
        self.assertIn("xcrun --sdk macosx --show-sdk-path", tools["run"])
        self.assertIn("SDKROOT=", tools["run"])
        self.assertLess(names.index(smoke["name"]), names.index("Configure and build"))
        self.assertEqual(names.count("Run prebuilt compiler smoke suites"), 1)

    def test_macos_runner_allocation_is_one_build_plus_two_shards(self):
        macos_jobs = {
            name: job
            for name, job in self.jobs.items()
            if job.get("runs-on") == "macos-15"
        }
        self.assertEqual(set(macos_jobs), {"macos-arm64-build"})
        self.assertNotIn("macos-arm64-tests", self.jobs)
        self.assertNotIn("macos-arm64-tests", self.text)
        self.assertNotIn("macos-arm64-extras", self.jobs)
        self.assertNotIn("macos-arm64-extras", self.text)

        build = macos_jobs["macos-arm64-build"]
        self.assertEqual(build["runs-on"], "macos-15")
        self.assertEqual(build["timeout-minutes"], 120)
        self.assertNotIn("strategy", build)

    def test_macos_shards_cover_every_ctest_test_exactly_once(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        step_name = "Test the public Stage-1 compiler and native libraries"
        names = [step.get("name") for step in steps]
        self.assertEqual(names.count(step_name), 1)
        test_step = steps[names.index(step_name)]
        self.assertEqual(
            test_step["if"],
            "${{ !cancelled() && github.event_name != 'push' && "
            "steps.test-cas.outcome == 'success' }}",
        )
        self.assertNotIn("continue-on-error", test_step)
        self.assertIn("set -euo pipefail", test_step["run"])
        self.assertIn(
            'ctest --preset "$preset" -R "$cgu" || cgu_rc=$?',
            test_step["run"],
        )
        self.assertIn(
            'ctest --preset "$preset" --parallel 3 -E "$cgu" || rest_rc=$?',
            test_step["run"],
        )

        calls, result = self.run_macos_ctest_step(test_step)
        self.assertEqual(result.returncode, 0)
        cgu = "^keelc_cgu_codegen_tests$"
        self.assertEqual(calls, [
            ["--preset", "macos-arm64-release", "-R", cgu],
            ["--preset", "macos-arm64-release", "--parallel", "3", "-E", cgu],
        ])

        non_cgu = ["alpha", "beta", "gamma", "delta", "epsilon"]
        for cgu_index in range(len(non_cgu) + 1):
            tests = (
                non_cgu[:cgu_index]
                + ["keelc_cgu_codegen_tests"]
                + non_cgu[cgu_index:]
            )
            selected = []
            for command in calls:
                names = self.select_ctest_tests(tests, command)
                self.assertTrue(names)
                selected.extend(names)
            self.assertCountEqual(selected, tests)

    def test_macos_ctest_step_runs_remaining_tests_after_cgu_failure(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        test_step = next(
            step for step in steps
            if step.get("name") == "Test the public Stage-1 compiler and native libraries"
        )
        calls, result = self.run_macos_ctest_step(test_step, cgu_exit=5)
        self.assertEqual(result.returncode, 5)
        self.assertEqual(calls, [
            ["--preset", "macos-arm64-release", "-R", "^keelc_cgu_codegen_tests$"],
            [
                "--preset", "macos-arm64-release",
                "--parallel", "3", "-E", "^keelc_cgu_codegen_tests$",
            ],
        ])

    def test_macos_later_tests_survive_ctest_failure(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        names = [step.get("name") for step in steps]
        configure_name = "Configure isolated test compiler cache"
        self.assertEqual(names.count(configure_name), 1)
        configure = steps[names.index(configure_name)]
        self.assertEqual(configure["id"], "test-cas")
        self.assertEqual(configure["if"], "github.event_name != 'push'")
        self.assertNotIn("continue-on-error", configure)

        test_names = [
            "Test the public Stage-1 compiler and native libraries",
            "Run discovered pure-Kova test suites",
            "Verify the VS Code LSP stdio client",
        ]
        for name in test_names:
            self.assertEqual(names.count(name), 1)
            self.assertLess(names.index(configure_name), names.index(name))

        later_test_if = (
            "${{ !cancelled() && github.event_name != 'push' && "
            "steps.test-cas.outcome == 'success' }}"
        )
        for name in test_names:
            with self.subTest(step=name):
                step = steps[names.index(name)]
                self.assertEqual(step["if"], later_test_if)
                self.assertNotIn("continue-on-error", step)

    def test_macos_extras_are_required_steps_on_second_shard(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        names = [step.get("name") for step in steps]
        expected = {
            "Run discovered pure-Kova test suites":
                'python3 scripts/discover_kova_tests.py --compiler "$BUILD_DIR/kova" '
                "--force-parallel --parallel 3 --timeout 300",
            "Verify the VS Code LSP stdio client":
                'node editors/vscode/test_lsp_stdio.mjs "$BUILD_DIR/kova"',
        }
        for name, command in expected.items():
            with self.subTest(step=name):
                self.assertEqual(names.count(name), 1)
                step = steps[names.index(name)]
                self.assertEqual(
                    step["if"],
                    "${{ !cancelled() && github.event_name != 'push' && "
                    "steps.test-cas.outcome == 'success' }}",
                )
                self.assertFalse(step.get("continue-on-error", False))
                self.assertEqual(step["run"], command)

        ctest_name = "Test the public Stage-1 compiler and native libraries"
        self.assertLess(
            names.index(ctest_name),
            names.index("Run discovered pure-Kova test suites"),
        )
        self.assertLess(
            names.index("Run discovered pure-Kova test suites"),
            names.index("Verify the VS Code LSP stdio client"),
        )

    def test_windows_tests_keep_three_shards_and_cgu_isolation(self):
        job = self.jobs["windows-x64-tests"]
        self.assertFalse(job["strategy"]["fail-fast"])
        self.assertEqual(job["strategy"]["matrix"]["shard"], [1, 2, 3])
        step = next(
            step for step in job["steps"]
            if step.get("name") == "Test the public Stage-1 compiler and native libraries"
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
        self.assertEqual(gate["needs"], ["ci-escalation", "macos-arm64-build"])
        self.assertEqual(gate.get("name", "macos-arm64"), "macos-arm64")
        self.assertEqual(gate["runs-on"], "ubuntu-24.04")
        self.assertEqual(gate["if"], "always()")
        gate_step = next(
            step for step in gate["steps"]
            if step.get("name") == "Require every platform job to match the CI decision"
        )
        self.assertNotIn("if", gate_step)
        self.assertNotIn("continue-on-error", gate_step)
        self.assertEqual(
            gate_step["env"]["PLATFORM_RESULTS"], "build=${{ needs.macos-arm64-build.result }}"
        )
        self.assertIn('if [[ "$result" != *="$expected" ]]', gate_step["run"])

    @staticmethod
    def run_macos_ctest_step(step, *, cgu_exit=0, rest_exit=0):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            log = root / "ctest-calls"
            ctest = root / "ctest"
            ctest.write_text(
                '#!/usr/bin/env bash\n'
                'printf \'%s\\n\' "$*" >> "$CTEST_LOG"\n'
                'case " $* " in\n'
                '  *" -R "*) exit "$CGU_EXIT" ;;\n'
                '  *" -E "*) exit "$REST_EXIT" ;;\n'
                'esac\n',
                encoding="utf-8",
            )
            ctest.chmod(0o755)
            result = subprocess.run(
                ["bash", "-euc", step["run"]],
                cwd=ROOT,
                env={
                    **os.environ,
                    "BUILD_DIR": "build/macos-arm64-release",
                    "CTEST_LOG": str(log),
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "CGU_EXIT": str(cgu_exit),
                    "REST_EXIT": str(rest_exit),
                },
                check=False,
                capture_output=True,
                text=True,
            )
            calls = [
                shlex.split(line)
                for line in log.read_text(encoding="utf-8").splitlines()
            ]
            return calls, result

    @staticmethod
    def select_ctest_tests(tests, command):
        include = exclude = None
        indexes = range(len(tests))
        if "-R" in command:
            include = re.compile(command[command.index("-R") + 1])
        if "-E" in command:
            exclude = re.compile(command[command.index("-E") + 1])
        if "-I" in command:
            start, end, stride = command[command.index("-I") + 1].split(",")
            stop = len(tests) if not end else int(end)
            indexes = range(int(start) - 1, stop, int(stride))
        return {
            tests[index]
            for index in indexes
            if (include is None or include.search(tests[index]))
            and (exclude is None or not exclude.search(tests[index]))
        }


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
        conditional_arg = (
            'if [[ -n "$PREBUILT_KOVA" ]]; then\n'
            '  cache_args+=("-DKOVA_PREBUILT_COMPILER=$PREBUILT_KOVA")\n'
            'fi'
        )
        self.assertIn(conditional_arg, configure["run"])
        self.assertLess(
            configure["run"].index(conditional_arg),
            configure["run"].index("cmake --preset macos-arm64-release"),
        )
        self.assertEqual(configure["run"].count("-DKOVA_PREBUILT_COMPILER="), 1)
        configure_command = shell_continued_command(
            configure["run"], "cmake --preset macos-arm64-release "
        )
        self.assertIn('"${cache_args[@]}"', configure_command)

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
