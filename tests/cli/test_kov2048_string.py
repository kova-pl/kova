import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class StringContract(unittest.TestCase):
    def invoke(self, command, path):
        return subprocess.run(
            [os.environ['KOVA_BIN'], command, str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf-8',
            errors='replace', timeout=120,
        )

    def reject(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'invalid.kova'
            path.write_text(source, encoding='utf-8')
            result = self.invoke('check', path)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            return result.stdout

    def test_lengths_and_byte_indexing(self):
        result = self.invoke('run', Path(__file__).with_name('kov2048_string.kova'))
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_index_diagnostics(self):
        for expr in ('text[index]', 'text[index..limit]', 'comptime { "abc"[0] }',
                     'comptime { "abc"[0..2] }'):
            with self.subTest(expr=expr):
                output = self.reject('fn bad(text: String, index: i64, limit: i64) -> unit {\n'
                                     f'    let value = {expr}\n}}\n')
                for hint in ('E0202', '.bytes()', '.scalars()', '.graphemes()', '.slice('):
                    self.assertIn(hint, output)

    def test_escape_location(self):
        output = self.reject('fn bad() -> String {\n    return "ab\\q"\n}\n')
        self.assertIn('E0002', output)
        self.assertIn('at 2:15', output)

    def test_template_escapes(self):
        output = self.reject('fn bad() -> String {\n    return f"ab\\q"\n}\n')
        self.assertIn('E0002', output)
        self.assertIn('at 2:16', output)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'valid.kova'
            path.write_text('fn good(v: i64) -> String {\n    return f"a\\nb {{x}} {v}"\n}\n', encoding='utf-8')
            result = self.invoke('check', path)
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_library_imports(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'imports.kova'
            for module in ('std.json', 'std.text', 'std.http', 'std.cli',
                           'x.config_core', 'x.yaml', 'x.toml', 'x.dotenv'):
                with self.subTest(module=module):
                    path.write_text(f'import {module}\nfn main() {{}}\n', encoding='utf-8')
                    result = self.invoke('check', path)
                    self.assertEqual(result.returncode, 0, result.stdout)
