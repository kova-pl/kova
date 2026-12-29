"""End-to-end regressions for verify source scanning and proof dependencies."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()
if "KOVA_BIN" not in os.environ and not KOVA.is_file():
    KOVA = ROOT / "build/kova"


class VerifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="verify-dag-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
        return path

    def verify(self, target, *args, code=0, measure=False):
        command = [KOVA, "verify", target, "--format=json", *args]
        if measure:
            # Measure this invocation only. RUSAGE_CHILDREN would also include
            # the high-water mark of any earlier solver or compiler process.
            flags = ["-l"] if sys.platform == "darwin" else ["-f", "%M maximum resident set size"]
            command = ["/usr/bin/time", *flags, *command]
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                   KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"), KOVA_NO_CACHE="1")
        start = time.monotonic()
        proc = subprocess.run(command, cwd=self.root, env=env, capture_output=True,
                              encoding="utf-8", timeout=240)
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["schema"], "kova.verify.v1")
        self.assertEqual(report["exit_code"], code)
        if measure:
            peak = re.search(r"(\d+)\s+maximum resident set size", proc.stderr)
            self.assertIsNotNone(peak, proc.stderr)
            rss = int(peak[1]) * (1 if sys.platform == "darwin" else 1024)
            self.assertLess(rss, 100_000_000, f"peak RSS {rss} bytes")
            self.assertLess(elapsed, 1.0, f"verify took {elapsed:.3f}s")
        return report

    @unittest.skipUnless(sys.platform in ("darwin", "linux") and Path("/usr/bin/time").exists(),
                         "requires macOS or GNU time")
    def test_large_contractless_target_skips_heavy_imports(self):
        # Comparable in size to window_op.kova. Repeated suffix copies during
        # lease scanning would exhaust the RSS budget even without the DAG.
        source = """package main
import std.collections.{Vec, HashMap}
import std.json.{JsonBuilder}
import lib.{broken}
""" + "".join(f"pub fn window_{i}(x: i64) -> i64 {{ return x + {i} }}\n" for i in range(2400))
        # A broken dependency makes accidental DAG execution observable.
        self.write("lib/lib.kova", "package lib\npub fn broken() -> i64 { return false }\n")
        report = self.verify(self.write("main.kova", source), measure=True)
        self.assertEqual(report["verdict"], "NO_GOALS")
        self.assertEqual(report["summary"]["goals_total"], 0)
        self.assertEqual(report["targets"], [])

    def test_g2_order_lines_and_lease_state_without_contracts(self):
        target = self.write("scan.kova", """package scan
// @range_bound "size"  1...3  range(2, 7)
// prefix_lease_read ignored
// lease_acquire buf
// lease_write buf
// lease_write buf
// lease_release buf
// lease_read buf
// @lease "another"  lo..hi
pub fn empty() -> i64 { return 0 }
""")
        output = self.root / "obligations.json"
        report = self.verify(target, "--emit-g2-obligations", output, code=10)
        items = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual([(i["kind"], i["subject"], i["span_line"], i["status"]) for i in items], [
            ("lease_acquire", "buf", 4, "proven"),
            ("lease_write", "buf", 5, "proven"),
            ("lease_write", "buf", 6, "violated"),
            ("lease_release", "buf", 7, "proven"),
            ("lease_read", "buf", 8, "violated"),
            ("lease_decl", "another", 9, "unproven"),
            ("range", "1..3", 2, "proven"),
            ("range", "<dynamic>", 9, "unproven"),
            ("range_call", "2,7", 2, "proven"),
            ("range_bound", "size", 2, "unproven"),
        ])
        self.assertEqual(report["summary"]["g2_obligations_count"], len(items))
        self.assertEqual(report["summary"]["g2_obligations_proven"], 5)
        self.assertEqual(report["summary"]["g2_obligations_violated"], 2)


if __name__ == "__main__":
    unittest.main()
