import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'tests/conformance/kov1966_channel.kova'


class ChannelTests(unittest.TestCase):
    def run_cli(self, command, path):
        return subprocess.run(
            [os.environ.get('KOVA_BIN', 'kova'), command, str(path)],
            cwd=ROOT, env={**os.environ, 'KOVA_STD_DIR': str(ROOT / 'std')},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding='utf-8', errors='replace', timeout=90,
        )

    def test_channel(self):
        result = self.run_cli('test', FIXTURE)
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])
        self.assertEqual(result.stdout.count('[PASS]'), 3, result.stdout[-1000:])

    def test_cannot_reuse_delivered_value(self):
        source = FIXTURE.read_text(encoding='utf-8')
        delivery = 'permit.send(move parcel)'
        self.assertEqual(source.count(delivery), 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'reuse.kova'
            path.write_text(source.replace(delivery, delivery + '\n    drop(move parcel)'), encoding='utf-8')
            result = self.run_cli('check', path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('error[E0208]: use of moved `@unique` value `parcel`', result.stdout)


if __name__ == '__main__':
    unittest.main()
