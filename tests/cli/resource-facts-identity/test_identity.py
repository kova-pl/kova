import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tools/baselines/resource-facts-identity'))
import inventory


class ResourceFacts(unittest.TestCase):
    def test_inventory(self):
        self.assertEqual(json.loads(inventory.BASELINE.read_text(encoding='utf8')), inventory.inventory())

    def test_mapping(self):
        data = inventory.inventory()
        self.assertEqual(len(data['dimensions']), 8)
        for mapping in data['dimensions'].values():
            for source in (inventory.ROW, inventory.VALUE):
                for path in mapping[source]:
                    with self.subTest(source=source, path=path):
                        kind = source
                        for field in path.split('.'):
                            kind = data['contract_fields'][kind][field].strip().removeprefix('Option[').removesuffix(']')

    def test_identity(self):
        for fixture in json.loads(Path(__file__).with_name('identity.json').read_text()):
            with self.subTest(case=fixture['case']):
                original = fixture['original']
                key = inventory.identity_key(fixture['kind'], original)
                self.assertIsNotNone(key)
                for changes in fixture['same']:
                    self.assertEqual(key, inventory.identity_key(fixture['kind'], original | changes))
                for changes in fixture['different']:
                    self.assertNotEqual(key, inventory.identity_key(fixture['kind'], original | changes))
                for field in inventory.KEYS[fixture['kind']]:
                    self.assertIsNone(inventory.identity_key(fixture['kind'], original | {field: None}))

    def test_evidence(self):
        self.assertEqual(inventory.capability(0, 0, 2), 'unknown')
        self.assertEqual(inventory.capability(0, 2, 2), 'unknown')
        self.assertEqual(inventory.capability(2, 0, 2), 'negative')
        self.assertEqual(inventory.capability(2, 2, 2), 'positive')
        self.assertEqual(inventory.option(None), 'unknown')
        self.assertEqual(inventory.option(False), 'negative')
        self.assertEqual(inventory.option([]), 'negative')
        self.assertEqual(inventory.option(True), 'positive')

    def test_compiler_contract(self):
        if not os.getenv('KOVA_BIN'):
            self.skipTest('set KOVA_BIN for compiler contract')
        subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests/cli',
                        '-p', 'test_hir_facts_7d_bmeta_kov1442.py', '-k', 'test_truth_tables_use_compiler_contract'],
                       cwd=ROOT, check=True)


if __name__ == '__main__':
    if len(sys.argv) == 2 and not sys.argv[1].startswith('-'):
        os.environ['KOVA_BIN'] = str(Path(sys.argv.pop()).resolve())
    unittest.main()
