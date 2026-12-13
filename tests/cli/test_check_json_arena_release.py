"""Byte-level regressions for diagnostics retained across check verification."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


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
        expected = {"file": str(self.directory / name), "error_count": errors, "diagnostics": diagnostics}
        self.assertEqual(json.loads(run.stdout), expected)
        self.assertEqual(run.stdout, json.dumps(expected, separators=(",", ":")).encode() + b"\n")

    def test_passing_json_bytes(self):
        name = "valid.kova"
        run = self.check(name, "fn main() -> i64 { return 0 }\n", "--format=json")
        self.assert_envelope(run, name, 0, [])

    def test_frontend_error_json_bytes(self):
        name = "invalid.kova"
        run = self.check(name, "fn f() -> i64 { return missing }\n", "--format=json")
        self.assert_envelope(run, name, 1, [{
            "code": "E0201", "severity": "error", "message": "undefined variable `missing`",
            "file": name, "offset": 23, "length": 7, "line": 1, "col": 24,
            "end_line": 1, "end_col": 31,
        }])

    def test_verifier_error_between_frontend_and_finalization_warnings(self):
        name = "borrow.kova"
        source = (ROOT / "tests/conformance/coro_borrow_ifexpr.kova").read_text(encoding="utf-8")
        source = source.replace("fn pause_bool", '@deprecated(note: "use another pause")\nfn pause_bool')
        source = source.replace("fn main", '@expect(must_use, reason: "exercise ordering")\nfn main')
        run = self.check(name, source, "--format=json")
        self.assert_envelope(run, name, 1, [{
            "code": "deprecated", "severity": "warning",
            "message": "call to deprecated function `pause_bool`: use another pause",
            "file": name, "offset": 15, "length": 10, "line": 15, "col": 16,
            "end_line": 15, "end_col": 26,
        }, {
            "code": "E0912", "severity": "error",
            "message": "short-lived borrow or Arena view is live across a suspension point in main",
            "file": name, "offset": 48, "length": 1, "line": 15, "col": 49,
            "end_line": 15, "end_col": 50,
        }, {
            "code": "unfulfilled_expect", "severity": "warning",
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

    def test_agent_retains_effect_trace(self):
        run = self.check("effects.kova", '@io\nfn leaf() { println("message") }\n'
                         'fn middle() { leaf() }\npub fn outer() { middle() }\n',
                         "--format=agent", "--explain-trace=E0238")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(run.stderr, b"")
        self.assertEqual(run.stdout,
                         b'{"schema":"kova.agent-trace/1","code":"E0238","traces":'
                         b'[{"loc":"effects.kova:4:8","trace":"outer -> middle -> leaf"}]}\n')
