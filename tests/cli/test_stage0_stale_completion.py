"""Mutation calibration for one fixed late-write schedule, independent of replay equality."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
GUARD = "    if late_io_gen == st.active_io_gen {"
REPLAYS = 32


class StaleCompletionTest(unittest.TestCase):
    def test_generation_guard(self):
        source = (ROOT / "examples/raftkv_ref/main.kova").read_text()
        self.assertEqual(source.count(GUARD), 1)
        start, body = source.split(GUARD)
        write, end = body.split("\n    }", 1)
        self.assertIn("st.committed_index = 99", write)
        mutant = start + write + end

        with tempfile.TemporaryDirectory() as directory:
            for name, text, status, output in (
                ("intact", source, 0, "102"),
                ("unguarded", mutant, 1, "WAL invariant violated before recovery"),
            ):
                path = Path(directory) / f"{name}.kova"
                path.write_text(text)
                binary = path.with_suffix("")
                subprocess.run([COMPILER, "build", path, "-o", binary], cwd=ROOT,
                               check=True, timeout=240)
                for replay in range(REPLAYS):
                    with self.subTest(case=name, replay=replay):
                        result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
                        self.assertEqual(result.returncode, status, result.stderr)
                        self.assertEqual(result.stdout.strip(), output)


if __name__ == "__main__":
    unittest.main()
