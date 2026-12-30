"""CLI coverage for native `kova test --discover`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class NativeDiscoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"KOVA_BIN does not exist: {KOVA_BIN}")

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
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
        path.write_text(contents, encoding="utf-8")
        if executable:
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def run_discover(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(KOVA_BIN), "test", "--discover", *args],
            cwd=self.root,
            env=env or os.environ.copy(),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )

    def fake_compiler(self, *, fail: set[str] | None = None, delay: float = 0.0, jobs: int | None = None) -> Path:
        return self.write("build/kova", f"""#!{sys.executable}
import json, os, sys, time
if sys.argv[1:] == ["resources", "status", "--json"]:
    if {jobs!r} is None:
        sys.exit(127)
    print(json.dumps({{"schema": "kova.arg.status.v1", "test_jobs": {jobs!r}}}))
    sys.exit(0)
if os.environ.get("KOVA") != sys.argv[0]:
    sys.exit("nested tests must use the selected compiler")
time.sleep({delay!r})
suite = sys.argv[2]
if suite in {sorted(fail or [])!r}:
    sys.stderr.write("assertion failed in " + suite + "\\n")
    sys.exit(1)
print("[PASS] " + suite)
""", executable=True)

    def test_list_text_json_filter_and_shards(self) -> None:
        res = self.run_discover(
            "--root", str(self.root), "--suite", "tests/conformance", "--suite", "tests/std_utils", "--list",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), [
            "tests/conformance/alpha.kova",
            "tests/conformance/nested/deep.kova",
            "tests/conformance/zeta.kova",
            "tests/std_utils/multiple.kova",
        ])
        res_json = self.run_discover("--root", str(self.root), "tests/conformance", "--list", "--json")
        self.assertEqual(res_json.returncode, 0, res_json.stderr)
        doc = json.loads(res_json.stdout)
        self.assertEqual(doc["schema_version"], 1)
        self.assertEqual(doc["files"], [
            "tests/conformance/alpha.kova",
            "tests/conformance/nested/deep.kova",
            "tests/conformance/zeta.kova",
        ])
        filtered = self.run_discover("--root", str(self.root), "tests/conformance", "--filter", "nested/*", "--list")
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        self.assertEqual(filtered.stdout.splitlines(), ["tests/conformance/nested/deep.kova"])
        shard = self.run_discover("--root", str(self.root), "tests/conformance", "--list", "--shard", "2/2", "--json")
        self.assertEqual(shard.returncode, 0, shard.stderr)
        self.assertEqual(json.loads(shard.stdout)["files"], ["tests/conformance/nested/deep.kova"])

    def test_bad_arguments_exit_2(self) -> None:
        for bad in (("--parallel", "0"), ("--shard", "0/2"), ("--shard", "3/2"), ("--timeout", "0")):
            with self.subTest(bad=bad):
                res = self.run_discover("--root", str(self.root), *bad)
                self.assertEqual(res.returncode, 2)

    def test_check_mode_rejects_malformed_test_attribute(self) -> None:
        malformed = self.write("tests/conformance/malformed.kova", '@test("bad"\nfn bad() {}\n')
        res = self.run_discover("--root", str(self.root), "tests/conformance", "--check", "--json")
        self.assertEqual(res.returncode, 1)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["summary"]["failed"], 1)
        self.assertIn("malformed @test", doc["summary"]["failures"][0]["stderr"])
        malformed.unlink()
        ok = self.run_discover("--root", str(self.root), "tests/conformance", "--check")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    @unittest.skipIf(os.name == "nt", "fixture requires executable shebangs")
    def test_parallel_run_failure_budget_and_timeout(self) -> None:
        compiler = self.fake_compiler(jobs=4)
        res = self.run_discover(
            "--root", str(self.root), "tests/conformance",
            "--compiler", str(compiler), "--parallel", "2", "--force-parallel", "--json",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["summary"]["passed"], 3)
        self.assertEqual(doc["summary"]["failed"], 0)
        self.assertEqual(doc["summary"]["job_budget"]["source"], "forced-parallel")
        self.assertEqual(doc["summary"]["job_budget"]["workers"], 2)

        failing = self.fake_compiler(fail={"tests/conformance/zeta.kova"}, jobs=2)
        fres = self.run_discover(
            "--root", str(self.root), "tests/conformance",
            "--compiler", str(failing), "--json",
        )
        self.assertEqual(fres.returncode, 1)
        fdoc = json.loads(fres.stdout)
        self.assertEqual(fdoc["summary"]["failed"], 1)
        self.assertEqual(fdoc["summary"]["failures"][0]["suite"], "tests/conformance/zeta.kova")

        slow = self.fake_compiler(delay=2.0, jobs=1)
        tres = self.run_discover(
            "--root", str(self.root), "tests/std_utils",
            "--compiler", str(slow), "--timeout", "0.1", "--json",
        )
        self.assertEqual(tres.returncode, 1)
        tdoc = json.loads(tres.stdout)
        self.assertIn("timed out", tdoc["summary"]["failures"][0]["stderr"])

        # Parallel worker timeout stress (exercises cross-thread DomainBytes ownership + arena destruction).
        parallel_env = {**os.environ}
        if os.name != "nt":
            parallel_env.update({
                "MallocScribble": "1",
                "MallocPreScribble": "1",
                "MallocGuardEdges": "1",
            })
        ptres = subprocess.run(
            [
                str(KOVA_BIN), "test", "--discover", "--root", str(self.root),
                "tests/conformance", "--compiler", str(slow),
                "--parallel", "2", "--force-parallel", "--timeout", "0.1", "--json",
            ],
            cwd=self.root,
            env=parallel_env,
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(ptres.returncode, 1, ptres.stdout + ptres.stderr)
        pdoc = json.loads(ptres.stdout)
        self.assertEqual(pdoc["summary"]["failed"], 3)
        for failure in pdoc["summary"]["failures"]:
            self.assertIn("timed out", failure["stderr"])

        # Sibling-family staging must clean up its temp directory recursively.
        self.write("compiler/dev_cache/helper.kova", "package dev_cache\n")
        self.write("tests/dev_cache/staged_test.kova", "@test\nfn staged() {}\n")
        stage_tmp = self.root / "stage-tmp"
        stage_tmp.mkdir()
        sres = subprocess.run(
            [
                str(KOVA_BIN), "test", "--discover", "--root", str(self.root),
                "tests/dev_cache", "--compiler", str(compiler), "--json",
            ],
            cwd=self.root,
            env={**os.environ, "TMPDIR": str(stage_tmp), "TEMP": str(stage_tmp), "TMP": str(stage_tmp)},
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(sres.returncode, 0, sres.stdout + sres.stderr)
        self.assertEqual(list(stage_tmp.iterdir()), [])


    def test_glob_semantics_and_non_exponential_backtracking(self) -> None:
        self.write("tests/glob_suite/a1.kova", "@test\nfn t1() {}\n")
        self.write("tests/glob_suite/b9.kova", "@test\nfn t2() {}\n")
        self.write("tests/glob_suite/z_.kova", "@test\nfn t3() {}\n")
        self.write("tests/glob_suite/]x.kova", "@test\nfn t4() {}\n")
        self.write("tests/glob_suite/[abc.kova", "@test\nfn t5() {}\n")

        cases = [
            ("?1.kova", ["tests/glob_suite/a1.kova"]),
            ("[a-b][0-9].kova", ["tests/glob_suite/a1.kova", "tests/glob_suite/b9.kova"]),
            ("[!a-b]?.kova", ["tests/glob_suite/]x.kova", "tests/glob_suite/z_.kova"]),
            ("[^0-9]9.kova", ["tests/glob_suite/b9.kova"]),
            ("[]a]?.kova", ["tests/glob_suite/]x.kova", "tests/glob_suite/a1.kova"]),
            ("[abc.kova", ["tests/glob_suite/[abc.kova"]),
            ("***b9***", ["tests/glob_suite/b9.kova"]),
        ]
        for pattern, expected in cases:
            with self.subTest(pattern=pattern):
                res = self.run_discover("--root", str(self.root), "tests/glob_suite", "--filter", pattern, "--list", "--json")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(json.loads(res.stdout)["files"], expected)

        # Pathological 12-star mismatch must not suffer exponential backtracking on 32B or 64B inputs.
        self.write("tests/glob_patho/" + ("a" * 32) + "c.kova", "@test\nfn p1() {}\n")
        self.write("tests/glob_patho/" + ("a" * 64) + "c.kova", "@test\nfn p2() {}\n")
        pat = "*a" * 12 + "*b"
        pres = self.run_discover("--root", str(self.root), "tests/glob_patho", "--filter", pat, "--list", "--json")
        self.assertEqual(pres.returncode, 0, pres.stderr)
        self.assertEqual(json.loads(pres.stdout)["files"], [])

    def test_timeout_parallel_and_shard_overflow_bounds(self) -> None:
        for bad in (
            ("--timeout", "9223372036.855"),
            ("--timeout", "9223372037"),
            ("--timeout", "9223372036854775.807"),
            ("--timeout", "9223372036854776"),
            ("--timeout", "9223372036854775.808"),
            ("--parallel", "9223372036854775808"),
            ("--shard", "1/9223372036854775808"),
            ("--shard", "9223372036854775808/9223372036854775808"),
        ):
            with self.subTest(bad=bad):
                res = self.run_discover("--root", str(self.root), *bad)
                self.assertEqual(res.returncode, 2, f"bad={bad} rc={res.returncode} stderr={res.stderr}")

        # Exact Duration.from_ms safe upper boundary (i64::MAX / 1_000_000 ms) is accepted.
        ok_timeout = self.run_discover(
            "--root", str(self.root), "tests/conformance",
            "--timeout", "9223372036.854", "--list", "--json",
        )
        self.assertEqual(ok_timeout.returncode, 0, ok_timeout.stderr)
        self.assertEqual(len(json.loads(ok_timeout.stdout)["files"]), 3)

        if os.name != "nt":
            compiler = self.fake_compiler(jobs=1)
            exec_timeout = self.run_discover(
                "--root", str(self.root), "tests/std_utils",
                "--compiler", str(compiler), "--timeout", "9223372036.854", "--json",
            )
            self.assertEqual(exec_timeout.returncode, 0, exec_timeout.stdout + exec_timeout.stderr)
            self.assertEqual(json.loads(exec_timeout.stdout)["summary"]["passed"], 1)

        # Shard 2 / i64::MAX must return the 2nd suite without overflowing i += shard_total.
        ok_shard = self.run_discover(
            "--root", str(self.root), "tests/conformance",
            "--shard", "2/9223372036854775807", "--list", "--json",
        )
        self.assertEqual(ok_shard.returncode, 0, ok_shard.stderr)
        self.assertEqual(json.loads(ok_shard.stdout)["files"], ["tests/conformance/nested/deep.kova"])


if __name__ == "__main__":
    unittest.main()
