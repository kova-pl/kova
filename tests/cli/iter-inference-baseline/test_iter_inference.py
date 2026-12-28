import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


class IterInferenceBaseline(unittest.TestCase):
    def invoke(self, command, fixture, expected, *flags):
        result = subprocess.run(
            [os.environ['KOVA_BIN'], command, str(FIXTURES / fixture), *flags],
            cwd=ROOT, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / 'std')),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf-8', timeout=90,
        )
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.stdout

    def mono_targets(self, fixture):
        with tempfile.TemporaryDirectory() as tmp:
            pir = Path(tmp) / 'out.kir'
            self.invoke('check', fixture, 0, f'--emit-cbpir={pir}')
            data = pir.read_bytes()
        # The CBPIR string pool carries package-qualified mono link names.
        targets = set(re.findall(
            rb'kova_fn_std_iter_generic\$h[0-9a-f]+\$(map|filter|collect)\$m\$([\w]+)\$h',
            data,
        ))
        outputs = set(re.findall(rb'(?:MapIter|FilterIter|Vec)\$i64[\w]*', data))
        return targets, outputs

    def test_same_specializations(self):
        explicit = self.mono_targets('explicit.kova')
        self.assertEqual(explicit[0], {
            (b'map', b'i64__i64__std_iter_generic_RangeIter'),
            (b'filter', b'i64__std_iter_generic_RangeIter'),
            (b'collect', b'i64__std_iter_generic_RangeIter'),
        })
        self.assertTrue({b'MapIter$i64_i64_RangeIter', b'FilterIter$i64_RangeIter',
                         b'Vec$i64'} <= explicit[1])
        self.assertEqual(explicit, self.mono_targets('omitted.kova'))

    def test_explicit_adapters(self):
        self.invoke('run', 'explicit.kova', 0)

    def test_omitted_adapters(self):
        self.invoke('run', 'omitted.kova', 0)

    def test_identity(self):
        self.invoke('run', 'ambiguous.kova', 0)

    def test_unicode_cursor(self):
        self.invoke('run', 'unicode.kova', 0)
