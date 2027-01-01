"""Run with KOVA_BIN pointing to the isolated Stage-1 compiler."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


KOVA = Path(os.environ.get("KOVA_BIN", "build-g11-1a/kova")).resolve()


class InspectProgress(unittest.TestCase):
    def test_verified_points(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "demo.kova"
            src.write_text("""package demo
pub fn indirect(f: fn() -> i64) -> i64 { return f() }
pub fn counted(n: i64) -> i64 { let mut x = 0; for i in 0..n { x += i }; return x }
pub fn spin() { while true {} }
fn main() -> i64 { return 0 }
""")
            blob = root / "demo.cbpir"
            # Trap any attempted solver invocation on the ordinary build path.
            marker = root / "solver-called"
            solver = root / "z3"
            solver.write_text('#!/bin/sh\ntouch "$SOLVER_MARKER"\nexit 1\n')
            solver.chmod(0o755)
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                       SOLVER_MARKER=str(marker))
            subprocess.run([KOVA, "build", src, "--emit-cbpir", blob, "-o", root / "demo"],
                           env=env, check=True, timeout=240)
            link = root / "alias"
            link.symlink_to(root, target_is_directory=True)
            command = [KOVA, "inspect", "--progress", link / blob.name]
            data = json.loads(subprocess.check_output(command, env=env, timeout=240))
            self.assertFalse(marker.exists())
            self.assertEqual(data["schema"], "kova.progress/1")
            self.assertEqual([(r["kind"], r["bit"], r["mvs_required"], r["guard_required"])
                              for r in data["predicates"]],
                             [("Poll", 1, 1, 1), ("Yield", 2, 3, 3),
                              ("Migrate", 4, 7, 7), ("Cancel", 8, 11, 27)])
            entries = {p["name"]: p for p in data["points"] if p["instruction"] == -1}
            self.assertEqual(entries["indirect"]["caps"], 0)
            self.assertEqual(entries["indirect"]["effects"] & 9, 9)
            self.assertEqual(entries["spin"]["work"], "unknown")
            self.assertNotIn("linear", entries["spin"])
            self.assertGreater(entries["counted"]["linear"], 0)
            self.assertEqual(entries["main"]["linear"], 0)
            self.assertEqual(entries["main"]["caps"], 15)
            self.assertEqual([p["name"] for p in data["points"] if p["instruction"] >= 0],
                             ["counted", "spin"])
            blob.write_bytes(blob.read_bytes()[:64])
            rejected = subprocess.run(command, capture_output=True, timeout=240)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse(rejected.stdout)


if __name__ == "__main__":
    unittest.main()
