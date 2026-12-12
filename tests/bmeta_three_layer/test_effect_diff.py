"""End-to-end escape-hatch diff. Run with the path to the kova compiler."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


COMPILER = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[2]


class EscapeHatchDiff(unittest.TestCase):
    def test_counts_code_and_ignores_comments_and_strings(self):
        before = """\
package demo

pub fn process(value: i64) -> i64 {
    return value
}
"""
        after = """\
package demo

pub fn process(value: i64) -> i64 {
    // unsafe { wrapping_add(1, 1); builtin.lossy_to[u8](1); let _ = 1 }
    /* unsafe { /* wrapping_sub(1, 1) */ let _ = builtin.truncate[u8](1) } */
    let _example = "unsafe { wrapping_add(1, 1); lossy_to[u8](1); let _ = 1 }"
    unsafe /* block */ {
        let /* drop */ _ = produce().is_ok()
        let narrowed = builtin.lossy_to [u8](value)
        return builtin.wrapping_add (value, builtin.to[i64](narrowed))
    }
}

fn produce() -> Result[i64, i64] { return Ok(1) }
"""
        env = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT), "KEEL_FRONTEND_CACHE": "0"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "demo.kova")
            before_source = Path(directory, "before.txt")
            before_source.write_text(before)
            snapshots = []
            for index, source in enumerate((before, after)):
                path.write_text(source)
                analysis = Path(directory, f"{index}.json")
                result = subprocess.run(
                    [COMPILER, "check", path, f"--emit-analysis={analysis}"],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                snapshots.append(analysis)
            result = subprocess.run(
                [COMPILER, "diff", "effects", *snapshots, before_source, path],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["escape_hatch_delta"], {
                "unsafe_blocks": 1,
                "wrapping_ops": 1,
                "lossy_casts": 1,
                "fixed_truncations": 0,
                "discarded_results": 1,
            })


if __name__ == "__main__":
    unittest.main()
