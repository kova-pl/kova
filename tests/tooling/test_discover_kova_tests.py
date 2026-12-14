"""Unit coverage for scripts/discover_kova_tests.py."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/discover_kova_tests.py"
sys.path.insert(0, str(ROOT / "scripts"))
import discover_kova_tests as discover


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.suites = ["tests/conformance", "tests/std_utils", "tests/dev_cache"]
        self.write("tests/conformance/zeta.kova", '@test("z")\nfn z() { assert_eq(1, 1) }\n')
        self.write("tests/conformance/alpha.kova", 'package alpha\n@test("a")\nfn a() { assert_eq(1, 1) }\n')
        self.write("tests/conformance/library.kova", 'package library\nfn helper() -> i64 { return 1 }\n')
        self.write("tests/conformance/nested/deep.kova", '@test\nfn deep() { assert_eq(1, 1) }\n')
        self.write("tests/std_utils/multiple.kova", '@test("a")\nfn a() {}\n@test("b")\nfn b() {}\n')
        self.write("tests/dev_cache/test_runner.kova", '@test\nfn runner() {}\n')
        self.write("docs/not_a_suite.kova", '@test\nfn nope() {}\n')

    def write(self, relative: str, contents: str, *, executable: bool = False) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        if executable:
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def fake_compiler(
        self, *, fail: set[str] | None = None, delay: float = 0.0,
        jobs: int | None = None, active: Path | None = None,
    ) -> Path:
        compiler = self.write("build/kova", f"""#!{sys.executable}
import json, os, pathlib, sys, time
if sys.argv[1:] == ["resources", "status", "--json"]:
    if {jobs!r} is None:
        sys.exit(127)
    print(json.dumps({{"schema": "kova.arg.status.v1", "test_jobs": {jobs!r}}}))
    sys.exit(0)
if os.environ.get("KOVA") != sys.argv[0]:
    sys.exit("nested tests must use the selected compiler")
marker = {str(active) if active is not None else None!r}
if marker is None:
    time.sleep({delay!r})
else:
    with open(marker, "x"):
        try:
            time.sleep({delay!r})
        finally:
            os.unlink(marker)
suite = sys.argv[2]
failed = {sorted(fail or [])!r}
if suite in failed:
    sys.stderr.write("assertion failed in " + suite + "\\n")
    sys.exit(1)
print("[PASS] " + suite)
""", executable=True)
        return compiler


class DiscoveryTests(Fixture):
    def test_only_files_with_test_attributes_are_discovered(self):
        suites = discover.discover(self.root, self.suites)
        expected = [
            "tests/conformance/alpha.kova",
            "tests/conformance/nested/deep.kova",
            "tests/conformance/zeta.kova",
            "tests/dev_cache/test_runner.kova",
            "tests/std_utils/multiple.kova",
        ]
        self.assertEqual(
            [suite.relative_to(self.root).as_posix() for suite in suites],
            expected,
        )

    def test_filter_matches_whole_suite(self):
        expected = discover.discover(self.root, ["tests/conformance"])
        for name in ("tests/conformance", "conformance"):
            with self.subTest(name=name):
                self.assertEqual(discover.discover(self.root, self.suites, filter_glob=name), expected)

    def test_filter_matches_relative_path_or_filename(self):
        suites = discover.discover(self.root, self.suites, filter_glob="nested/*")
        self.assertEqual(
            [suite.relative_to(self.root).as_posix() for suite in suites],
            ["tests/conformance/nested/deep.kova"],
        )
        suites = discover.discover(self.root, self.suites, filter_glob="alpha.kova")
        self.assertEqual(
            [suite.relative_to(self.root).as_posix() for suite in suites],
            ["tests/conformance/alpha.kova"],
        )

    def test_optional_suite_directories_are_skipped(self):
        suites = discover.discover(
            self.root, ["tests/conformance", "tests/sentinel", "tests/std_utils"]
        )
        self.assertEqual(len(suites), 4)

    def test_absolute_or_relative_suite_paths_are_supported(self):
        relative = discover.discover(self.root, ["tests/std_utils"])
        absolute = discover.discover(
            self.root, [str((self.root / "tests/std_utils").resolve())]
        )
        self.assertEqual(
            [suite.relative_to(self.root).as_posix() for suite in relative],
            [suite.relative_to(self.root).as_posix() for suite in absolute],
        )

    def test_list_cli_json_and_text(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--suite", "tests/std_utils", "--list",
            ]), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines, [
            "tests/conformance/alpha.kova",
            "tests/conformance/nested/deep.kova",
            "tests/conformance/zeta.kova",
            "tests/std_utils/multiple.kova",
        ])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance", "--list", "--json",
            ]), 0)
        document = json.loads(output.getvalue())
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(document["files"][0], "tests/conformance/alpha.kova")

    def test_shards_are_disjoint_and_cover_the_sorted_list(self):
        all_suites = discover.discover(self.root, self.suites)
        expected = [suite.relative_to(self.root).as_posix() for suite in all_suites]
        for total in range(1, 7):
            with self.subTest(total=total):
                shards = []
                for index in range(1, total + 1):
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(discover.main([
                            "--root", str(self.root),
                            "--suite", "tests/conformance",
                            "--suite", "tests/std_utils",
                            "--suite", "tests/dev_cache",
                            "--list", "--shard", f"{index}/{total}",
                        ]), 0)
                    shards.append(output.getvalue().splitlines())
                self.assertEqual(
                    sorted(path for shard in shards for path in shard),
                    expected,
                )
                overlaps = {
                    path for index, shard in enumerate(shards)
                    for path in shard
                    if any(path in other for other in shards[index + 1:])
                }
                self.assertFalse(overlaps)
                if total > len(expected):
                    self.assertTrue(any(not shard for shard in shards))

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root),
                "--suite", "tests/conformance",
                "--list", "--shard", "2/2", "--json",
            ]), 0)
        document = json.loads(output.getvalue())
        self.assertEqual(
            document["files"],
            ["tests/conformance/nested/deep.kova"],
        )

    def test_shard_rejects_malformed_or_out_of_range_specs(self):
        for spec in ("0/2", "3/2", "1/0", "-1/2", "1/2/3", "x/2", "1/x"):
            with self.subTest(spec=spec):
                result = subprocess.run(
                    [
                        sys.executable, "-B", str(SCRIPT),
                        "--root", str(self.root), "--list", f"--shard={spec}",
                    ],
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("argument --shard", result.stderr)
                self.assertIn("must", result.stderr)

    def test_compiler_resolution_prefers_build_then_path(self):
        build = self.fake_compiler()
        self.assertEqual(discover.resolve_compiler(self.root, None), build)
        explicit = self.write("tools/custom", "#!" + sys.executable, executable=True)
        self.assertEqual(discover.resolve_compiler(self.root, str(explicit)), explicit)
        self.assertEqual(discover.resolve_compiler(self.root, "build/kova"), build)
        with patch.object(discover.shutil, "which", return_value="/usr/bin/kova"):
            self.assertEqual(discover.resolve_compiler(self.root, None), build)
        explicit_missing = self.root / "tools/missing"
        with self.assertRaisesRegex(discover.DiscoveryError, "compiler does not exist"):
            discover.resolve_compiler(self.root, str(explicit_missing))

    def test_compiler_resolution_falls_back_to_path(self):
        with patch.object(discover.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"):
            self.assertEqual(discover.resolve_compiler(self.root, None), Path("/usr/bin/kova"))

    def test_no_compiler_fails_without_running(self):
        with patch.object(discover.shutil, "which", return_value=None), \
                redirect_stderr(io.StringIO()) as error:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
            ]), 2)
        self.assertIn("no kova found", error.getvalue())


class RunnerTests(Fixture):
    def test_budget_uses_governor_and_intersects_both_caps(self):
        compiler = self.fake_compiler(jobs=6)
        with patch.dict(os.environ, KOVA_MAX_JOBS="3"):
            budget = discover.select_job_budget(self.root, compiler, 2, 8)
        self.assertEqual(budget, discover.JobBudget(2, 3, "kova-resources"))
        with patch.dict(os.environ, KOVA_MAX_JOBS=""):
            budget = discover.select_job_budget(self.root, compiler, None, 8)
        self.assertEqual(budget, discover.JobBudget(6, 6, "kova-resources"))

    def test_legacy_compiler_keeps_one_shared_slot(self):
        with patch.dict(os.environ, KOVA_MAX_JOBS="20"):
            budget = discover.select_job_budget(self.root, self.fake_compiler(), 8, 8)
        self.assertEqual(budget, discover.JobBudget(1, 1, "conservative-fallback"))

    def test_force_parallel_overrides_governor_and_honors_max_jobs(self):
        compiler = self.fake_compiler(jobs=1)
        with patch.dict(os.environ, KOVA_MAX_JOBS=""):
            budget = discover.select_job_budget(
                self.root, compiler, 4, 8, force_parallel=True,
            )
        self.assertEqual(budget, discover.JobBudget(4, 4, "forced-parallel"))
        with patch.dict(os.environ, KOVA_MAX_JOBS="2"):
            budget = discover.select_job_budget(
                self.root, compiler, 4, 8, force_parallel=True,
            )
        self.assertEqual(budget, discover.JobBudget(2, 2, "forced-parallel"))

    def test_force_parallel_environment_and_flag_are_recorded(self):
        compiler = self.fake_compiler(jobs=1)
        for argument, environment in (
            (None, "1"),
            ("--force-parallel", "1"),
        ):
            with self.subTest(argument=argument):
                argv = [
                    "--root", str(self.root), "--suite", "tests/conformance",
                    "--compiler", str(compiler), "--parallel", "4", "--json",
                ]
                if argument:
                    argv.append(argument)
                with patch.dict(
                    os.environ,
                    {"KOVA_TEST_FORCE_PARALLEL": environment, "KOVA_MAX_JOBS": "2"},
                ), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(discover.main(argv), 0)
                budget = json.loads(output.getvalue())["summary"]["job_budget"]
                self.assertEqual(budget, {
                    "workers": 2,
                    "shared_slots": 2,
                    "source": "forced-parallel",
                })

    def test_empty_shard_runs_cleanly(self):
        compiler = self.fake_compiler(jobs=1)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--compiler", str(compiler), "--shard", "6/6", "--json",
            ]), 0)
        document = json.loads(output.getvalue())
        self.assertEqual(document["summary"]["suites"], 0)
        self.assertEqual(document["results"], [])

    @unittest.skipIf(os.name == "nt", "fixture requires executable shebangs")
    def test_independent_runners_share_slots_even_with_different_temp_roots(self):
        compiler = self.fake_compiler(jobs=1, delay=0.25, active=self.root / "active")
        self.write("other/tests/conformance/other.kova", "@test\nfn other() {}\n")
        runners = []
        for root in (self.root, self.root / "other"):
            temporary = root / "tmp"
            temporary.mkdir()
            runners.append(subprocess.Popen(
                [
                    sys.executable, "-B", str(SCRIPT), "--root", str(root),
                    "--compiler", str(compiler), "--suite", "tests/conformance",
                    "--parallel", "4", "--json",
                ],
                env=dict(os.environ, KOVA_MAX_JOBS="", TMPDIR=str(temporary)),
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        try:
            outputs = [runner.communicate(timeout=20) for runner in runners]
        finally:
            for runner in runners:
                if runner.poll() is None:
                    runner.kill()
                    runner.communicate()
        for runner, (stdout, stderr) in zip(runners, outputs):
            self.assertEqual(runner.returncode, 0, stdout + stderr)
            self.assertEqual(json.loads(stdout)["summary"]["job_budget"]["shared_slots"], 1)

    def test_passing_runner_text_and_json(self):
        compiler = self.fake_compiler()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--compiler", str(compiler), "--parallel", "2",
            ]), 0)
        text = output.getvalue()
        for suite in ("alpha.kova", "nested/deep.kova", "zeta.kova"):
            self.assertIn(f"PASS tests/conformance/{suite}", text)
        self.assertIn("3 passed, 0 failed, 3 total", text)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--compiler", str(compiler), "--json",
            ]), 0)
        document = json.loads(output.getvalue())
        self.assertEqual(document["summary"]["passed"], 3)
        self.assertEqual(document["summary"]["failed"], 0)
        self.assertGreaterEqual(document["summary"]["wall_seconds"], 0.0)
        self.assertEqual(
            [result["suite"] for result in document["results"]],
            ["tests/conformance/alpha.kova", "tests/conformance/nested/deep.kova",
             "tests/conformance/zeta.kova"],
        )

    def test_failure_report_order_and_exit_status(self):
        compiler = self.fake_compiler(fail={"tests/conformance/zeta.kova"})
        with tempfile.TemporaryDirectory() as temporary:
            json_path = Path(temporary) / "report.json"
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(discover.main([
                    "--root", str(self.root), "--suite", "tests/conformance",
                    "--compiler", str(compiler), "--json",
                ]), 1)
            document = json.loads(output.getvalue())
            self.assertEqual(document["summary"]["passed"], 2)
            self.assertEqual(document["summary"]["failed"], 1)
            self.assertEqual(document["summary"]["failures"][0]["suite"], "tests/conformance/zeta.kova")
            json_path.write_text(output.getvalue())
            report = json.loads(json_path.read_text())
            self.assertIn("assertion failed", report["summary"]["failures"][0]["stderr"])

    def test_whitebox_selection_keeps_standalone_conformance_on_checkout_std(self):
        fixture = self.write("tests/conformance/obs_capture_session.kova",
                             "import stage1.obs_capture_session.{CaptureSessionLimits}\n")
        self.assertTrue(discover.needs_whitebox(self.root, fixture))
        self.assertTrue(discover.needs_whitebox(self.root, self.root / "tests/dev_cache/test_runner.kova"))
        self.assertFalse(discover.needs_whitebox(self.root, self.root / "tests/conformance/alpha.kova"))

    def test_compiler_opt_whitebox_requires_compiler_import(self):
        for source, expected in (
            ("import stage1.opt.target_layout.{TargetLayout}", True),
            ("import stage1.direct_x86_64.x86_64_enc.{Encoder}", True),
            ('import "../../compiler/opt/target_layout.kova"', True),
            ("// import stage1.opt.target_layout.{TargetLayout}\nimport std.collections.{Vec}", False),
        ):
            with self.subTest(source=source):
                suite = self.write("tests/compiler_opt/test_layout.kova", source)
                self.assertEqual(discover.needs_whitebox(self.root, suite), expected)

    def test_dev_cache_suite_runs_with_sibling_modules(self):
        self.write("compiler/dev_cache/helper.kova", "package dev_cache\n")
        compiler = self.write("build/kova", f"""#!{sys.executable}
from pathlib import Path
import sys
entry = Path(sys.argv[2])
assert entry.is_file()
assert entry.with_name("helper.kova").read_text() == "package dev_cache\\n"
""", executable=True)
        suite = self.root / "tests/dev_cache/test_runner.kova"
        [result] = discover.run_all(self.root, [suite], compiler, parallel=1)
        self.assertTrue(result["passed"], result["stderr"])
        self.assertEqual(result["suite"], "tests/dev_cache/test_runner.kova")
        self.assertFalse(suite.with_name("helper.kova").exists())

    def test_parallelism_is_bounded_and_timeout_is_reported(self):
        compiler = self.fake_compiler(delay=0.2)
        start = discover.time.monotonic()
        results = discover.run_all(
            self.root, discover.discover(self.root, ["tests/conformance"]),
            compiler, parallel=3,
        )
        self.assertLess(discover.time.monotonic() - start, 1.2)
        self.assertEqual(len(results), 3)
        slow = self.fake_compiler(delay=2.0)
        results = discover.run_all(
            self.root, discover.discover(self.root, ["tests/std_utils"]),
            slow, parallel=1, timeout=0.05,
        )
        self.assertFalse(results[0]["passed"])
        self.assertIn("timed out", results[0]["stderr"])

    def test_filter_and_empty_selection(self):
        compiler = self.fake_compiler()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--filter", "nested/*", "--compiler", str(compiler),
            ]), 0)
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--filter", "no-match.kova", "--compiler", str(compiler),
            ]), 2)
        self.assertIn("no pure-Kova test suites matched", error.getvalue())

    def test_subprocess_runner_rejects_bad_arguments(self):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--parallel", "0"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(self.root), "--list"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tests/conformance/alpha.kova", result.stdout)

    def test_direct_check_rejects_malformed_attributes(self):
        malformed = self.write(
            "tests/conformance/malformed.kova",
            '@test("bad"\nfn bad() {}\n',
        )
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(discover.main([
                "--root", str(self.root), "--suite", "tests/conformance",
                "--check", "--json",
            ]), 1)
        document = json.loads(output.getvalue())
        self.assertEqual(document["summary"]["failed"], 1)
        self.assertIn("malformed @test", document["summary"]["failures"][0]["stderr"])
        with patch.object(discover, "resolve_compiler", return_value=None):
            malformed.unlink()
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(discover.main([
                    "--root", str(self.root), "--suite", "tests/conformance", "--check",
                ]), 0)
        self.assertEqual(
            discover.check_suite(
                self.root, self.root / "tests/conformance/alpha.kova"
            )["exit_code"],
            0,
        )

    def test_missing_executable_is_a_clean_failure(self):
        nonexec = self.write("build/not-executable", "#!/bin/sh\nexit 0\n")
        results = discover.run_all(
            self.root, discover.discover(self.root, ["tests/std_utils"]),
            nonexec, parallel=1,
        )
        self.assertFalse(results[0]["passed"])
        self.assertIn("Permission denied", results[0]["stderr"])


if __name__ == "__main__":
    unittest.main()
