"""A trap escaping a worker unwinds its cleanup chain before process exit."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class JoinSetTrap(unittest.TestCase):
    def test_member_unwind(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "member.kova"
            source.write_text("""
import std.task.{JoinSet, TaskMgr}

@test
fn member_unwind() {
    let mgr = TaskMgr.isolated(2, 32)
    defer mgr.destroy()
    let set = JoinSet[i64].new(mgr)
    assert(set.spawn(move || -> i64 {
        assert_msg(false, "intentional member unwind")
        return 0
    }).is_ok())
    let _ = set.join_next()
}
""", encoding="utf-8")
            result = subprocess.run(
                [os.environ.get("KOVA_BIN") or ROOT / "build/kova",
                 "test", "--sanitize=mem", source],
                cwd=ROOT, env={**os.environ, "KOVA_STD_DIR": str(ROOT / "std")},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=280, text=True,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("runtime trap: intentional member unwind", result.stdout)
            self.assertNotIn("AddressSanitizer", result.stdout)


if __name__ == "__main__":
    unittest.main()
