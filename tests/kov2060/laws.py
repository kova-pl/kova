"""Finite comparison law evidence only. Never a proof or a container safety premise."""
import argparse
import itertools
import json
import os
from pathlib import Path
import random
import shlex
import subprocess
import sys

from probe import CASES, HERE, collect


REPLAY_ENV = ('KOVA_RT_LIB', 'KOVA_SOURCE_ROOT', 'KOVA_STD_DIR', 'KOVA_BACKEND_RSP')


def replay_command(binary, seed, name, law, indices):
    overrides = [f'{key}={os.environ[key]}' for key in REPLAY_ENV if key in os.environ]
    return shlex.join(['env', *overrides, sys.executable, '-B', str(HERE / 'laws.py'),
                       str(binary), '--seed', str(seed), '--replay', name, law, *map(str, indices)])


def reversal(ab, ba):
    return ba == (2 if ab == 2 else -ab)


# Predicate arguments are observations for ab, ba, bc, ac (aa for unary).
LAWS = {
    'PartialEq.symmetry': (2, lambda ab, ba: not ab.eq or ba.eq),
    'PartialEq.transitivity': (3, lambda ab, ba, bc, ac: not (ab.eq and bc.eq) or ac.eq),
    'Eq.reflexivity': (1, lambda aa: aa.eq),
    'PartialOrd.reversal': (2, lambda ab, ba: reversal(ab.partial, ba.partial)),
    'PartialOrd.transitivity': (3, lambda ab, ba, bc, ac:
                                ab.partial not in (-1, 1) or ab.partial != bc.partial
                                or ac.partial == ab.partial),
    'PartialOrd.agreement': (2, lambda ab, ba: (ab.partial == 0) == ab.eq),
    'Ord.totality': (2, lambda ab, ba: ab.order in (-1, 0, 1)
                     and ab.partial == ab.order and (ab.order == 0) == ab.eq),
    'Ord.antisymmetry': (2, lambda ab, ba: ab.order == -ba.order),
    'Ord.transitivity': (3, lambda ab, ba, bc, ac:
                         (not (ab.order <= 0 and bc.order <= 0) or ac.order <= 0)
                         and (not (ab.order < 0 and bc.order < 0) or ac.order < 0)),
    'Eq+Hash.same_seed': (2, lambda ab, ba: not ab.eq or ab.same_hash),
}

EXPECTED = {
    ('InconsistentHash', 'Eq+Hash.same_seed'): (0, 2),
    ('CyclicOrder', 'Ord.transitivity'): (0, 1, 2),
    ('CyclicOrder', 'PartialOrd.transitivity'): (0, 1, 2),
    ('PartialCycle', 'PartialOrd.transitivity'): (0, 1, 2),
    ('Asymmetric', 'PartialEq.symmetry'): (0, 1),
    ('Near', 'PartialEq.transitivity'): (0, 1, 2),
}


def holds(table, predicate, values):
    a = values[0]
    if len(values) == 1:
        return predicate(table[a, a])
    b = values[1]
    args = [table[a, b], table[b, a]]
    if len(values) == 3:
        c = values[2]
        args.extend([table[b, c], table[a, c]])
    return predicate(*args)


def check(name, law, table, seed, binary, replay=None):
    domain, caps = CASES[name]
    arity, predicate = LAWS[law]
    report = dict(case=name, law=law, domain=domain, capabilities=caps, seed=seed,
                  scope='finite sample only; no proof or container safety guarantee')
    if not set(law.split('.')[0].split('+')).issubset(caps):
        return dict(report, evidence='unsupported')
    if table is None:
        return dict(report, evidence='timeout')

    def fails(indices):
        return not holds(table, predicate, [domain[i] for i in indices])

    samples = list(itertools.product(range(len(domain)), repeat=arity))
    if replay is not None:
        if replay not in samples:
            raise ValueError('invalid replay indices')
        samples = [replay]
    else:
        random.Random(seed).shuffle(samples)
    for count, initial in enumerate(samples, 1):
        if not fails(initial):
            continue
        # Search every smaller rank, including simultaneous changes to multiple
        # arguments. The first failure is globally minimal in this finite domain.
        minimal = next(filter(fails, sorted(samples)))
        return dict(report, evidence='counterexample_found', checked=count,
                    initial=[domain[i] for i in initial],
                    witness=[domain[i] for i in minimal],
                    replay=replay_command(binary, seed, name, law, minimal))
    return dict(report, evidence='sampled_pass', checked=len(samples))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('binary', type=Path)
    parser.add_argument('--seed', type=int, default=2062)
    parser.add_argument('--replay', nargs='+', help='case law and domain indices')
    args = parser.parse_args()
    if not 0 <= args.seed < 2**64:
        parser.error('seed must fit u64')
    binary = args.binary.absolute()
    try:
        tables = collect(binary, args.seed)
    except subprocess.TimeoutExpired:
        tables = {}
    if args.replay:
        name, law, *indices = args.replay
        result = check(name, law, tables.get(name), args.seed, binary, tuple(map(int, indices)))
        print(json.dumps(result))
        return int(result['evidence'] != 'counterexample_found')

    found = {}
    for name in CASES:
        for law in LAWS:
            result = check(name, law, tables.get(name), args.seed, binary)
            print(json.dumps(result))
            if result['evidence'] == 'counterexample_found':
                found[name, law] = tuple(result['witness'])
    if not tables or found != EXPECTED:
        print(f'expected {EXPECTED}, got {found}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
