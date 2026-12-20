"""Byte-level regressions for diagnostics retained across check verification."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


WARNING_SOURCE = ('@deprecated(note: "use fresh")\nfn old() -> i64 { return 1 }\n'
                  'fn main() -> i64 { return old() }\n')


class CheckJsonArenaReleaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-check-json-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.env = dict(os.environ, KEEL_INSTALLED_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                        KOVA_STD_DIR=str(ROOT / "std"), KEEL_FRONTEND_CACHE="0")
        for name in ("KOVA_STAGE_MEM_TRACE", "KOVA_INTERNAL_AGENT_TRACE"):
            self.env.pop(name, None)

    def check(self, name, source, *args):
        (self.directory / name).write_text(source, encoding="utf-8")
        return subprocess.run(
            [str(COMPILER), "check", *args, name], cwd=self.directory, env=self.env,
            capture_output=True, timeout=240, check=False,
        )

    def assert_envelope(self, run, name, errors, diagnostics):
        self.assertEqual(run.returncode, int(errors != 0), run.stderr)
        self.assertEqual(run.stderr, b"")
        report = json.loads(run.stdout)
        target, = report["targets"]
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["failed"], int(errors != 0))
        self.assertEqual(target["path"], str(self.directory / name))
        self.assertEqual(len(target["diagnostics"]), len(diagnostics))
        for actual, expected in zip(target["diagnostics"], diagnostics):
            expected["file"] = str(self.directory / name)
            expected["offset"] = sum(len(line) for line in (self.directory / name).read_bytes().splitlines(True)[:expected["line"] - 1]) + expected["col"] - 1
            self.assertEqual({key: actual[key] for key in expected}, expected)
        directory = self.check(name, (self.directory / name).read_text(), "--format=json", ".")
        self.assertEqual((directory.returncode, directory.stdout, directory.stderr),
                         (run.returncode, run.stdout, run.stderr))

    def test_passing_json_bytes(self):
        name = "valid.kova"
        run = self.check(name, "fn main() -> i64 { return 0 }\n", "--format=json")
        self.assert_envelope(run, name, 0, [])

    def test_failed_kir_write_preserves_status_and_warning(self):
        run = self.check("main.kova", WARNING_SOURCE, "--format=json", "--emit-cbpir=missing/out.kir")
        self.assertEqual(run.returncode, 2, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual((report["passed"], report["failed"]), (0, 1))
        target, = report["targets"]
        self.assertEqual(target["status"], "fail")
        self.assertEqual([d["severity"] for d in target["diagnostics"]], ["warning", "error"])
        self.assertEqual(target["diagnostics"][-1]["code"], "E0000")

    def test_project_check_selects_configured_entry(self):
        (self.directory / "mod.kova").write_text('Mod { name: "selection", }\n')
        (self.directory / "build.kova").write_text(
            'pub fn build(mut b: Build) -> void { b.add_exe("app", b.path("entry.kova")) }\n')
        entry = self.directory / "entry.kova"
        entry.write_text("fn main() -> i64 { return 0 }\n")
        (self.directory / "unrelated.kova").write_text("fn broken() -> i64 { return missing }\n")

        def invoke(*args):
            run = subprocess.run([COMPILER, "check", *args], cwd=self.directory, env=self.env,
                                 capture_output=True, timeout=240)
            self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
            return run.stdout

        invoke()
        for args in ((), (".",), ("--emit-analysis=analysis.json",)):
            with self.subTest(args=args):
                target, = json.loads(invoke("--format=json", *args))["targets"]
                self.assertEqual(target["path"], str(entry))
                self.assertEqual(target["status"], "pass")
        self.assertTrue((self.directory / "analysis.json").is_file())

    def test_timed_check_keeps_one_report_on_stdout(self):
        for source in (WARNING_SOURCE, "fn main() -> i64 { return missing }\n"):
            plain = self.check("main.kova", source, "--format=json")
            for flags in ((), ("--emit-cbpir=out.kir",)):
                with self.subTest(source=source, flags=flags):
                    timed = self.check("main.kova", source, "--format=json", "--timings", *flags)
                    self.assertEqual(timed.returncode, plain.returncode, timed.stderr)
                    self.assertEqual(json.loads(timed.stdout)["targets"][0]["status"],
                                     json.loads(plain.stdout)["targets"][0]["status"])
                    self.assertIn("total_us", json.loads(timed.stderr))

    def test_json_rejects_inspection_output(self):
        for flag in ("--dump-ir", "--dump-ast", "--emit-llvm", "--emit-sema-json", "--emit-bmeta"):
            with self.subTest(flag=flag):
                run = self.check("main.kova", WARNING_SOURCE, "--format=json", flag)
                self.assertEqual(run.returncode, 2, run.stderr)
                target, = json.loads(run.stdout)["targets"]
                self.assertEqual(target["status"], "fail")
                self.assertEqual(target["diagnostics"][0]["severity"], "error")

    def test_warning_json_bytes(self):
        run = self.check("b.kova", WARNING_SOURCE, "--format=json")
        self.assert_envelope(run, "b.kova", 0, [{
            "code": "W0110", "severity": "warning",
            "message": "call to deprecated function `old`: use fresh",
            "file": "b.kova", "offset": 26, "length": 3, "line": 3, "col": 27,
            "end_line": 3, "end_col": 30,
        }])

    def test_collection_releases_each_frontend_before_report(self):
        clean, warning, error = (str(self.directory / name) for name in ("a.kova", "b.kova", "c.kova"))
        Path(clean).write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        Path(warning).write_text(WARNING_SOURCE, encoding="utf-8")
        self.env["KOVA_STAGE_MEM_TRACE"] = "1"
        self.env["KEEL_VERIFY_MIDEND"] = "1"
        run = self.check("c.kova", "fn main() -> i64 { return missing }\n", "--format=json", ".")
        warning_span = {"file": warning, "offset": 86, "length": 3, "line": 3, "col": 27,
                        "end_line": 3, "end_col": 30}
        expected = {
            "schema_version": 1, "command": "check", "checked": 3, "passed": 2, "failed": 1,
            "targets": [
                {"path": clean, "status": "pass", "diagnostics": [], "lints": []},
                {"path": warning, "status": "pass", "diagnostics": [{
                    "code": "W0110", "severity": "warning",
                    "message": "call to deprecated function `old`: use fresh", "hint": "", **warning_span,
                }], "lints": [{
                    "rule": "deprecated", "code": "W0110", "severity": "warning",
                    "message": "call to deprecated function `old`", **warning_span,
                    "fix_title": "", "fix_start": 0, "fix_end": 0, "fix_replacement": "",
                }]},
                {"path": error, "status": "fail", "diagnostics": [{
                    "code": "E0201", "severity": "error", "message": "undefined variable `missing`",
                    "hint": "", "file": error, "offset": 26, "length": 7, "line": 1, "col": 27,
                    "end_line": 1, "end_col": 34,
                }], "lints": []},
            ],
        }
        self.assertEqual(run.returncode, 1, run.stderr[-2000:])
        self.assertEqual(json.loads(run.stdout), expected)
        self.assertEqual(run.stdout, json.dumps(expected, separators=(",", ":")).encode() + b"\n")
        released, verified, formatted = b"frontend_released", b"stage1_verify_emitted_kir", b"check_report_json"
        phases = [line.split()[3] for line in run.stderr.splitlines()
                  if line.startswith(b"kova stage memory: ")]
        self.assertEqual([phase for phase in phases if phase in (released, verified, formatted)],
                         [released, verified, formatted] * 2 + [released, formatted])

    def test_frontend_error_json_bytes(self):
        name = "invalid.kova"
        run = self.check(name, "fn f() -> i64 { return missing }\n", "--format=json")
        self.assert_envelope(run, name, 1, [{
            "code": "E0201", "severity": "error", "message": "undefined variable `missing`",
            "file": name, "offset": 23, "length": 7, "line": 1, "col": 24,
            "end_line": 1, "end_col": 31,
        }])

    def test_optimized_borrow_verification_matches_plain_check(self):
        source = (ROOT / "tests/conformance/coro_borrow_ifexpr.kova").read_text(encoding="utf-8")
        self.env.pop("KEEL_VERIFY_MIDEND", None)
        for flag in ("-O2", "--release"):
            with self.subTest(flag=flag):
                plain = self.check("borrow.kova", source, flag)
                structured = self.check("borrow.kova", source, "--format=json", flag)
                self.assertEqual(plain.returncode, 1, plain.stderr)
                self.assertEqual(structured.returncode, plain.returncode, structured.stderr)
                target, = json.loads(structured.stdout)["targets"]
                error, = [d for d in target["diagnostics"] if d["severity"] == "error"]
                self.assertEqual(error["code"], "E0912")
                self.assertIn(b"E0912", plain.stdout + plain.stderr)
                self.assertIn(error["message"].encode(), plain.stdout + plain.stderr)

    def test_verifier_error_between_frontend_and_finalization_warnings(self):
        name = "borrow.kova"
        source = (ROOT / "tests/conformance/coro_borrow_ifexpr.kova").read_text(encoding="utf-8")
        source = source.replace("fn pause_bool", '@deprecated(note: "use another pause")\nfn pause_bool')
        source = source.replace("fn main", '@expect(must_use, reason: "exercise ordering")\nfn main')
        run = self.check(name, source, "--format=json")
        self.assert_envelope(run, name, 1, [{
            "code": "W0110", "severity": "warning",
            "message": "call to deprecated function `pause_bool`: use another pause",
            "file": name, "offset": 15, "length": 10, "line": 15, "col": 16,
            "end_line": 15, "end_col": 26,
        }, {
            "code": "E0912", "severity": "error",
            "message": "short-lived borrow or Arena view is live across a suspension point in main",
            "file": name, "offset": 48, "length": 1, "line": 15, "col": 49,
            "end_line": 15, "end_col": 50,
        }, {
            "code": "W0116", "severity": "warning",
            "message": "unfulfilled `@expect(must_use)`: expected diagnostic did not occur; remove stale `@expect`",
            "file": name, "offset": 1, "length": 6, "line": 11, "col": 2,
            "end_line": 11, "end_col": 8,
        }])
        self.env["KOVA_STAGE_MEM_TRACE"] = "1"
        traced = self.check(name, source, "--format=json")
        self.assertEqual((traced.returncode, traced.stdout), (run.returncode, run.stdout))
        phases = [line.split()[3] for line in traced.stderr.splitlines()
                  if line.startswith(b"kova stage memory: ")]
        for phase in (b"stage1_verify_emitted_kir", b"kir_verify_borrow_parse_scratch"):
            self.assertIn(phase, phases)
            self.assertIn(b"frontend_released", phases[:phases.index(phase)])

    def test_collection_retains_effect_trace_after_release(self):
        source = ('@io\nfn leaf() { println("message") }\n'
                  'fn middle() { leaf() }\npub fn outer() { middle() }\n')
        (self.directory / "valid.kova").write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        self.env["KOVA_STAGE_MEM_TRACE"] = "1"
        human = self.check("effects.kova", source, ".")
        self.assertEqual(human.returncode, 1, human.stderr)
        self.assertIn(b"(note: outer -> middle -> leaf)", human.stdout)
        self.assertIn(b"frontend_released", human.stderr)

        self.env["KOVA_INTERNAL_AGENT_TRACE"] = "1"
        structured = self.check("effects.kova", source, "--format=json", ".")
        self.assertEqual(structured.returncode, 1, structured.stderr)
        targets = json.loads(structured.stdout)["targets"]
        effect = next(d for target in targets for d in target["diagnostics"] if d["code"] == "E0238")
        self.assertEqual(effect["trace"], "outer -> middle -> leaf")
        self.assertIn(b"frontend_released", structured.stderr)

    def test_agent_retains_effect_trace(self):
        run = self.check("effects.kova", '@io\nfn leaf() { println("message") }\n'
                         'fn middle() { leaf() }\npub fn outer() { middle() }\n',
                         "--format=agent", "--explain-trace=E0238")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(run.stderr, b"")
        self.assertEqual(run.stdout,
                         b'{"schema":"kova.agent-trace/1","code":"E0238","traces":' +
                         ('[{"loc":"' + str(self.directory / "effects.kova") + ':4:8","trace":"outer -> middle -> leaf"}]}\n').encode())
