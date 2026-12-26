"""Executable differential baseline for KOV-1901.

This pins the observed compiler behavior and separately asserts that every
known gap is recorded in ``tools/baselines/dyn-frame-liveness/matrix.json``.
It never asserts that the target guarantee holds, and it never touches
production compiler, stdlib or runtime code.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/cli/dyn-frame-liveness'
MATRIX = ROOT / 'tools/baselines/dyn-frame-liveness/matrix.json'
KOVA = os.environ.get('KOVA_BIN', str(ROOT / 'build/kova'))
CLEAN_ENV = {
    'KEEL_FRONTEND_CACHE': '0',
    'KEEL_CGU_CACHE': '0',
    'KOVA_SOURCE_ROOT': str(ROOT),
    'KOVA_STD_DIR': str(ROOT / 'std'),
}
FRAME_TRACE = re.compile(r'kova-frame event=(enter|pending|complete|destroy) ')


def invoke(*args, cwd, env=None):
    merged = dict(os.environ, **CLEAN_ENV)
    if env:
        merged.update(env)
    return subprocess.run([str(a) for a in args], cwd=cwd, env=merged,
                          capture_output=True, text=True, encoding='utf-8', timeout=120)


def build_and_run(source, cwd, opt, env=None):
    suffix = '.exe' if os.name == 'nt' else ''
    exe = Path(cwd) / f'{source.stem}-o{opt}{suffix}'
    build = invoke(KOVA, 'build', source, '--verify-llvm', f'--opt={opt}',
                   '--coro-mode=stackless', '-o', exe, cwd=cwd)
    if build.returncode != 0:
        raise AssertionError((source.name, opt, build.stdout, build.stderr))
    return invoke(exe, cwd=cwd, env=env)


def analysis_functions(source, cwd):
    snapshot = Path(cwd) / f'{source.stem}.analysis.json'
    result = invoke(KOVA, 'check', source, f'--emit-analysis={snapshot}', cwd=cwd)
    if result.returncode != 0:
        raise AssertionError((source.name, result.stdout, result.stderr))
    return {f['name']: f for f in json.loads(snapshot.read_text(encoding='utf8'))['functions']}


class DynFrameBaseline(unittest.TestCase):
    def test_unknown_dispatch_does_not_promise_no_alloc(self):
        with tempfile.TemporaryDirectory() as tmp:
            functions = analysis_functions(FIXTURES / 'dispatch.kova', tmp)
            self.assertEqual(functions['call_static']['effects']['inferred_effects'], [])
            for name in ('call_dyn', 'call_fnptr'):
                with self.subTest(name=name):
                    effects = functions[name]['effects']['inferred_effects']
                    self.assertIn('may_alloc', effects)
                    self.assertIn('may_suspend', effects)
                    self.assertNotIn('no_alloc', effects)

    def test_real_cancel_dyn_payload_known_gap(self):
        # Real carrier + provider; a dyn object, not a captured closure. Record
        # the observed missing destructor instead of hiding it.
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / 'client.kova'
            client.write_text(self._cancel_source(), encoding='utf8')
            for opt in (0, 2):
                for mode in ('local', '4'):
                    with self.subTest(opt=opt, mode=mode):
                        result = build_and_run(client, tmp, opt,
                                               env={'KOVA_TEST_CARRIERS': mode, 'KOVA_FRAME_TRACE': '1'})
                        lines = result.stdout.splitlines()
                        self.assertIn('run 41', lines)
                        self.assertNotIn('drop 41', lines)
                        self.assertIn('0 != 1', result.stderr)
                        self.assertNotRegex(result.stderr, FRAME_TRACE)

    def test_real_cancel_drop_gap_is_independent_of_frame_stat(self):
        # With the frame-count assert removed the run drains, yet drop 41 is
        # still absent and no frame event appears: the drop gap is separate.
        with tempfile.TemporaryDirectory() as tmp:
            source = self._cancel_source().replace(
                '    assert_eq(unsafe { keel_sl_stats_spawned() }, 1)\n', '')
            client = Path(tmp) / 'client.kova'
            client.write_text(source, encoding='utf8')
            for opt in (0, 2):
                for mode in ('local', '4'):
                    with self.subTest(opt=opt, mode=mode):
                        result = build_and_run(client, tmp, opt,
                                               env={'KOVA_TEST_CARRIERS': mode, 'KOVA_FRAME_TRACE': '1'})
                        self.assertEqual(result.returncode, 42, result.stderr)
                        lines = result.stdout.splitlines()
                        self.assertIn('run 41', lines)
                        self.assertNotIn('drop 41', lines)
                        self.assertNotRegex(result.stderr, FRAME_TRACE)

    def test_closure_in_dyn_inline_vs_boxed_known_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / 'closure.kova'
            client.write_text(self._closure_script(), encoding='utf8')
            for opt in (0, 2):
                with self.subTest(opt=opt):
                    result = build_and_run(client, tmp, opt)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    lines = result.stdout.splitlines()
                    self.assertIn('body-inline', lines)
                    self.assertIn('body-boxed', lines)
                    # Neither the captured Ticket nor the replaced owner drops.
                    self.assertNotIn('drop ticket 41', lines)
                    self.assertNotIn('drop ticket 40', lines)

    def test_partial_construction_dyn_payload_known_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / 'partial.kova'
            client.write_text((FIXTURES / 'partial_dyn_construction.kova').read_text(encoding='utf8'),
                              encoding='utf8')
            for opt in (0, 2):
                with self.subTest(opt=opt):
                    result = build_and_run(client, tmp, opt)
                    self.assertEqual(result.returncode, 42, result.stderr)
                    lines = result.stdout.splitlines()
                    self.assertIn('job acquired', lines)
                    self.assertIn('construction err 7', lines)
                    self.assertNotIn('drop action 1', lines)

    def test_valid_lease_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Path(tmp) / 'lease.kova'
            client.write_text((FIXTURES / 'rfc0010_lease.kova').read_text(encoding='utf8'),
                              encoding='utf8')
            for opt in (0, 2):
                with self.subTest(opt=opt):
                    result = build_and_run(client, tmp, opt)
                    self.assertEqual(result.returncode, 42, result.stderr)
                    lines = result.stdout.splitlines()
                    self.assertLess(lines.index('lease released'), lines.index('drop item 41'))
                    self.assertLess(lines.index('drop item 41'), lines.index('reclaimed 1'))
                    self.assertLess(lines.index('reclaimed 1'), lines.index('drained'))
                    self.assertEqual(lines[-1], 'drop item 42')

    def test_matrix_records_known_gaps_not_targets(self):
        matrix = json.loads(MATRIX.read_text(encoding='utf8'))
        self.assertEqual(matrix['unknown_dispatch']['no_alloc'], 'not guaranteed')
        self.assertFalse(matrix['unknown_dispatch']['gap'])

        cancel = matrix['real_cancel_dyn']
        self.assertEqual(cancel['expected_target'], '1 drop')
        self.assertEqual(cancel['observed_current'], '0 drops')
        self.assertIs(cancel['gap'], True)
        self.assertEqual(cancel['status'], 'known_gap')

        closure = matrix['closure_in_dyn']
        self.assertIs(closure['gap'], True)
        self.assertEqual(closure['status'], 'known_gap')
        self.assertTrue(closure['same_closure']['body_allocations'].startswith('neither'))

        for case in ('partial_construction', 'replacement_release'):
            with self.subTest(case=case):
                self.assertIs(matrix[case]['gap'], True)
                self.assertEqual(matrix[case]['status'], 'known_gap')

        lease = matrix['rfc0010_r3']['valid_lease_retention']
        self.assertIs(lease['verified'], True)
        self.assertFalse(lease['gap'])

        for slot in ('suspend_frame_slot', 'dyn_payload', 'boxed_storage'):
            with self.subTest(slot=slot):
                self.assertIs(matrix['rfc0010_r3']['responsibilities'][slot]['gap'], True)
                self.assertEqual(matrix['rfc0010_r3']['responsibilities'][slot]['status'], 'known_gap')

    def test_readme_declares_gaps(self):
        text = (ROOT / 'tools/baselines/dyn-frame-liveness/README.md').read_text(encoding='utf8')
        for needle in ('`0 drops` (`0 != 1`)', 'never asserts that the target guarantee holds',
                       '`known_gap`'):
            self.assertIn(needle, text)

    # ---- source construction helpers --------------------------------------

    def _cancel_source(self):
        source = (ROOT / 'tests/v051_carriers/cancel.kova').read_text(encoding='utf8')
        provider = (FIXTURES / 'provider.kova').read_text(encoding='utf8').replace('package provider', '')
        source = source.replace('package carriers.cancel', 'package client\n' + provider)
        callback = '''struct Callback { job: dyn Job }
impl Callback {
    @io
    @no_suspend
    fn invoke(move self) -> i64 { return self.job.run() }
}
'''
        source = source.replace('fn parked(reactor', callback + '\nfn parked(reactor')
        source = source.replace('    let result = unsafe', '''    let erased = make(n)
    let callback = Callback { job: move erased }
    defer { let _ = callback.invoke() }
    let result = unsafe''')
        return source

    def _closure_script(self):
        # Same closure body contract at inline-eligible and boxed-eligible
        # environment sizes; both are erased into the same dyn payload shape.
        return '''package closure_baseline

pub trait Job { @io fn run(self) -> i64 }
@unique
struct Ticket { id: i64 }
impl Drop for Ticket { @io fn drop(move self) { println(f"drop ticket {self.id}") } }
struct Env { cb: fn() -> i64 }
impl Job for Env { @io fn run(self) -> i64 { return self.cb() } }

@io
fn make_inline(id: i64) -> dyn Job {
    let t = Ticket { id: id }
    let f = move || -> i64 { println("body-inline"); return t.id }
    return Env { cb: move f }
}

@io
fn make_boxed(id: i64) -> dyn Job {
    let t = Ticket { id: id }
    let mut big = [0 as i64; 32]
    big[0] = 0
    let f = move || -> i64 { println("body-boxed"); return t.id + big[0] }
    return Env { cb: move f }
}

@io
fn replace(id: i64) -> i64 {
    let mut slot = make_inline(id)
    println("old live")
    slot = make_boxed(id + 1)
    println("replaced")
    return slot.run()
}

fn main() -> i64 {
    let inline = make_inline(41)
    let r1 = inline.run()
    println("after inline")
    let boxed = make_boxed(42)
    let r2 = boxed.run()
    println("after boxed")
    let r3 = replace(40)
    println("after replace")
    println("drained")
    return r1 + r2 + r3 - 124
}
'''


if __name__ == '__main__':
    unittest.main()
