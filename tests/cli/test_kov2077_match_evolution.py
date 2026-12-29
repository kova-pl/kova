import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / 'tests/fixtures/kov2077'
BIN = Path(os.environ.get('KOVA_BIN', ROOT / 'build/kova')).resolve()
ENUM = 'enum State { Ready, Busy }\n'
FULL = '.Ready => 1, .Busy => 2'


def value(arms, subject='State.Ready', prefix=ENUM):
    return prefix + f'fn main() -> i64 {{ return match {subject} {{ {arms} }} }}\n'


def void(arms):
    return ENUM + 'fn act() {}\nfn main() -> i64 { match State.Ready { ' + arms + ' }\n return 0 }\n'


NESTED = '''enum Fault { Bad }
fn read() -> Option[Result[i64, Fault]] { return Some(Ok(42)) }
'''
CASES = {
    'conformance': (ROOT / 'tests/stage1_conformance/neg_match_nonexhaustive.kova').read_text(),
    'waves': value('.Empty => 1', 'Reading.Count(1)', 'enum Reading { Empty, Count(i64) }\n'),
    'value_full': value(FULL),
    'value_missing': value('.Ready => 1'),
    'value_mixed': value('.Ready => 1, .Busy => false'),
    'void_full': void('.Ready => act(), .Busy => act()'),
    'void_missing': void('.Ready => act()'),
    'void_mixed': void('.Ready => act(), .Busy => 2'),
    'guard_fallback': value('.Ready if false => 1, _ => 2'),
    'guard_only': value('.Ready if false => 1, .Busy if true => 2'),
    'nested_full': value('Some(Ok(num)) => num, Some(Err(_)) => 1, None => 2', 'read()', NESTED),
    'nested_missing': value('Some(Ok(num)) => num, None => 2', 'read()', NESTED),
    'or_full': value('.Ready | .Busy => 1'),
    'or_missing': value('.Ready | .Busy => 1', prefix='enum State { Ready, Busy, Other }\n'),
    'slice_fallback': value('[first, ..] => first, _ => 0', '[1, 2]', ''),
    # The fixed array always has a head. A slice parameter may be empty.
    'slice_missing': value('[first, ..] => first', '[1, 2]', ''),
    'slice_missing_empty': (
        'fn head(xs: []i64) -> i64 { return match xs { [first, ..] => first } }\n'
        'fn main() -> i64 { return 0 }\n'
    ),
    'reachable': value('.Ready => 1, _ => 2'),
    'unreachable': value('_ => 2, .Ready => 1'),
    'local_original': value('.Ready => 1, .Busy => 2', prefix='pub enum State { Ready, Busy }'),
    'local_variant': value('.Ready => 1, .Busy => 2', prefix='pub enum State { Ready, Busy, Other }'),
    'local_point': 'pub struct Point { pub x: i64 }\nfn main() -> i64 { let point = Point { x: 1 } return point.x }',
    'local_field': 'pub struct Point { pub x: i64, pub y: i64 }\nfn main() -> i64 { let point = Point { x: 1 } return point.x }',
}


def probe(directory, source, mode):
    output = directory / ('app.exe' if os.name == 'nt' else 'app')
    command = [BIN, mode, source]
    if mode == 'build':
        command.extend(['-o', output])
    result = subprocess.run(command, cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=45, encoding='utf8', errors='replace', env=dict(os.environ, NO_COLOR='1'))
    text = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout).strip()
    for path, label in [(directory, '$CASE'), (ROOT, '$ROOT'), (BIN.parent, '$BIN')]:
        text = text.replace(str(path), label).replace(path.as_posix(), label)
    if mode == 'build' and not result.returncode and not output.is_file():
        raise AssertionError('missing build output')
    return [result.returncode, text]


def measure(name):
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        if name in CASES:
            source = 'main.kova'
            (directory / source).write_text(CASES[name])
        else:
            import shutil
            shutil.copytree(FIX / 'packages', directory, dirs_exist_ok=True)
            if name != 'original':
                shutil.copyfile(FIX / (name + '.kova'), directory / 'producer/src/lib.kova')
            directory /= 'consumer'
            source = 'src/main.kova'
        return {mode: probe(directory, source, mode) for mode in ('check', 'build')}


NAMES = [*CASES, 'original', 'add_variant', 'add_field']


class MatchEvolution(unittest.TestCase):
    def test_verdicts(self):
        expected = json.loads((FIX / 'measured.json').read_text())
        self.assertEqual(set(expected), set(NAMES))
        for name in NAMES:
            with self.subTest(name=name):
                actual = measure(name)
                for mode, (status, diagnostic) in actual.items():
                    self.assertEqual(status, expected[name][mode][0], diagnostic)
                    if name == 'slice_missing_empty':
                        self.assertIn('missing witness: []', diagnostic)
                    for marker in re.findall(r'\[(?:E\d+|BACKEND)\]', expected[name][mode][1]):
                        self.assertIn(marker, diagnostic)


if __name__ == '__main__':
    if sys.argv[1:] == ['--capture']:
        results = {name: measure(name) for name in NAMES}
        (FIX / 'measured.json').write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')
    else:
        unittest.main()
