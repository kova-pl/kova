import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class NumericTyping(unittest.TestCase):
    def check_source(self, source, expected):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'numeric.kova'
            path.write_text(source, encoding='utf-8')
            result = subprocess.run([os.environ['KOVA_BIN'], 'check', str(path)],
                                    capture_output=True, text=True, encoding='utf-8', errors='replace')
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode == 0, expected, output)
            return output

    def test_boundaries(self):
        self.check_source(Path(__file__).with_name('kov2035_numeric.kova').read_text(), True)

    def test_overflow(self):
        for declaration in ('small: u8 = 256', 'small: u8 = -1', 'tiny: i8 = -129',
                            'large = 9223372036854775808', 'large = -9223372036854775809'):
            with self.subTest(declaration=declaration):
                self.assertIn('range', self.check_source('fn main() { let ' + declaration + ' }', False))

    def test_mixed(self):
        output = self.check_source('fn main() {\n let left: i8 = 1\n let right: i16 = 2\n let bad = left + right\n}', False)
        self.assertIn('[E0202] binary operator operand type mismatch: `i8` vs `i16`', output)


if __name__ == '__main__':
    unittest.main()
