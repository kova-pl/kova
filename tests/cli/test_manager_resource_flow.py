"""Preserve the 301 snapshot and enforce the 302 restricted-operation contract."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/fixtures/manager_flow'
DEMO = ROOT / 'tests/fixtures/custom_managers_demo.kova'


# With-boundary checks run alongside operation authorization.
# Require both passes at their own source locations.
EXACT_DIAGNOSTICS = {
    'spoof': [('E0223', 11), ('E0223', 12), ('E0224', 12)],
    'missing_unsafe': [('E0223', 5), ('E0223', 6), ('E0224', 6)],
    'public_wrapper': [('E0223', 5), ('E0223', 6)],
    'unrelated': [('E0223', 5), ('E0223', 6), ('E0224', 6), ('E0724', 6)],
    'early-reset': [('E0223', 8), ('E0712', 4)],
    'early-destroy': [('E0223', 8), ('E0712', 4)],
    'demo': [('E0202', 205), ('E0202', 226), ('E0713', 55),
             ('E0724', 78), ('E0724', 83), ('E0724', 88), ('E0724', 96)],
}


def read(path):
    return path.read_text(encoding="utf-8")


def generate(directory, name, source, old, new):
    if source.count(old) != 1:
        raise ValueError(f'{name}: expected one occurrence of {old}')
    path = directory / f'{name}.kova'
    path.write_text(source.replace(old, new), encoding="utf-8")
    return path


def cases(directory, baseline):
    paths = {'demo': DEMO}
    paths['public_wrapper'] = generate(
        directory, 'public_wrapper', read(FIXTURES / 'missing_unsafe.kova').replace(
            '{uninit}', '{uninit, assume_init}'), 'slot.assume_init()', 'assume_init(slot)')
    # Keep the historical snapshot intact. Isolate the unrelated method
    # from reserved-package and missing-sibling diagnostics of a copied std.
    paths['unrelated'] = directory / 'unrelated.kova'
    paths['unrelated'].write_text("""package unrelated
import std.mem.{MemManager}
import std.mem.maybe_uninit.{MaybeUninit}
struct PolicyMgr {}
impl MemManager for PolicyMgr {
    pub fn unrelated(self, slot: MaybeUninit[i64]) -> i64 { return slot.assume_init() }
    pub fn alloc_bytes(self, size: i64, align: i64) -> i64 { return 0 }
    pub fn reset(self) -> void {}
    pub fn used_bytes(self) -> i64 { return 0 }
}
fn main() -> i64 { return 0 }
""", encoding='utf-8')
    paths['concrete_policy'] = generate(
        directory, 'concrete_policy', read(FIXTURES / 'policy.kova'), '    let gate = Gate {}',
        '''    let gate = Gate {}
    let arena = QuotaArenaMgr.create(ByteSize.b(1024))
    let manager = wrap(arena, gate)
    if manager.used_bytes() != 0 { return 2 }
    unsafe { arena.destroy() }''')
    for name, case in baseline['cases'].items():
        if name == 'concrete_policy':
            # 303 requires actual erased dispatch. Keep the 301 snapshot historical.
            case = dict(case, run='clean')
        yield name, paths.get(name, FIXTURES / f'{name}.kova'), case

    blocks = re.findall(r'^// BEGIN compile-fail (\S+) E0223\n(.*?)^// END compile-fail',
                        read(DEMO), re.M | re.S)
    snapshot = baseline['demo_blocks']
    if sorted(name for name, body in blocks) != sorted(snapshot['observed']):
        raise ValueError('E0223 fixture inventory changed')
    for name, body in blocks:
        path = directory / f'{name}.kova'
        path.write_text(re.sub(r'^//\| ?', '', body, flags=re.M), encoding='utf-8')
        yield name, path, {'expected': snapshot['expected'], 'observed': [snapshot['expected']]}


def main(compiler):
    baseline = json.loads(read(FIXTURES / 'baseline.json'))
    for filename, declarations in baseline['declarations'].items():
        source = ' '.join(read(ROOT / filename).split())
        for declaration in declarations:
            if declaration not in source:
                raise ValueError(f'{filename}: missing {declaration}')
    passed = runs = total = 0
    with tempfile.TemporaryDirectory(dir=compiler.parent) as temp:
        for name, path, case in cases(Path(temp), baseline):
            total += 1
            result = subprocess.run([compiler, 'check', path, '--format=json'], cwd=temp,
                                    capture_output=True, encoding="utf-8", timeout=60)
            data = json.loads(result.stdout)
            diagnostics = [item for part in [data, *data.get('targets', [])]
                           for item in part.get('diagnostics', [])]
            codes = [item['code'] for item in diagnostics]
            print(f"{name}: expected {case['expected']}, check rc={result.returncode} {codes}")
            if name in EXACT_DIAGNOSTICS:
                expected = EXACT_DIAGNOSTICS[name]
                actual = sorted((d['code'], d['line']) for d in diagnostics)
                if actual != expected or any(Path(d['file']).resolve() != path.resolve()
                                             or (name == 'unrelated' and d['package'] != name)
                                             for d in diagnostics):
                    print('FAIL', result.stdout, result.stderr)
                    continue
                case = dict(case, observed=[code for code, _ in expected])
            if result.returncode != int(bool(case['observed'])) or sorted(codes) != sorted(case['observed']):
                print('FAIL', result.stdout, result.stderr)
                continue
            if 'run' in case:
                runs += 1
                result = subprocess.run([compiler, 'run', path], cwd=temp, capture_output=True,
                                        encoding="utf-8", timeout=90)
                output = result.stdout + result.stderr
                print(f'  run rc={result.returncode}: {output.strip()}')
                if case['run'] == 'clean':
                    if result.returncode != 0:
                        continue
                elif result.returncode == 0 or case['run'] not in output:
                    continue
            passed += 1
    print(f'{passed}/{total} baseline cases matched; {total} checks, {runs} runs')
    return int(passed != total)


if __name__ == '__main__':
    sys.exit(main(Path(sys.argv[1]).resolve()))
