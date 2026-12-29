import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class NumericTyping(unittest.TestCase):
    def check_source(self, source, expected):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'numeric.kova'
            path.write_text(source, encoding="utf-8")
            result = subprocess.run([os.environ['KOVA_BIN'], 'check', str(path)],
                                    capture_output=True, text=True, encoding="utf-8", errors='replace')
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode == 0, expected, output)
            return output

    def test_boundaries(self):
        self.check_source(Path(__file__).with_name('kov2035_numeric.kova').read_text(encoding="utf-8"), True)

    def test_overflow(self):
        for declaration in ('small: u8 = 256', 'small: u8 = -1', 'tiny: i8 = -129',
                            'large = 9223372036854775808', 'large = -9223372036854775809'):
            with self.subTest(declaration=declaration):
                self.assertIn('range', self.check_source('fn main() { let ' + declaration + ' }', False))

    def test_grouped_float_operands(self):
        for expr in ('(4.0 / 3.0) + x', 'x + (4.0 / 3.0)'):
            with self.subTest(expr=expr):
                self.check_source(f'fn f(x: f32) -> f32 {{ let value = {expr}\n return value }}\nfn main() {{}}', True)

    def test_grouped_signed_minimum(self):
        for width, expr in (('i8', '-(128)'), ('i8', '-((128))'), ('i64', '-(9223372036854775808)')):
            with self.subTest(expr=expr):
                self.check_source(f'fn f() -> {width} {{ return {expr} }}\nfn main() {{}}', True)
        self.assertIn('range', self.check_source('fn f() -> i8 { return -(129) }\nfn main() {}', False))

    def test_literal_casts(self):
        self.check_source('fn main() { let value = 0x9e3779b97f4a7c15 as u64 }', True)
        self.check_source('fn main() { let value = (0x9e3779b97f4a7c15 + 1) as u64 }', True)
        for literal, target in [('0x1_0000_0000_0000_0000', 'u64'), ('256', 'u8')]:
            with self.subTest(literal=literal, target=target):
                source = f'fn main() {{ let value = {literal} as {target} }}'
                self.assertIn(f'integer literal out of range for {target}', self.check_source(source, False))

    def test_atomic_fetch_add_u64(self):
        source = ('fn decrement(ctrl: u64) { let previous = atomic_fetch_add_u64('
                  'builtin.lossy_to[usize](ctrl + 24), 18446744073709551615) }\nfn main() {}')
        self.check_source(source, True)
        overflow = source.replace('18446744073709551615', '18446744073709551616')
        self.assertIn('integer literal out of range for u64', self.check_source(overflow, False))

    def test_mixed(self):
        output = self.check_source('fn main() {\n let left: i8 = 1\n let right: i16 = 2\n let bad = left + right\n}', False)
        self.assertIn('error[E0202]: binary operator operand type mismatch: `i8` vs `i16`', output)


if __name__ == '__main__':
    unittest.main()
