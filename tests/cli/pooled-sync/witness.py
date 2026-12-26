import json
import runpy
import sys
from collections import deque
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUTPUT = HERE / 'witnesses.json'
VISIBILITY = runpy.run_path(str(ROOT / 'tools/baselines/sync-visibility/run.py'))
TABLE = HERE.parent / 'sync-visibility/expected-outcomes.json'


def shortest(events, edges, violation):
    required = {index: set() for index in range(len(events))}
    for source, target in edges:
        required[target].add(source)
    pending = deque([()])
    seen = set()
    while pending:
        trace = pending.popleft()
        if violation(trace):
            return list(trace)
        done = frozenset(trace)
        if done in seen:
            continue
        seen.add(done)
        for index, dependencies in required.items():
            if index not in done and dependencies <= done:
                pending.append(trace + (index,))
    return None


def witness(schedule, concurrent=False):
    events = schedule.split()
    previous = {}
    local = []
    operations = []
    projected = []
    for index, event in enumerate(events):
        actor, operation, key = event.split(':')
        if actor in previous:
            local.append([previous[actor], index])
        previous[actor] = index
        operations.append(operation)
        probe = {'last_access': 'write', 'reuse': 'read', 'pin': 'freeze',
                 'unpin': 'freeze', 'bump': 'freeze', 'late_wake': 'freeze',
                 'retain_access': 'freeze'}.get(operation, operation)
        projected.append(f'{actor}:{probe}:{key}')
    sync, outcomes = VISIBILITY['model'](projected)
    edges = local + list(sync)
    writer = operations.index('last_access' if 'reuse' in operations else 'write')
    reader = operations.index('reuse' if 'reuse' in operations else 'read')
    stale = shortest(events, edges, lambda trace: reader in trace and writer not in trace)
    if (stale is not None) != ('stale' in outcomes):
        raise ValueError('visibility model and HB search disagree')
    violations = {}
    if stale is not None:
        violations['missing_visibility'] = stale
    if 'reuse' in operations:
        pin, unpin = operations.index('pin'), operations.index('unpin')
        active = shortest(events, edges, lambda trace: trace and trace[-1] == reader
                          and pin in trace and unpin not in trace)
        if active is not None:
            violations['overwrite_while_pinned'] = active
    if concurrent:
        retained = operations.index('retain_access')
        joined = operations.index('join')
        overlap = shortest(events, edges, lambda trace: retained in trace and reader in trace
                           and joined not in trace)
        if overlap is not None:
            violations['exclusive_owner_retained_access'] = overlap
    return dict(events=events, program_order=local, synchronizes_with=sync,
                probe=[writer, reader], outcomes=sorted(outcomes), shortest_violations=violations)


def generate():
    VISIBILITY['check'](json.loads(TABLE.read_text(encoding='utf-8')))
    publish = 'producer:write:slot producer:send:ready '
    observe = 'worker:recv:ready worker:read:slot '
    finish = 'worker:complete:job producer:join:job'
    old = 'old:pin:slot old:last_access:slot old:unpin:slot '
    reuse = 'new:bump:generation new:reuse:slot'
    return {'scope': 'bounded model only', 'cases': {
        'delayed_wakeup': witness(publish + 'worker:late_wake:job ' + observe),
        'wake_only': witness('producer:write:slot worker:late_wake:job worker:read:slot'),
        'worker_migration': witness(publish + 'worker:migrate:cpu2 ' + observe + finish),
        'migration_only': witness('producer:write:slot worker:migrate:cpu2 worker:read:slot'),
        'concurrent_sharing': witness(publish + 'producer:retain_access:slot ' + observe + finish, True),
        'cancel_late_wakeup': witness(publish + 'producer:cancel:job producer:send:stop '
                                    'worker:recv:stop worker:late_wake:job ' + observe + finish),
        'cancelled_join': witness('worker:write:slot worker:complete:job producer:cancel:job '
                                  'producer:join_cancelled:job producer:read:slot'),
        'successful_join': witness('worker:write:slot worker:complete:job producer:join:job producer:read:slot'),
        'generation_reuse': witness(old + 'old:send:free new:recv:free ' + reuse),
        'generation_only': witness(old + reuse),
        'premature_release': witness('old:pin:slot old:last_access:slot old:send:free old:unpin:slot '
                                     'new:recv:free ' + reuse),
        'early_close': witness('producer:write:slot producer:close:ready worker:recv_cancelled:ready worker:read:slot'),
        'close_after_publish': witness(publish + 'producer:close:ready ' + observe),
    }}


if __name__ == '__main__':
    rendered = json.dumps(generate(), indent=2) + '\n'
    if sys.argv[1:] == ['--write']:
        OUTPUT.write_text(rendered, encoding='utf-8')
    else:
        print(rendered, end='')
