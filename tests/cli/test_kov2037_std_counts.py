import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = os.environ.get("KOVA_BIN", ROOT / "build/kova")


class SignedCounts(unittest.TestCase):
    def test_native(self):
        subprocess.run([KOVA, "run", "tests/fixtures/kov2037_std_counts.kova"],
                       cwd=ROOT, check=True, timeout=120)

    def test_targets(self):
        for target in ("wasm32-unknown-unknown", "i686-unknown-linux-gnu"):
            with self.subTest(target=target):
                subprocess.run([KOVA, "check", "--target=" + target,
                                "tests/fixtures/kov2037_target_counts.kova"],
                               cwd=ROOT, check=True, timeout=120)


if __name__ == "__main__":
    unittest.main()
