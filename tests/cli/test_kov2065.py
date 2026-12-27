import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


CASES = {
    'missing_bool': 'struct Flag { count: i64, enabled: bool, }\nfn main() { let flag = Flag {count: 1}\n print_i64(flag.count) }',
    'missing_option': 'struct Entry { count: i64, value: Option[i64], }\nfn main() { let entry = Entry {count: 1}\n print_i64(entry.count) }',
    'missing_private': 'import lib\nfn main() { let invoice = Invoice {total: 60}\n print_i64(invoice.total) }',
    'builder': '''struct Pair { right: String, }
fn partial(value: i64) -> Pair {
    let mut builder = meta.builder[Pair]()
    return builder.finish()
}
fn main() { print_i64(1) }''',
    'raw': 'fn raw() -> bool { return builtin.uninit[bool]() }\nfn main() { print_i64(1) }',
    'arity': 'fn raw() -> bool { return builtin.uninit[bool](1) }\nfn main() { print_i64(1) }',
    'complete': '''const LIMIT: i64 = 20
struct Empty {}
struct Boxed[T] { item: T, }
struct Page { count: i64, limit: i64 = LIMIT, }
fn choose(first: bool) -> Page {
    if first { return Page {count: 1} } else { return Page {count: 2, limit: 3} }
}
fn main() {
    let empty = Empty {}
    let wrapped = Boxed[Boxed[Page]] {item: Boxed[Page] {item: choose(true)}}
    let base = choose(false)
    let updated = Page {count: 4, ..base}
    print_i64(wrapped.item.item.limit + updated.limit + updated.count)
}''',
}


def main():
    compiler = Path(sys.argv[1]).resolve()
    cases = json.loads(Path(__file__).with_suffix('.json').read_text(encoding='utf8'))['cases']
    if cases.keys() != CASES.keys():
        raise AssertionError('Fixture and inventory names differ')
    for name, source in CASES.items():
        expected = cases[name]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'mod.kova').write_text('Mod {name: "app", version: "0.1.0"}\n', encoding='utf8')
            if name == 'missing_private':
                (root / 'lib.kova').write_text('package billing\npub struct Invoice {pub total: i64, discount: i64,}\n', encoding='utf8')
            (root / 'main.kova').write_text('package app\n' + source + '\n', encoding='utf8')
            result = subprocess.run([compiler, 'check', '.', '--format=json'], cwd=root, capture_output=True, encoding='utf8', env=dict(os.environ, KEEL_FRONTEND_CACHE='0'))
            targets = json.loads(result.stdout)['targets']
            diagnostics = [[item['severity'], item['code'], item['message']]
                           for target in targets for item in target['diagnostics']]
            if not targets or result.returncode != expected['exit'] or diagnostics != expected['diagnostics']:
                raise AssertionError((name, result.returncode, result.stdout, result.stderr))
            if name == 'complete':
                run = subprocess.run([compiler, 'run', '.'], cwd=root, capture_output=True, encoding='utf8', check=True)
                if run.stdout.strip() != expected['stdout']:
                    raise AssertionError((name, run.stdout, run.stderr))
            print(f'PASS {name}')


if __name__ == '__main__':
    main()
