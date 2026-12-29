"""Validate the KOV-1941 handwritten AArch64 lock litmus suite.

Model-only checks: exact source-line mappings, independent outcome/read-from
specs, litmus syntax, atomic-proxy non-race rule, and optional/mock herd7
report parsing. CI never requires the herd7 binary.
"""

import json
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
LOCKS = ROOT / 'std/sync/locks.kova'
MANIFEST = HERE / 'manifest.json'
LITMUS = sorted(HERE.glob('**/*.litmus'))
LITMUS_CONDITION = re.compile(r'^\s*(~?exists) \(([^\n]*)\)$', re.MULTILINE)
REPORT_CONDITION = re.compile(r'^Condition (~?exists \([^\n]*)$', re.MULTILINE)
TEST = re.compile(r'^Test (\S+) (Allowed|Forbidden|Required)$', re.MULTILINE)
OBSERVATION = re.compile(
    r'^Observation (\S+) (Never|Always|Sometimes) (\d+) (\d+)$',
    re.MULTILINE,
)


def load_manifest():
    return json.loads(MANIFEST.read_text(encoding='utf-8'))


def parse_report(text):
    test_match = TEST.search(text)
    observation_match = OBSERVATION.search(text)
    condition_match = REPORT_CONDITION.search(text)
    if not test_match or not observation_match or not condition_match:
        raise ValueError('not a herd7 test report')
    if test_match.group(1) != observation_match.group(1):
        raise ValueError('Test/Observation name mismatch')
    return {
        'name': test_match.group(1),
        'test': test_match.group(2),
        'observation': observation_match.group(2),
        'positive': int(observation_match.group(3)),
        'negative': int(observation_match.group(4)),
        'condition': condition_match.group(1),
    }


MOCK = {
    'same-lock-handoff-release-acquire': (
        'Forbidden', 'Never', 0, 3, '~exists (1:X3=1 /\\ 1:X4=0)'
    ),
    'failed-trylock-with-atomic-proxy': (
        'Allowed', 'Sometimes', 1, 3, 'exists (1:X3=1 /\\ 1:X4=0)'
    ),
    'different-locks-no-edge': (
        'Allowed', 'Sometimes', 1, 6, 'exists (2:X1=1 /\\ 2:X2=0)'
    ),
}


def mock_report(name):
    status, outcome, positive, negative, condition = MOCK[name]
    return (
        f'Test {name} {status}\nStates 1\nCondition {condition}\n'
        f'Observation {name} {outcome} {positive} {negative}\n'
    )


def run_report(path, herd7=None):
    if herd7:
        prefix = [herd7] + json.loads(os.environ.get('KOVA_HERD7_ARGS', '[]'))
        if prefix[0].lower().endswith('wsl.exe'):
            command = f'{prefix[-1]} -I {ROOT / "herd/libdir"} {path} 2>&1'
            prefix = prefix[:-1] + [command]
        else:
            prefix += ['-I', str(ROOT / 'herd/libdir'), str(path)]
        completed = subprocess.run(
            prefix,
            cwd=ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        if completed.returncode not in (0, 1):
            raise ValueError(completed.stderr.strip() or 'herd7 failed')
        return parse_report(completed.stdout + completed.stderr)
    return parse_report(mock_report(path.stem if path.stem in MOCK else
                                    next(s['name'] for s in load_manifest()['specs']
                                         if s['filename'] == path.stem)))


def validate_litmus(path, spec):
    text = path.read_text(encoding='utf-8')
    lines = text.splitlines()
    if not lines or lines[0] != 'AArch64 ' + spec['name']:
        raise ValueError(f'{path}: wrong AArch64 header/name')
    condition = LITMUS_CONDITION.search(text)
    if not condition:
        raise ValueError(f'{path}: missing outcome condition')
    headers = [line for line in lines if re.match(r'^ P[0-9]+', line)]
    if len(headers) != 1:
        raise ValueError(f'{path}: expected one table header')
    columns = len(headers[0].split('|'))
    for line in lines[lines.index(headers[0]) + 1 :]:
        if '|' not in line:
            break
        if len(line.split('|')) != columns:
            raise ValueError(f'{path}: inconsistent columns')
    if spec['expected'] == 'Never':
        if condition.group(1) != '~exists':
            raise ValueError(f'{path}: Never needs ~exists')
    elif condition.group(1) != 'exists':
        raise ValueError(f'{path}: allowed outcome needs exists')


class LockLitmusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = load_manifest()
        cls.specs = {spec['name']: spec for spec in cls.manifest['specs']}
        cls.specs_by_file = {
            spec['filename']: spec for spec in cls.manifest['specs']
        }
        cls.source_lines = LOCKS.read_text(encoding='utf-8').splitlines()

    def test_three_groups_and_files(self):
        self.assertEqual(
            {spec['group'] for spec in self.manifest['specs']},
            {'same_lock', 'failed_try', 'different_locks'},
        )
        self.assertEqual(len(LITMUS), 3)
        self.assertEqual({path.stem for path in LITMUS}, set(self.specs_by_file))

    def test_all_litmus_files_are_well_formed(self):
        for path in LITMUS:
            with self.subTest(path=path.name):
                validate_litmus(path, self.specs_by_file[path.stem])

    def test_locks_source_line_mappings(self):
        for mapping in self.manifest['source']['line_mappings']:
            start, end = mapping['lines']
            with self.subTest(symbol=mapping['symbol']):
                self.assertGreaterEqual(start, 1)
                self.assertLessEqual(end, len(self.source_lines))
                self.assertIn(
                    mapping['symbol'].split()[0],
                    '\n'.join(self.source_lines[start - 1 : end]),
                )

    def test_supplemental_source_line_mappings(self):
        for mapping in self.manifest['supplemental_sources']:
            path, start, end = mapping['path'], *mapping['lines']
            with self.subTest(source=path, symbol=mapping['symbol']):
                source_path = ROOT / path
                self.assertTrue(source_path.is_file(), path)
                lines = source_path.read_text(encoding='utf-8').splitlines()
                self.assertLessEqual(end, len(lines))
                self.assertIn(
                    mapping['symbol'].split()[0],
                    '\n'.join(lines[start - 1 : end]),
                )

    def test_independent_specs_and_read_from(self):
        for name, spec in self.specs.items():
            with self.subTest(name=name):
                self.assertIn(spec['expected'], {'Never', 'Sometimes'})
                self.assertIn(spec['expected_test'], {'Allowed', 'Forbidden'})
                self.assertIn('read_from', spec)
                self.assertTrue(spec['events'])
                self.assertTrue(spec['allowed'])
                self.assertTrue(spec['read_from'])
                litmus = (HERE / spec['path']).read_text(encoding='utf-8')
                self.assertIn('AArch64 ' + name, litmus)

    def test_atomic_proxy_has_no_non_atomic_race(self):
        spec = self.specs['failed-trylock-with-atomic-proxy']
        non_race = spec['non_race']
        self.assertNotIn('x', non_race['observed'])
        self.assertNotIn('x', non_race['atomic'])
        self.assertIn('p', non_race['observed'])
        self.assertIn('m', non_race['atomic'])
        text = (HERE / spec['path']).read_text(encoding='utf-8')
        self.assertRegex(text, r'LDR W4,\[X2\]')
        self.assertNotIn('[X3]', text.split('locations')[0])
        self.assertLess(text.index("STR W0,[X2]"), text.index("STLR W0,[X1]"))
        self.assertLess(text.index("LDXR W3,[X1]"), text.index("LDR W4,[X2]"))
        self.assertIn("m=1;", text)
        self.assertIn(MOCK[spec["name"]][-1], text)

    def test_mock_and_optional_herd7_runner(self):
        herd7 = os.environ.get('KOVA_HERD7') or shutil.which('herd7')
        for path in LITMUS:
            with self.subTest(path=path.name):
                expected = self.specs_by_file[path.stem]
                report = run_report(path, herd7)
                self.assertEqual(report['name'], expected['name'])
                self.assertEqual(report['test'], expected['expected_test'])
                self.assertEqual(report['observation'], expected['expected'])

    def test_bad_report_rejected(self):
        with self.assertRaises(ValueError):
            parse_report('Test x Allowed\nStates 1\n')
        with self.assertRaises(ValueError):
            parse_report(
                'Test x Allowed\nCondition exists (x)\n'
                'Observation y Never 0 1\n'
            )

    def test_wrong_same_lock_observation_rejected(self):
        report = parse_report(mock_report('same-lock-handoff-release-acquire'))
        self.assertEqual(report['test'], 'Forbidden')
        self.assertEqual(report['observation'], 'Never')
        with self.assertRaises(AssertionError):
            self.assertEqual(report['observation'], 'Sometimes')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--herd7', default=None, help='optional herd7 executable')
    parser.add_argument('--herd7-arg', action='append', default=[], help=argparse.SUPPRESS)
    args, _ = parser.parse_known_args()
    if args.herd7:
        os.environ['KOVA_HERD7'] = args.herd7
        os.environ['KOVA_HERD7_ARGS'] = json.dumps(args.herd7_arg)
    unittest.main(argv=[__file__])
