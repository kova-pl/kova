import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]


class Utf8Boundaries(unittest.TestCase):
    def test_construction(self):
        source = Path(__file__).with_name('kov2047_utf8.kova')
        result = subprocess.run([os.environ['KOVA_BIN'], 'run', str(source)],
                                cwd=ROOT, capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode(errors='replace')[:1500])


if __name__ == '__main__':
    unittest.main()
