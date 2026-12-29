"""Run from the checkout with KOVA_BIN set; --record refreshes snapshots."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
COST = ROOT / 'tests/dwu/004/cost'
RECORD = '--record' in sys.argv
if RECORD:
    sys.argv.remove('--record')


def inventory():
    packages = {}
    for name in ('collections', 'iter', 'iter/generic'):
        exports = {}
        for path in sorted((ROOT / 'std' / name).glob('*.kova'), key=lambda path: path.as_posix()):
            lines = path.read_text(encoding="utf-8").splitlines()
            declarations = []
            for number, line in enumerate(lines, 1):
                if re.match(r'\s*pub\s+', line):
                    signature = line.strip()
                    if 'fn ' in signature:
                        while '{' not in signature and number < len(lines):
                            signature += ' ' + lines[number].strip()
                            number += 1
                    declarations.append(signature.split('{')[0].strip())
            exports[path.name] = declarations
        packages['std.' + name.replace('/', '.')] = exports
    callers = {}
    for folder in ('std', 'tests', 'examples', 'tools'):
        for path in sorted((ROOT / folder).rglob('*.kova'), key=lambda path: path.as_posix()):
            if COST in path.parents:
                continue
            imports = re.findall(r'(?m)^\s*import\s+[^\n]*?\b(std\.(?:collections|iter(?:\.generic)?))\b', path.read_text(encoding="utf-8", errors='replace'))
            for package in set(imports):
                callers.setdefault(package, []).append(path.relative_to(ROOT).as_posix())
    return {'exports': packages, 'importers': callers}


class CollectionCost(unittest.TestCase):
    def snapshot(self, filename, actual):
        path = COST / filename
        if RECORD:
            path.write_bytes(actual.encode('utf8'))
        self.assertEqual(path.read_text(encoding="utf-8"), actual)

    def run_probe(self, name):
        result = subprocess.run([os.environ['KOVA_BIN'], 'run', str(COST / (name + '.kova'))],
                                cwd=ROOT, env=dict(os.environ, KOVA_STD_DIR=str(ROOT / 'std')),
                                capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout.strip() + '\n'

    def test_cost(self):
        trace = 'probe,total,limit,pulls,callbacks,moves,allocations,drops\n'
        for name, probe in [('counting', 'map'), ('ownership', 'vec')]:
            output = self.run_probe(name)
            expected = []
            for total in (0, 1, 4096):
                for limit in (0, 1, 10, 4097, 2):
                    items = min(total, limit)
                    moves = items if probe == 'vec' else 0
                    drops = total if probe == 'vec' and limit == 2 else moves
                    row = (probe, total, limit, min(total + 1, limit), items - moves, moves, 0, drops)
                    expected.append(','.join(map(str, row)))
            self.assertEqual(output.splitlines(), expected)
            trace += output
        self.snapshot('trace.csv', trace)

    def test_legacy(self):
        output = self.run_probe('legacy')
        self.assertEqual(output, 'slice,2,2\nOutputFull,0,3\n')
        self.snapshot('legacy.txt', output)

    def test_inventory(self):
        data = inventory()
        self.assertEqual(set(data['importers']), set(data['exports']))
        self.snapshot('inventory.json', json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + '\n')


if __name__ == '__main__':
    unittest.main()
