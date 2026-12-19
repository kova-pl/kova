"""Run each expected Vec trap in isolation in both native test modes."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get("KOVA_BIN") or ROOT / "build/kova"


class VecBlockTraps(unittest.TestCase):
    def test_invalid_block_operations(self):
        cases = [
            ("v.reserve(builtin.lossy_to[usize](-1))", "Vec capacity exceeded"),
            ("v.reserve(9223372036854775807)", "Vec capacity exceeded"),
            ("v.extend_from_within(-1, 0)", "Vec copy start out of bounds"),
            ("v.extend_from_within(2, 0)", "Vec copy start out of bounds"),
            ("v.extend_from_within(1, 1)", "invalid Vec copy count"),
            ("v.extend_from_within(0, -1)", "invalid Vec copy count"),
            ("v.extend_from_within(0, 9223372036854775807)", "Vec capacity exceeded"),
            ("let mut owners = Vec[Vec[i64]].new()\n    owners.push(move v)\n"
             "    owners.extend_from_within(0, 1)", "Vec block copy requires"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trap.kova"
            for operation, message in cases:
                path.write_text(f"""import std.collections.{{Vec}}
@test
fn invalid_operation() -> void {{
    let mut v = Vec[i64].new()
    v.push(7)
    {operation}
}}
""", encoding="utf-8")
                for flags in ([], ["--sanitize=mem"]):
                    with self.subTest(operation=operation, flags=flags):
                        result = subprocess.run(
                            [COMPILER, "test", *flags, path],
                            cwd=ROOT,
                            env={**os.environ, "KOVA_STD_DIR": str(ROOT / "std"),
                                 "KOVA_NO_CACHE": "1"},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=280, text=True,
                        )
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn(message, result.stdout)


if __name__ == "__main__":
    unittest.main()
