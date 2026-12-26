import os
from pathlib import Path
import re
import subprocess
import unittest


FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


class IterInferenceBaseline(unittest.TestCase):
    def invoke(self, command, fixture, expected):
        result = subprocess.run(
            [os.environ['KOVA_BIN'], command, str(FIXTURES / fixture)],
            cwd=ROOT, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / 'std')),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf-8', timeout=90,
        )
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.stdout

    def assert_inference_failure(self, fixture, names):
        output = self.invoke('check', fixture, 1)
        self.assertCountEqual(
            re.findall(r'\[E\d+\][^\r\n]*', output),
            [f'[E0202] cannot infer type arguments for generic function `{name}`; '
             'specify explicit type arguments' for name in names], output,
        )

    def test_explicit_adapters(self):
        self.invoke('run', 'explicit.kova', 0)

    def test_omitted_adapters(self):
        self.assert_inference_failure('omitted.kova', ['map', 'filter', 'collect'])

    def test_ambiguous_identity(self):
        self.assert_inference_failure('ambiguous.kova', ['map'])

    def test_unicode_cursor(self):
        self.invoke('run', 'unicode.kova', 0)
