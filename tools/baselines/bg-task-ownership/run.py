"""Emit the KOV-2016 responsibility baseline as JSON on stdout."""
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / 'tests/cli/bg-task-ownership/fixtures'
PATHS = [
    ('owned-handoff', 'Task', 'TaskManager', 'Task', 'TaskManager', 'manager'),
    ('borrow-escape', 'Scope', 'compiler', 'Scope', 'Scope', 'borrow_escape'),
    ('permit-drop', 'TaskManager', 'permit holder', 'SpawnPermit', 'TaskManager', 'manager'),
    ('capacity', 'TaskManager', 'submitter', 'submitter', 'submitter', 'manager'),
    ('closed', 'TaskManager', 'submitter', 'submitter', 'submitter', 'manager'),
    ('pending-permit', 'Scope', 'drainer', 'permit holder', 'Scope', 'scope-close'),
    ('permit-cancel', 'TaskManager', 'submitter', 'SpawnPermit', 'TaskManager', 'permit-abort'),
    ('late-completion', 'Scheduler', 'drainer', 'Task', 'Scope', 'scope-drain'),
    ('supervisor-drain', 'Supervisor', 'supervisor caller', 'Supervisor', 'Supervisor', 'supervisor'),
]


def probe(action, fixture):
    result = subprocess.run(
        [os.environ.get('KOVA_BIN', 'kova'), action, FIXTURES / (fixture + '.kova')],
        cwd=ROOT, capture_output=True, text=True, timeout=75,
        env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / 'std'),
                 KOVA_FRONTEND_CACHE='0'))
    output = result.stdout + result.stderr
    if action == 'check':
        passed = result.returncode > 0 and 'E0713' in output and 'borrowed non-Copy parameter' in output
    else:
        passed = result.returncode == 0 and result.stdout.splitlines() == ['run', 'drop17']
    if not passed:
        print(f'{fixture}: exit {result.returncode}\n{output}', file=sys.stderr)
    return passed


def ordered(source, *steps):
    position = 0
    for step in steps:
        index = source.find(step, position)
        if index < 0:
            return False
        position = index + len(step)
    return True


def main():
    groups = (ROOT / 'runtime/sync/task_groups.kova').read_text(encoding='utf8')
    supervisor = (ROOT / 'runtime/sync/supervisor.kova').read_text(encoding='utf8')
    task = (ROOT / 'std/task/task.kova').read_text(encoding='utf8')
    conformance = (ROOT / 'tests/conformance/rt_task_scope_permit_p0.kova').read_text(encoding='utf8')
    checks = {
        'manager': probe('run', 'manager'),
        'borrow_escape': probe('check', 'borrow_escape'),
        'permit-abort': ordered(task, 'fn spawn_with_permit(', 'if is_cancelled()',
                                'kova_sl_permit_resolve(handle, false)', 'release_permit_canceled(handle)')
                        and ordered(conformance, 'fn test_spawn_permit_canceled', 'child.try_spawn_permit',
                                    'permit.spawn_with_permit(move ||'),
        'scope-close': 'if !group_close(scope) { return JOIN_UNRESOLVED }' in groups,
        'scope-drain': ordered(groups, 'resolve TaskScope permits', 'scope_cancel_native(scope)', 'group_wait(scope)')
                       and ordered(groups, 'status < 0 && kova_cancel_is_canceled', 'kova_obs_child_cancel')
                       and ordered(conformance, 'with_cancel_shield[void]', 'monotonic_now_ns() >= deadline',
                                   'access.complete()', 'Err(SpawnErr.TimedOut)', 'manager.active() == 1',
                                   'access.wait_until', 'manager.active(), 0'),
        'supervisor': ordered(supervisor, 'fn shutdown_and_drain', 'STOPPING', 'kova_cancel_trigger',
                              'keel_task_mgr_run_all', 'keel_task_mgr_shutdown', 'keel_chunk_pool_freeze_64k')
                      and ordered(groups, 'fn supervisor_stop', 'group_close(group)', 'scope_cancel_native(group)',
                                  'fn supervisor_drain', 'supervisor_stop(group)', 'group_wait(group)',
                                  'fn supervisor_destroy', 'supervisor_drain(group)', 'group_destroy(group)'),
    }
    records = [dict(path=path, target=target, failure_receiver=receiver, cleanup_owner=cleanup,
                    final_owner=owner, evidence=evidence, passed=checks[evidence])
               for path, target, receiver, cleanup, owner, evidence in PATHS]
    report = dict(schema_version=1, artifact_id='bg-task-ownership',
                  commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                  targets_checked=sorted({record['target'] for record in records}),
                  uncovered_items=['Native scheduler race interleavings', 'Live scope drain with pending permits',
                                   'Live permit cancellation and late completion',
                                   'Live Supervisor shutdown including stuck worker execution'],
                  records=records)
    print(json.dumps(report, indent=2))
    return int(not all(checks.values()))


if __name__ == '__main__':
    sys.exit(main())
