"""RFC 0049 model only. Trace order fixes handoffs, not cross-task visibility.

Keys identify a child, lock generation, or individual message. The single write
and read are abstract visibility probes, not racing non-atomic Kova accesses.
Enumerate linear extensions of happens-before: a read before the write is stale.
"""

import argparse
import json
from pathlib import Path


DEFAULT = Path(__file__).resolve().parents[3] / 'tests/cli/sync-visibility/expected-outcomes.json'
OBSERVES = {
    'start': 'spawn', 'join': 'complete', 'lock': 'unlock',
    'try_lock': 'unlock', 'read_lock': 'rw_unlock', 'write_lock': 'rw_unlock',
    'recv': 'send', 'try_recv': 'send',
}
LOCAL = {'write', 'read', 'freeze', 'migrate', 'cancel', 'length', 'close',
         'try_lock_failed', 'try_send_failed', 'try_recv_failed', 'join_cancelled',
         'send_cancelled', 'recv_cancelled', 'lock_cancelled'}
OPS = LOCAL | set(OBSERVES) | set(OBSERVES.values()) | {'try_send'}


def model(events):
    previous, releases, probes = {}, {}, {}
    parents, sync = [], []
    for index, event in enumerate(events):
        task, operation, key = event.split(':')
        if not task or not key or operation not in OPS:
            raise ValueError(f'invalid event: {event}')
        required = {previous[task]} if task in previous else set()
        previous[task] = index
        if operation in ('write', 'read'):
            if operation in probes:
                raise ValueError('duplicate probe')
            probes[operation] = index, key
        elif operation in OBSERVES:
            release = releases.get((OBSERVES[operation], key))
            if release is not None:
                required.add(release)
                sync.append([release, index])
                if OBSERVES[operation] in ('send', 'spawn'):
                    del releases[OBSERVES[operation], key]
        elif operation not in LOCAL:
            releases['send' if operation == 'try_send' else operation, key] = index
        parents.append(required)
    if set(probes) != {'write', 'read'} or probes['write'][1] != probes['read'][1]:
        raise ValueError('expected one write and read of the same probe')

    def enumerate_orders(done):
        if len(done) == len(events):
            yield 'fresh' if done.index(probes['write'][0]) < done.index(probes['read'][0]) else 'stale'
            return
        for index, required in enumerate(parents):
            if index not in done and required.issubset(done):
                yield from enumerate_orders(done + [index])

    return sync, set(enumerate_orders([]))


def check(matrix):
    if matrix['version'] != 1 or not matrix['cases']:
        raise ValueError('expected a nonempty v1 matrix')
    seen = set()
    for case in matrix['cases']:
        name = case['name']
        if name in seen or not 2 <= len(case['events']) <= 8:
            raise ValueError(f'{name}: duplicate name or invalid trace length')
        seen.add(name)
        sync, allowed = model(case['events'])
        forbidden = {'fresh', 'stale'} - allowed
        if (case['sync'] != sync or case['allowed'] != sorted(allowed)
                or case['forbidden'] != sorted(forbidden)):
            raise ValueError(f'{name}: observed sync={sync}, allowed={sorted(allowed)}, forbidden={sorted(forbidden)}')
    return len(seen)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('matrix', type=Path, nargs='?', default=DEFAULT)
    args = parser.parse_args()
    try:
        count = check(json.loads(args.matrix.read_text(encoding='utf-8')))
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        parser.error(str(error))
    print(f'RFC 0049: {count} visibility cases passed (model only)')
