"""Collect actual Kova trait observations for every ordered pair in each domain."""
import itertools
import os
from pathlib import Path
import subprocess
import tempfile
from typing import NamedTuple, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
IDS = tuple(range(6))
TOTAL = ('PartialEq', 'Eq', 'PartialOrd', 'Ord')
HASHED = ('PartialEq', 'Eq', 'Hash')
# Domain order is also the shrink preference. CyclicOrder is defined modulo 3.
CASES = {
    'i64': ((0, 1, -1, -9223372036854775808, 9223372036854775807), TOTAL + ('Hash',)),
    'f64': (('zero', '-zero', 'nan', '1.0', '-1.0'), ('PartialEq', 'PartialOrd')),
    'ConstantHash': (IDS, HASHED),
    'InconsistentHash': (IDS, HASHED),
    'PartialCycle': (IDS[:3], ('PartialEq', 'PartialOrd')),
    'CyclicOrder': (IDS[:3], TOTAL),
    'Asymmetric': (IDS, ('PartialEq',)),
    'Near': (IDS, ('PartialEq',)),
}


class Observation(NamedTuple):
    eq: bool
    partial: int  # 2 = incomparable
    order: int
    same_hash: bool
    hash_a: Optional[int] = None
    hash_b: Optional[int] = None


def literal(name, value):
    if name == 'i64':
        return '-9223372036854775807 - 1' if value == -(2**63) else str(value)
    if name == 'f64':
        return value
    return f'{name} {{ id: {value} }}'


def domain_loop(name, values, caps):
    items = ', '.join(literal(name, v) for v in values)
    partial = 'partial(a, b)' if 'PartialOrd' in caps else '2'
    order = 'sign(a.cmp(b))' if 'Ord' in caps else '2'
    hash_a = f'digest_{name}(a)' if 'Hash' in caps else '0u64'
    hash_b = f'digest_{name}(b)' if 'Hash' in caps else '0u64'
    return f'''
    let xs_{name}: [{len(values)}]{name} = [{items}]
    for a in xs_{name} {{
        for b in xs_{name} {{
            let equal = a.eq(b)
            let p = {partial}
            let o = {order}
            let ha = {hash_a}
            let hb = {hash_b}
            println(f"LAW {name} {{equal}} {{p}} {{o}} {{ha}} {{hb}}")
        }}
    }}'''


def collect(binary, seed, timeout=120):
    source = (HERE / 'probe.kova.in').read_text(encoding='utf-8')
    keys = (ROOT / 'tests/conformance/col_10_keys.kova').read_text(encoding='utf-8')
    fixtures = keys[keys.index('pub struct InconsistentHash'):keys.index('fn key(')]
    loops = ''.join(domain_loop(k, *case) for k, case in CASES.items())
    source = (source.replace('// COL_10_FIXTURES', fixtures)
              .replace('SEED_LITERAL', f'{seed}u64').replace('// DOMAIN_LOOPS', loops))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'laws.kova'
        path.write_text(source, encoding='utf-8', newline="\n")
        env = os.environ.copy()
        env.setdefault('KOVA_SOURCE_ROOT', str(ROOT))
        env.setdefault('KOVA_STD_DIR', str(ROOT / 'std'))
        result = subprocess.run([binary, 'run', '--opt=0', path], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, text=True, timeout=timeout, check=True)
    tables = {k: {} for k in CASES}
    rows = iter(line.split() for line in result.stdout.splitlines() if line.startswith('LAW '))
    for name, (values, caps) in CASES.items():
        for pair in itertools.product(values, repeat=2):
            _, tag, eq, p, o, ha, hb = next(rows)
            if (tag != name or p not in ('-1', '0', '1', '2')
                    or o not in ('-1', '0', '1', '2')):
                raise ValueError(f'invalid observation for {name} {pair}')
            flags = {'true': True, 'false': False}
            hashes = (int(ha), int(hb)) if 'Hash' in caps else (None, None)
            same_hash = 'Hash' in caps and hashes[0] == hashes[1]
            tables[name][pair] = Observation(flags[eq], int(p), int(o), same_hash, *hashes)
    if next(rows, None):
        raise ValueError('extra observations')
    return tables
