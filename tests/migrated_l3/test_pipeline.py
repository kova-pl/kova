"""Black-box migration of tests/test_pipeline.cpp.

The original suite mixes public CLI contracts with in-process compiler API
checks.  This migration keeps the public contracts on the existing ``kova``
entry point and records the API-only checks in ``ObservabilityGapsTests`` so
that missing coverage is explicit rather than silently dropped.

Run with the release compiler after building it:

    python3 -m unittest tests/migrated_l3/test_pipeline.py

Set ``KOVA`` to a compiler path to override the preset build-tree lookup.
"""
from __future__ import annotations
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .compiler_sidecar import stage_distribution_compiler
else:
    from compiler_sidecar import stage_distribution_compiler

ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / 'build' / 'macos-arm64-release'
SUFFIX = '.exe' if sys.platform == 'win32' else ''
COMPILER: Path | None = None

def compiler() -> Path:
    global COMPILER
    if COMPILER is not None:
        return COMPILER
    configured = os.environ.get('KOVA')
    candidates = [Path(configured)] if configured else []
    candidates.extend([BUILD / f'kova{SUFFIX}', BUILD / 'stage1-bin' / f'kova{SUFFIX}'])
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            COMPILER = candidate.resolve()
            return COMPILER
    raise AssertionError(f'missing built compiler; run cmake --preset macos-arm64-release and cmake --build --preset macos-arm64-release first ({BUILD})')

def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', newline='\n')
    return path

def read(path: Path) -> str:
    return path.read_text(encoding='utf-8')

class Case(unittest.TestCase):

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix='keel-pipeline-py-')
        self.work = Path(self.tmp.name)
        self.source_dir = self.work
        self.executable = compiler()
        self.env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'HOME': str(self.work / 'home'), 'XDG_CACHE_HOME': str(self.work / 'home' / '.cache')}
        Path(self.env['HOME']).mkdir()
        Path(self.env['XDG_CACHE_HOME']).mkdir(parents=True)

    def use_bundled_sources(self):
        distribution = self.work / 'distribution'
        build = self.executable.parent
        if not (build / 'libkeel_rt.a').is_file():
            build = build.parent
        runtime = build / 'libkeel_rt.a'
        if runtime.is_file():
            self.env.setdefault('KEEL_RT_LIB', str(runtime))
        self.executable = stage_distribution_compiler(self.executable, distribution)
        self.source_dir = distribution / 'std'
        for tree in ('std', 'core', 'runtime'):
            shutil.copytree(ROOT / tree, distribution / tree)
        self.env.update(KEEL_INSTALLED_ROOT=str(distribution), KEEL_STD_DIR=str(self.source_dir),
                        KOVA_STD_DIR=str(self.source_dir))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def invoke(self, args, cwd=None, env=None, timeout=180):
        result = subprocess.run([str(self.executable), *(str(item) for item in args)], cwd=cwd or self.work, env=env or self.env, text=True, capture_output=True, timeout=timeout)
        return result

    def ok(self, args, cwd=None, env=None):
        result = self.invoke(args, cwd, env)
        self.assertEqual(result.returncode, 0, f'{result.stdout}{result.stderr}')
        return result

    def diagnostics(self, path: Path) -> tuple[subprocess.CompletedProcess, dict]:
        result = self.invoke(['check', path, '--format=json'])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout.strip().count('\n'), 0, result.stdout)
        return (result, json.loads(result.stdout))

    def diagnostic_codes(self, path: Path) -> set[str]:
        _, report = self.diagnostics(path)
        return {item['code'] for item in report['diagnostics']}

    def source(self, name: str, text: str) -> Path:
        return write(self.source_dir / name, text)

    def mkdir(self, name: str) -> Path:
        path = self.work / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def project(self, name: str, main: str | None=None) -> Path:
        root = self.work / name
        self.ok(['init', root, '--bin'])
        if main is not None:
            write(root / 'src' / 'main.kova', main)
        return root

    def build_and_run(self, path: Path, args=(), env=None, cwd=None):
        binary = self.work / f'{path.stem}{SUFFIX}'
        objects = self.work / f"{path.stem}-{path.suffix.lstrip('.') or 'src'}.o"
        kir = self.work / f'{path.stem}.kir'
        result = self.ok(['build', path, '-o', binary, f'--keep-obj={objects}', f'--emit-kir={kir}'], env=env, cwd=cwd)
        self.assertIsFile(binary)
        self.assertIsFile(objects)
        self.assertIsFile(kir)
        self.assertIn('KIR', read(kir))
        run = subprocess.run([str(binary), *(str(item) for item in args)], cwd=cwd or self.work, env=env or self.env, input='', encoding='utf-8', capture_output=True, timeout=120)
        return (run, result)

    def emit_llvm(self, path: Path, level: int | None=None, env=None) -> str:
        args = ['check', path, '--emit-llvm']
        if level is not None:
            args.append(f'-O{level}')
        return self.ok(args, env=env).stdout

    def bmeta(self, path: Path) -> dict:
        result = self.ok(['check', path, '--emit-bmeta'])
        return json.loads(result.stdout)

    def sema_json(self, path: Path) -> dict:
        result = self.ok(['check', path, '--emit-sema-json'])
        return json.loads(result.stdout)

    def assertIsFile(self, path: Path) -> None:
        self.assertTrue(path.is_file(), f'missing artifact {path}')

class PhaseEvidenceTests(Case):

    def test_valid_pipeline_emits_parse_ir_llvm_kir_object_and_executable(self) -> None:
        source = self.source('hello.kova', 'fn main() -> i64 { println("Hello, World!"); return 0 }\n')
        syntax = self.ok(['check', source, '--syntax-only'])
        self.assertEqual(syntax.stdout, '')
        typed = self.invoke(['check', source, '--format=json'])
        self.assertEqual(typed.returncode, 0, f'{typed.stdout}{typed.stderr}')
        self.assertEqual(json.loads(typed.stdout)['error_count'], 0)
        ir = self.ok(['check', source, '--dump-ir'])
        self.assertIn('fn main() -> i64', ir.stdout)
        llvm = self.ok(['check', source, '--emit-llvm'])
        self.assertTrue(llvm.stdout.startswith('; ModuleID = '), llvm.stdout[:120])
        self.assertIn('define ', llvm.stdout)
        run, build = self.build_and_run(source)
        self.assertEqual((run.returncode, run.stdout), (0, 'Hello, World!\n'))
        self.assertEqual(build.stderr, '')

    def test_example_programs_compile_link_and_run(self) -> None:
        expected = {'hello.kova': {'stdout': 'Hello, World!\n', 'contains': ()}, 'order_demo.kova': {'stdout': None, 'contains': ('VIP total: 130', '[defer] 1. flush audit log\n[defer] 2. release request arena')}, 'full_features_demo.kova': {'stdout': None, 'contains': ('order total with context: 112', 'matched OrderErr.NotFound payload: 404')}}
        for name, assertion in expected.items():
            run, _ = self.build_and_run(ROOT / 'examples' / name)
            self.assertEqual(run.returncode, 0, f'{name}: {run.stderr}')
            if assertion['stdout'] is not None:
                self.assertEqual(run.stdout, assertion['stdout'])
            for text in assertion['contains']:
                self.assertIn(text, run.stdout, name)
        main = ROOT / 'examples' / 'multifile_app' / 'main.kova'
        run, _ = self.build_and_run(main)
        self.assertEqual(run.returncode, 0, run.stderr)
        for text in ('tenant: acme', 'heap order + tenant: 227', '=== Multi-File Demo Passed ==='):
            self.assertIn(text, run.stdout)

    def test_parse_failure_stops_before_sema_and_leaves_no_artifacts(self) -> None:
        source = self.source('parse.kova', 'fn broken(\n')
        binary = self.work / 'parse-bin'
        objects = self.work / 'parse.o'
        kir = self.work / 'parse.kir'
        result = self.invoke(['build', source, '-o', binary, f'--keep-obj={objects}', f'--emit-kir={kir}'])
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, 'parse\\.kova:2:1: error\\[E0101\\]')
        self.assertFalse(binary.exists())
        self.assertFalse(objects.exists())
        self.assertFalse(kir.exists())

    def test_sema_failure_stops_after_parse_and_leaves_no_artifacts(self) -> None:
        source = self.source('type.kova', 'fn main() -> i64 { return true }\n')
        syntax = self.ok(['check', source, '--syntax-only'])
        self.assertEqual(syntax.stdout, '')
        run, report = self.diagnostics(source)
        self.assertEqual(report['error_count'], 1)
        diagnostic = report['diagnostics'][0]
        self.assertEqual(diagnostic['code'], 'E0202')
        self.assertEqual((diagnostic['file'], diagnostic['line'], diagnostic['col']), ('type.kova', 1, 27))
        self.assertIn('expected i64, found bool', diagnostic['message'])
        binary = self.work / 'type-bin'
        result = self.invoke(['build', source, '-o', binary])
        self.assertEqual(result.returncode, 1)
        self.assertIn('error[E0202]', result.stderr)
        self.assertFalse(binary.exists())

    def test_check_does_not_step_into_codegen(self) -> None:
        source = self.source('typed.kova', 'fn main() -> i64 { return 42 }\n')
        for args in (['check', source, '--syntax-only'], ['check', source]):
            result = self.ok(args)
            self.assertEqual(result.stdout, '')
        llvm = self.ok(['check', source, '--emit-llvm']).stdout
        self.assertIn('define ', llvm)

    def test_project_default_dag_builds_and_ejects(self) -> None:
        root = self.project('hello_pkg')
        self.assertEqual(
            read(root / 'src' / 'main.kova'),
            'package hello_pkg\n\nfn main() {\n    println("Hello from hello_pkg!")\n}\n',
        )
        manifest = read(root / 'mod.kova')
        self.assertIn('name: "hello_pkg"', manifest)
        self.assertIn('fingerprint:', manifest)
        self.ok(['build', root, '--eject-build'])
        ejected = read(root / 'build.kova')
        self.assertIn('b.add_exe', ejected)
        run = self.ok(['run', root])
        self.assertEqual(run.stdout, 'Hello from hello_pkg!\n')
        self.assertEqual(run.returncode, 0)

class FormatterCliTests(Case):

    def test_formatter_exit_codes_and_non_writing_failures(self) -> None:
        source = self.source('source.kova', 'fn sample()->i64{1}')
        original = read(source)
        check = self.invoke(['fmt', '--check', source])
        self.assertEqual(check.returncode, 1)
        self.assertEqual(read(source), original)
        self.ok(['fmt', source])
        self.assertNotEqual(read(source), original)
        self.ok(['fmt', '--check', source])
        broken = self.source('broken.kova', 'fn broken(')
        result = self.invoke(['fmt', broken])
        self.assertEqual(result.returncode, 2)
        self.assertEqual(read(broken), 'fn broken(')
        self.assertEqual(self.invoke(['fmt', '--check', str(source) + '.missing']).returncode, 2)

class FailureLocationTests(Case):

    def test_sema_fixture_diagnostics_preserve_codes_and_locations(self) -> None:
        for fixture, codes in {'unhandled_result': {'E0203', 'E0711'}, 'move_and_pure': {'E0208', 'E0209'}}.items():
            path = ROOT / 'tests' / 'fail' / f'{fixture}.kova'
            self.assertEqual(self.diagnostic_codes(path), codes)
        fixture = self.source('ptr.kova', 'fn load(address: i64) -> i64 { return ptr_load[i64](address, 0) }\nfn store(address: i64, value: i64) { ptr_store[i64](address, 0, value) }\n')
        _, report = self.diagnostics(fixture)
        e0223 = [item for item in report['diagnostics'] if item['code'] == 'E0223']
        self.assertEqual(len(e0223), 2)
        self.assertEqual({item['line'] for item in e0223}, {1, 2})
        safe = self.source('ptr_safe.kova', 'fn load(address: i64) -> i64 { return unsafe { ptr_load[i64](address, 0) } }\n')
        result = self.invoke(['check', safe, '--format=json'])
        self.assertEqual(result.returncode, 0, f'{result.stdout}{result.stderr}')
        self.assertEqual(json.loads(result.stdout)['error_count'], 0)

    def test_enum_alias_patterns_cover_the_underlying_enum(self) -> None:
        source = self.source('enum_alias_match.kova', 'enum Choice { A, B }\ntype Alias = Choice\nfn choose(c: Choice) -> i64 { return match c { Alias.A => 1, Alias.B => 2 } }\n')
        result = self.invoke(['check', source, '--format=json'])
        self.assertNotEqual(result.returncode, 0)
        codes = {item['code'] for item in json.loads(result.stdout)['targets'][0]['diagnostics']}
        self.assertIn('E0844', codes)

    def test_hardening_fixture_diagnostics_preserve_site_text(self) -> None:
        for fixture, code, sites in (('collection_escape', 'E0905', {'return HashMap'}), ('isolate_alias', 'E0903', {'mutate_ref(c)'}), ('isolate_alias', 'E0911', {'iso(|| -> i64 { n })', 'let f = iso[i64]', 'std.err.isolate[[]i64]'}), ('error_manager_suspend', 'E0912', {'pub fn decide'}), ('index_store', 'E0908', set())):
            path = ROOT / 'tests' / 'stage1_conformance' / f'v1_hardening_s0_{fixture}.kova'
            _, report = self.diagnostics(path)
            items = [item for item in report['diagnostics'] if item['code'] == code]
            self.assertTrue(items, (fixture, code))
            lines = read(path).splitlines()
            found = {lines[item['line'] - 1] for item in items}
            for site in sites:
                self.assertIn(site, '\n'.join(found), (fixture, code, site))

class FixtureExecutionTests(Case):

    def run_fixture(self, stem: str) -> subprocess.CompletedProcess:
        source = ROOT / 'tests' / 'stage1_conformance' / f'{stem}.kova'
        result = self.invoke(['run', source, '--', *()])
        expected = read(source.with_suffix('.stdout'))
        self.assertEqual(result.returncode, 0, f'{source.name}: {result.stderr}')
        self.assertEqual(result.stdout, expected, source.name)
        return result

    def test_cleanup_bounds_and_cancel_exit_fixtures(self) -> None:
        self.run_fixture('v1_p1_s0_cleanup')
        self.run_fixture('v1_p1_s0_bounds')
        negative = ROOT / 'tests' / 'stage1_conformance' / 'v1_p1_s0_neg_bounds.kova'
        self.assertIn('E0913', self.diagnostic_codes(negative))

    def test_isolate_calls_fixture_failure_is_explicit(self) -> None:
        source = ROOT / 'tests' / 'stage1_conformance' / 'v1_hardening_s0_isolate_calls.kova'
        result = self.invoke(['run', source])
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, 'isolate_calls\\.kova:4:4: error\\[E0200\\]')

class ExampleExecutionTests(Case):

    def test_dyn_trait_example_runs_in_debug_and_release(self) -> None:
        source = ROOT / 'examples' / 'dyn_trait_demo.kova'
        for args in ((), ('-O3',)):
            binary = self.work / f'dyn{len(args)}{SUFFIX}'
            self.ok(['build', source, '-o', binary, *args])
            run = subprocess.run([str(binary)], cwd=self.work, env=self.env, text=True, capture_output=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn('dyn Trait vtable dispatch passed!', run.stdout)

    def test_ffi_example_and_rejections(self) -> None:
        source = ROOT / 'examples' / 'ffi_demo.kova'
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('FFI extern "c" + @repr(c) + unsafe passed!', run.stdout)
        outside_unsafe = self.source('ffi_bad.kova', 'extern "C" fn labs(x: i64) -> i64\nfn main() -> i64 { return labs(-5) }\n')
        self.assertIn('E0224', self.diagnostic_codes(outside_unsafe))
        bad_repr = self.source('repr_bad.kova', '@repr(c)\nstruct BadC { x: Option[i64] }\n')
        self.assertIn('E0225', self.diagnostic_codes(bad_repr))

    def test_test_runner_and_virtual_thread_demo(self) -> None:
        result = self.ok(['test', ROOT / 'examples' / 'test_suite_demo.kova'])
        self.assertIn('[PASS] basic arithmetic', result.stdout)
        self.assertIn('[PASS] wrapping overflow safety', result.stdout)
        source = ROOT / 'tests' / 'fixtures' / 'runtime_vthread' / 'vthread_demo.kova'
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, 'isolated: count=200 checksum=20100 spawned=3 completed=3 active=0 migrated=1\nlocal: count=200 checksum=20100 spawned=2 completed=2 active=0\n')

class LlvmContractTests(Case):
    OPTIMIZATION_FIXTURE = 'fn square(n: i64) -> i64 { return n * n }\nfn main() -> i64 { return square(6) + 6 }\n\nextern "C" fn keel_str_byte_len(text: String) -> i64\n\nfn sum_bytes(text: String) -> i64 {\n    let length = unsafe { keel_str_byte_len(text) }\n    let mut sum = 0\n    for i in 0..length { sum += text[i] as i64 }\n    return sum\n}\n'

    def test_optimization_levels_preserve_abi_adapter_and_folding(self) -> None:
        source = self.source('optimization.kova', self.OPTIMIZATION_FIXTURE)
        for level in (0, 2, 3):
            llvm = self.emit_llvm(source, level)
            self.assertIn('keel.abi.fingerprint', llvm)
            self.assertNotIn('call i64 @keel_str_byte_len(', llvm)
            self.assertIn('extractvalue', llvm)
            self.assertEqual('call i64 @keel.foreign.abi.keel_str_byte_len(' in llvm, level == 0, f'O{level} foreign adapter')
            if level == 0:
                self.assertIn('call i64 @keel_fn_square', llvm)
                self.assertIn('llvm.smul.with.overflow', llvm)
            else:
                self.assertNotIn('call i64 @keel_fn_square', llvm)
                self.assertIn('ret i64 42', llvm)

    def test_constant_arrays_pool_immutable_storage_and_run(self) -> None:
        source = self.source('constant_arrays.kova', 'fn read_at(i: i64) -> i64 {\n    let table: [4]i64 = [13, 22, 17, 91]\n    return table[i]\n}\nfn write_at(i: i64, value: i64) -> i64 {\n    let mut table: [4]i64 = [13, 22, 17, 91]\n    table[i] = value\n    return table[0] * 100 + table[1]\n}\nfn main() -> i64 {\n    assert_eq(read_at(1), 22)\n    assert_eq(write_at(1, 11), 1311)\n    assert_eq(write_at(0, 77), 7722)\n    assert_eq(read_at(1), 22)\n    return 0\n}\n')
        debug = self.emit_llvm(source, 0)
        release = self.emit_llvm(source, 3)
        read_debug = self.function_body(debug, 'keel_fn_read_at')
        read_release = self.function_body(release, 'keel_fn_read_at')
        stack = re.search(r'(%[\w.]+) = alloca \[(?:4 x i64|32 x i8)\]', read_debug)
        self.assertIsNotNone(stack, read_debug)
        self.assertIn(
            f'store [4 x i64] [i64 13, i64 22, i64 17, i64 91], ptr {stack[1]}',
            read_debug,
        )
        self.assertIn('private unnamed_addr constant [4 x i64] [i64 13, i64 22, i64 17, i64 91]', release)
        self.assertIn('getelementptr', read_release)
        self.assertIn('@.keel.array', read_release)
        self.assertNotIn('alloca', read_release)
        self.assertNotIn('memcpy', read_release)
        self.assertNotIn('load [4 x i64]', read_release)
        for level in (0, 3):
            binary = self.work / f'constant-arrays-{level}{SUFFIX}'
            self.ok(['build', source, f'-O{level}', '-o', binary])
            run = subprocess.run([str(binary)], cwd=self.work, env=self.env, text=True, capture_output=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)

    @staticmethod
    def function_body(llvm: str, name: str) -> str:
        marker = f'@{name}('
        for match in re.finditer(re.escape(marker), llvm):
            start = llvm.rfind('\n', 0, match.start()) + 1
            if llvm[start:].startswith('define '):
                end = llvm.find('\n}', match.end())
                return llvm[start:end if end >= 0 else len(llvm)]
        return ''

class Stage0CodegenCase(Case):
    def verify_llvm(self, llvm: str) -> str:
        ir = self.source('stage0.ll', llvm)
        result = subprocess.run(
            [os.environ['KEEL_STAGE0_LLVM_AS'], '--disable-output', str(ir)],
            cwd=self.work, env=self.env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return llvm


@unittest.skipUnless(os.environ.get('KEEL_STAGE0_LLVM_AS'), 'requires a legacy Stage-0 build')
class Stage0CguCodegenTests(Stage0CodegenCase):
    def emit_verified_llvm(self, name: str, fixture: str) -> str:
        return self.verify_llvm(self.emit_llvm(self.source(name, fixture), 0))

    def test_modal_reference_llvm(self) -> None:
        from test_cgu_codegen import MODAL_SOURCE

        llvm = self.emit_verified_llvm('modal.kova', MODAL_SOURCE)
        for marker in ('ptr nonnull %a, ptr nonnull %b, ptr nonnull %c, ptr %optional',
                       '!nonnull', 'match.snapshot', 'pattern.enum'):
            self.assertIn(marker, llvm)
        self.assertNotIn('RefCell', llvm)
        self.assertNotIn('keel_chunk_mgr_validate', llvm)

    def test_cleanup_llvm(self) -> None:
        from test_cgu_codegen import CLEANUP_SOURCE

        llvm = self.emit_verified_llvm('cleanup.kova', CLEANUP_SOURCE)
        for marker in ('alloca { ptr, ptr, ptr, i32, i32 }', 'call void @keel_cleanup_push',
                       'call void @keel_cleanup_disarm', 'call zeroext i1 @keel_task_is_canceled',
                       'call void @keel_cleanup_unwind_to', 'nounwind'):
            self.assertIn(marker, llvm)
        self.assertNotIn('landingpad', llvm)
        self.assertNotIn('@malloc(', llvm)


@unittest.skipUnless(os.environ.get('KEEL_STAGE0_PERF_COMPANION'), 'requires a legacy Stage-0 build')
class Stage0LlvmPerfTests(Stage0CodegenCase):
    def setUp(self) -> None:
        super().setUp()
        self.env.update(KEEL_CACHE_DIR=str(self.work / 'cache'),
                        KEEL_GLOBAL_CACHE_DIR=str(self.work / 'global-cache'))

    def build_verified(self, source: Path, output: Path, level: int, *args: str) -> str:
        result = self.ok(['build', source, f'-O{level}', '--emit-llvm', '-o', output, *args])
        return self.verify_llvm(result.stdout)

    def run_program(self, *args: str | Path, timeout: int=120) -> str:
        result = subprocess.run([str(arg) for arg in args], cwd=self.work, env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    def test_inline_select(self) -> None:
        from test_llvm_perf import INLINE_SELECT

        # Stage-0's select recognises the scalar channel layout.
        scalar_channel = """package std.sync

extern "C" fn keel_vthread_chan_create(capacity: i64) -> i64
extern "C" fn keel_vthread_chan_close(channel: i64) -> void
extern "C" fn keel_vthread_slot_create() -> i64
extern "C" fn keel_vthread_slot_value(slot: i64) -> i64
extern "C" fn keel_vthread_slot_destroy(slot: i64) -> void
extern "C" fn keel_sync_chan_send(channel: i64, value: i64) -> i64
extern "C" fn keel_sync_chan_recv(channel: i64, slot: i64) -> i64
extern "C" fn keel_sync_chan_destroy(channel: i64) -> void

pub enum SyncErr { Closed, TimedOut, Canceled, Empty, Other }

pub struct Channel {
    handle: i64,
    owned: bool,
}

impl Channel {
    pub fn create(capacity: i64) -> Channel {
        return Channel { handle: unsafe { keel_vthread_chan_create(capacity) }, owned: true }
    }

    pub fn send(self, value: i64) -> Result[void, SyncErr] {
        if unsafe { keel_sync_chan_send(self.handle, value) } == 1 { return Ok(void) }
        return Err(SyncErr.Closed)
    }

    pub fn recv(self) -> Result[i64, SyncErr] {
        let slot = unsafe { keel_vthread_slot_create() }
        defer { unsafe { keel_vthread_slot_destroy(slot) } }
        if unsafe { keel_sync_chan_recv(self.handle, slot) } == 1 {
            return Ok(unsafe { keel_vthread_slot_value(slot) })
        }
        return Err(SyncErr.Closed)
    }

    pub fn close(self) -> void { unsafe { keel_vthread_chan_close(self.handle) } }
    pub fn destroy(self) -> void { unsafe { keel_sync_chan_destroy(self.handle) } }
}
"""
        source = self.source('select.kova', scalar_channel + INLINE_SELECT.split('\n', 1)[1])
        output = self.work / f'select{SUFFIX}'
        llvm = self.build_verified(source, output, 3)
        self.assertIn('keel_abi_select_wait_inline_ex', llvm)
        self.assertNotIn('keel_abi_select_create', llvm)
        self.assertNotIn('keel_abi_select_set_', llvm)
        self.run_program(output)

    def test_invariant_load_and_context_hoisting(self) -> None:
        from test_llvm_perf import CONTEXT, DYN_CALL

        llvm = self.verify_llvm(self.emit_llvm(self.source('dyn.kova', DYN_CALL), 3))
        self.assertIn('vfn_ptr', llvm)
        self.assertIn('!invariant.load', llvm)
        llvm = self.verify_llvm(self.emit_llvm(self.source('context.kova', CONTEXT), 3))
        self.assertIn('ctx.cached', llvm)

    def test_short_circuit(self) -> None:
        from test_llvm_perf import SHORT_CIRCUIT, function_body

        source = self.source('short-circuit.kova', SHORT_CIRCUIT)
        for level in (0, 3):
            with self.subTest(level=level):
                output = self.work / f'short-circuit-{level}{SUFFIX}'
                llvm = self.build_verified(source, output, level)
                if level == 0:
                    main = function_body(llvm, '@keel_fn_main')
                    for marker in ('phi i1', 'logic.and.rhs', 'keel_trap'):
                        self.assertIn(marker, main)
                self.assertEqual(self.run_program(output), 'bump\nbump\n')

    def test_compact_result_returns(self) -> None:
        from test_llvm_perf import RESULT_RETURNS

        source = self.source('returns.kova', RESULT_RETURNS)
        output = self.work / f'returns{SUFFIX}'
        llvm = self.build_verified(source, output, 3)
        target = re.search(r'^target triple = "([^"-]+)', llvm, re.MULTILINE)
        self.assertIsNotNone(target)
        arch = target[1]
        if arch in ('aarch64', 'arm64') or (arch == 'x86_64' and sys.platform != 'win32'):
            self.assertIn('define { i64, i64 } @keel_fn_result_leaf(', llvm)
            self.assertIn('define { i64, i64 } @keel_fn_result_forward(', llvm)
            self.assertIn('define { i1, i64, %enum.Fault } @keel_fn_result_callback(', llvm)
        self.assertEqual(self.run_program(output), 'leave forward\n' * 4)

    def test_wasm_layout_and_execution(self) -> None:
        from test_llvm_perf import ARRAY_SLICE, CHECK_WASM, KIR_PROBE, PORTABLE, WASM32, WASM64, WASIP2

        source = self.source('portable.kova', PORTABLE)
        wasm32, wasm64, wasip2 = (self.work / f'portable-{label}.wasm' for label in (32, 64, 'p2'))
        for target, output in ((WASM32, wasm32), (WASM64, wasm64), (WASIP2, wasip2)):
            with self.subTest(target=target):
                llvm = self.build_verified(source, output, 2, f'--target={target}')
                self.assertTrue(output.read_bytes().startswith(b'\0asm'))
                if target == WASIP2:
                    self.assertIn('wasm32-unknown-wasip2', llvm)
                else:
                    word = 'i32' if target == WASM32 else 'i64'
                    self.assertIn(f'{word} @word({word}', llvm)
                    self.assertIn(f'{{ ptr, {word} }}', llvm)

        package = self.work / 'portable-layered'
        self.build_verified(source, package, 2, f'--target={WASM32}', '--wasm-chunks=layered')
        chunk, = package.glob('entry.*.wasm')
        self.assertIn(b'dylink.0', chunk.read_bytes())

        node = shutil.which('node')
        if node is None:
            print('SKIP live WebAssembly execution (node unavailable)')
            return
        # The array-subrange test starts from handwritten KIR and uses the same
        # backend ABI as the Stage-1 performance suite.
        probe_source = self.source('kir-probe.kova', KIR_PROBE)
        probe = self.work / f'kir-probe{SUFFIX}'
        self.run_program(os.environ['KEEL_STAGE0_PERF_COMPANION'], 'build', probe_source, '-O3',
                         '--self-link', '-o', probe, timeout=300)
        kir = self.source('slice.kir', ARRAY_SLICE)
        slice_wasm = self.work / 'slice.wasm'
        self.run_program(probe, 'wasm', kir, '2', slice_wasm, WASM32)
        script = self.source('check-wasm.cjs', CHECK_WASM)
        self.run_program(node, script, wasm32, wasm64, chunk, slice_wasm, timeout=30)

class ProgramExecutionTests(Case):

    def test_explicit_aggregate_layout_runs(self) -> None:
        source = self.source('layout.kova', '@repr(.packed)\nstruct Packed { left: u8, right: i64 }\n@repr(align: 32)\nstruct Aligned { body: Packed }\nstruct Envelope { flag: u8, body: Aligned }\nstruct Fields { first: u8,\n    @repr(align: 16)\n    second: u8,\n    third: u8 }\n@repr(.transparent)\nstruct Wrap { value: i64 }\nfn main() -> i64 {\n    assert_eq(sizeof[Packed](), 9)\n    assert_eq(sizeof[Aligned](), 32)\n    assert_eq(sizeof[Envelope](), 64)\n    assert_eq(sizeof[Fields](), 32)\n    assert_eq(sizeof[Wrap](), 8)\n    let x = Packed { left: 4, right: 123 }\n    let y = new Packed { ..x }\n    assert_eq(y.right, 123)\n    let Fields { first, second, third } = Fields { first: 1, second: 2, third: 3 }\n    assert_eq((first as i64) + (second as i64) + (third as i64), 6)\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual((run.returncode, run.stdout), (0, ''))

    def test_tail_call_expression_cleanup_order(self) -> None:
        self.use_bundled_sources()
        source = self.source('tail.kova', 'fn finish(n: i64) -> i64 { println("tail"); return n }\nfn relay(n: i64) -> i64 {\n    let value = if @likely(n == 0) { defer println("cleanup"); n + 1 } else { n }\n    @must_tail return finish(value)\n}\nfn main() -> i64 {\n    assert_eq(relay(0), 1)\n    assert_eq(relay(2), 2)\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, 'cleanup\ntail\ntail\n')
    TEMPLATE = 'fn once(x: i64, counter: []mut i64) -> i64 {\n    counter[0] += 1\n    print_i64(x)\n    return x\n}\nfn main() -> i64 {\n    let counter: []mut i64 = [0]\n    let values = f"{{{once(1, counter)}{once(2, counter):X}}} {1.25:.1f} {-0.0} {"a\\"b":?} {\'界\'}"\n    println(values)\n    println(f"{0.0 / 0.0} {1.0 / 0.0}")\n    assert_eq(counter[0], 2)\n    let input = "a\'; b"\n    let query = sql"SELECT x FROM t WHERE name = {input} AND id = {42}"\n    println(query.sql)\n    assert_eq(query.params.len(), 2)\n    match query.params[0] {\n        SqlParam.Text(value) => { println(value) },\n        _ => { return 1 },\n    };\n    let cmdline = cmd"git -C {input} status"\n    println(cmdline.program)\n    assert_eq(cmdline.argv.len(), 3)\n    println(cmdline.argv[1])\n    log"event={once(9, counter)} {once(8, counter)}"\n    println(f"calls={counter[0]}")\n    return 0\n}\n'

    def test_tagged_template_rendering_and_log_hole_counts(self) -> None:
        source = self.source('templates.kova', self.TEMPLATE)
        disabled, _ = self.build_and_run(source)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertIn('{12} 1.2 -0.0 "a\\"b" 界', disabled.stdout)
        self.assertIn('SELECT x FROM t WHERE name = $1 AND id = $2', disabled.stdout)
        self.assertIn("a'; b\ngit\na'; b", disabled.stdout)
        self.assertIn('nan inf', disabled.stdout)
        self.assertTrue(disabled.stdout.endswith('calls=2\n'), disabled.stdout)
        self.assertNotIn('event=', disabled.stdout)
        enabled_env = {**self.env, 'KEEL_LOG': '1'}
        enabled, _ = self.build_and_run(source, env=enabled_env)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertTrue(enabled.stdout.endswith('9\n8\nevent=9 8\ncalls=4\n'), enabled.stdout)
        for name, program, code in (('display', 'struct Value {} fn f(v: Value) { let s = f"{v}" }', 'E0833'), ('alloc', '@no_alloc\nfn f() { let s = f"text" }', 'E0834'), ('sql-comment', 'fn f() { let x = sql"SELECT 1 -- {42}" }', 'E0835'), ('sql-empty', 'fn f() { let x = sql" " }', 'E0835'), ('cmd', 'fn f() { let x = cmd"{42}" }', 'E0836')):
            path = self.source(f'template-{name}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), name)

    def test_structural_patterns_execute_and_diagnose(self) -> None:
        source = self.source('patterns.kova', 'struct Point { x: i64, y: i64 }\nenum Shape { Left(i64), Right(i64) }\n@unique\nstruct Ticket { value: i64 }\nimpl Ticket { fn destroy(self) {} }\nstruct Holder { ticket: Ticket }\n@no_suspend\nfn no() -> bool { return false }\nfn packet(data: []u8) -> i64 {\n    return match data {\n        [magic: 4, ver, len: 2, ..rest] =>\n            (magic[0] as i64) + (ver as i64) + (len[1] as i64) + rest.len(),\n        [] => 0,\n        [head, .., last] => (head as i64) + (last as i64),\n        [_] => 1,\n    }\n}\nfn main() -> i64 {\n    let p = Point { x: 5, y: 6 }\n    let Point { x: a, y } = p\n    assert_eq(a + y, 11)\n    let value = match Shape.Right(7) {\n        Shape.Left(n) | Shape.Right(n) => n,\n    };\n    assert_eq(value, 7)\n    let candidate = Holder { ticket: Ticket { value: 43 } }\n    let guarded = match candidate {\n        Holder { ticket: move first } if no() => { first.destroy(); 0 },\n        Holder { ticket: move next } => { let n = next.value; next.destroy(); n },\n    };\n    assert_eq(guarded, 43)\n    let data: []u8 = [1, 2, 3, 4, 5, 6, 7, 8]\n    assert_eq(packet(data), 14)\n    if let [first, .., last] = "AZ" {\n        assert_eq((first as i64) + (last as i64), 155)\n    } else { return 1 }\n    let suffix = match "abcdef" {\n        [left: 2, ..middle, end: 2] => left + middle + end,\n        _ => "missing",\n    };\n    println(suffix)\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, 'abcdef\n')
        cases = (('or-arity', 'E0840', 'enum E { A(i64), B(i64) } fn f(x: E) { match x { .A(a) | .B(b) => {}, _ => {} } }'), ('or-types', 'E0840', 'enum E { A(i64), B(bool) } fn f(x: E) { match x { .A(a) | .B(a) => {}, _ => {} } }'), ('or-move', 'E0840', 'enum E { A(i64), B(i64) } fn f(x: E) { match x { .A(move a) | .B(a) => {}, _ => {} } }'), ('struct-unknown', 'E0841', 'struct S { n: i64 } fn f(x: S) { match x { S { unknown, .. } => {} } }'), ('struct-missing', 'E0841', 'struct S { n: i64, b: i64 } fn f(x: S) { match x { S { n } => {} } }'), ('slice-rest', 'E0842', 'fn f(x: String) { match x { [..a, ..b] => {}, _ => {} } }'), ('byte-width-string', 'E0843', 'fn f(x: String) { match x { [head: 0, ..] => {}, _ => {} } }'), ('byte-width-slice', 'E0843', 'fn f(x: []i64) { match x { [head: 2, ..] => {}, _ => {} } }'), ('literal-type', 'E0844', 'fn f(x: bool) { match x { 0 => {}, _ => {} } }'), ('guard-move', 'E0845', 'fn f(x: bool) { match x { b if move b => {}, _ => {} } }'), ('guard-mutation', 'E0845', 'fn f(x: bool) { match x { mut b if { b = false; b } => {}, _ => {} } }'), ('guard-call', 'E0845', 'fn slow() -> bool { return true } fn f(x: bool) { match x { _ if slow() => {}, _ => {} } }'), ('exhaustive-bool', 'E0846', 'fn f(x: bool) { match x { true => {}, false if true => {} } }'), ('exhaustive-string', 'E0846', 'fn f(x: String) { match x { [_, ..] => {} } }'), ('unreachable-catchall', 'E0847', 'fn f(x: bool) { match x { _ => {}, true if true => {} } }'), ('unreachable-or', 'E0847', 'fn f(x: bool) { match x { false | true => {}, _ => {} } }'), ('unreachable-union', 'E0847', 'enum A { First } enum B { Second } fn f(x: A | B) { match x { A.First => {}, B.Second => {}, _ => {} } }'))
        expected_messages = {'exhaustive-bool': 'missing witness: false', 'exhaustive-string': 'missing witness: []'}
        for name, code, program in cases:
            path = self.source(f'pattern-{name}.kova', program + '\n')
            _, report = self.diagnostics(path)
            items = [item for item in report['diagnostics'] if item['code'] == code]
            self.assertTrue(items, name)
            if name in expected_messages:
                self.assertIn(expected_messages[name], '\n'.join((item['message'] for item in items)), name)

    def test_const_generic_diagnostics_and_execution(self) -> None:
        cases = (('E0870', 'struct A[const N: f64] { n: i64 }'), ('E0871', 'fn f(x: [2 + 1]i64) {}'), ('E0871', 'struct Bad[const N: usize] { data: [N + 1]i64 }'), ('E0871', 'fn f[const N: usize]() {}; fn g() { f[1 + 2]() }'), ('E0872', 'fn f[const N: usize]() {}; fn g(n: usize) { f[n]() }'), ('E0872', 'const N: bool = true; fn f(x: [N]i64) {}'), ('E0873', 'fn f(x: [-1]i64) {}'), ('E0873', 'fn f(x: [18446744073709551616]i64) {}'), ('E0874', 'fn same[const N: usize](a: [N]i64, b: [N]i64) {}\nfn f(a: [4]i64, b: [5]i64) { same(a, b) }'), ('E0875', 'fn pick[const N: usize](x: i64) -> i64 { x }\nfn id(x: i64) -> i64 { x }\nfn f() { let pick: [1]fn(i64) -> i64 = [id]; let x = pick[0](1) }'))
        for index, (code, program) in enumerate(cases):
            path = self.source(f'const-error-{index}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), program)
        source = self.source('const-generics.kova', 'const FOUR: usize = 4\nstruct FixedBuf[T, const N: usize] { data: [N]T }\nfn head[T, const N: usize](values: [N]T) -> T { return values[0] }\nfn size[const N: usize](x: i64) -> i64 { return builtin.lossy_to[i64](N) + x }\nfn array_size[const N: usize]() -> i64 { return sizeof[[N]i64]() }\nfn increment(x: i64) -> i64 { return x + 1 }\nfn main() -> i64 {\n    let mut a: [4]i64 = [7, 8, 9, 10]\n    a[0] = 42\n    let fixed: FixedBuf[i64, FOUR] = FixedBuf[i64, 4] { data: a }\n    assert_eq(head(fixed.data), 42)\n    assert_eq(head[i64, FOUR]([1, 2, 3, 4]), 1)\n    let table: [1]fn(i64) -> i64 = [increment]\n    let i = 0\n    assert_eq(table[i](41), 42)\n    assert_eq(size[FOUR](38), size[4](38))\n    assert_eq(size[5](37), 42)\n    assert_eq(array_size[4](), 32)\n    assert_eq(array_size[5](), 40)\n    assert_eq(sizeof[FixedBuf[i64, FOUR]](), 32)\n    assert_eq(a.len(), 4)\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_native_select_abi_and_execution(self) -> None:
        for code, program in (('E0850', 'fn f() { select {} }'), ('E0851', 'fn f() { select { recv(true) => void } }'), ('E0852', 'fn f() { select { send(false, true) => void } }'), ('E0853', 'fn f() { select { tick_ns(false) => void } }'), ('E0854', 'fn f() { select { tick_ns(0) => 0, canceled => false } }')):
            path = self.source(f'select-error-{code}-{len(program)}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), program)
        source = self.source('select.kova', 'import std.sync\n\nfn pick(ch: Channel) -> i64 {\n    return select {\n        value = recv(ch) => { value catch error {\n            match error { SyncErr.Closed => 17, _ => 23 }\n        } },\n        tick_ns(0) => 31,\n        canceled => 37,\n    }\n}\n\nfn main() {\n    let ch = Channel.create(1)\n    assert_eq(select { send(ch, 42) => 1, tick_ns(0) => 2 }, 1)\n    assert_eq(pick(ch), 42)\n    ch.close()\n    assert_eq(pick(ch), 17)\n    ch.destroy()\n    assert_eq(select { tick_ns(0) => 1, tick_ns(0) => 2 }, 1)\n}\n')
        llvm = self.emit_llvm(source)
        self.assertTrue(llvm.startswith('; ModuleID = '), llvm[:120])
        for name in ('create', 'set_recv', 'set_send', 'set_tick', 'set_canceled', 'status', 'value', 'destroy'):
            self.assertIn(f'@keel_abi_select_{name}(', llvm, name)
        cursor = re.search(r'call i64 @keel_abi_select_wait_fair\(i64 [^,\n]+, ptr (@[\w.]+)\)', llvm)
        self.assertIsNotNone(cursor, "fair select must pass a persistent cursor")
        self.assertIn(f'{cursor.group(1)} = private global i64 0, align 8', llvm)

    def test_generic_channels_round_trip_scalars_and_aggregates(self) -> None:
        source = self.source('channels.kova', 'import std.sync\n\nstruct Small { first: i32, second: u16 }\nstruct Data { value: i64 }\n\nfn main() {\n    let legacy: Channel = Channel[i64].create(2)\n    defer legacy.destroy()\n    legacy.send(-42) catch { assert_eq(0, 1) }\n    assert_eq(legacy.try_recv() ?? 0, -42)\n\n    let bits = Channel[bool].create(1)\n    defer bits.destroy()\n    bits.send(true) catch { assert_eq(0, 1) }\n    assert_eq(if bits.try_recv() ?? false { 1 } else { 0 }, 1)\n\n    let numbers = Channel[f64].create(1)\n    defer numbers.destroy()\n    numbers.send(-1.5) catch { assert_eq(0, 1) }\n    assert_eq(if (numbers.try_recv() ?? 0.0) == -1.5 { 1 } else { 0 }, 1)\n\n    let small = Channel[Small].create(1)\n    defer small.destroy()\n    small.send(Small { first: -7, second: 49 }) catch { assert_eq(0, 1) }\n    let item = small.try_recv() ?? Small { first: 0, second: 0 }\n    assert_eq((item.first as i64) + (item.second as i64), 42)\n\n    let references = Channel[ref Data].create(1)\n    defer references.destroy()\n    let data = new Data { value: 42 }\n    references.send(data) catch { assert_eq(0, 1) }\n    let received = references.try_recv() ?? data\n    assert_eq(received.value, 42)\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        llvm = self.emit_llvm(source)
        channel_functions = re.findall(
            r'^define [^\n]*Channel[^\n]*\n.*?^}', llvm, re.MULTILINE | re.DOTALL,
        )
        self.assertTrue(channel_functions)
        for function in channel_functions:
            self.assertNotIn('call ptr @malloc(', function)

class EffectAndOwnershipTests(Case):
    RESOURCE = '@unique\nstruct Ticket { n: i64 }\nimpl Ticket { fn destroy(self) {} }\nstruct Pair { ticket: Ticket }\nenum Payload { Has(Ticket), Empty }\n'

    def assert_codes(self, name: str, program: str, *codes: str) -> None:
        path = self.source(name + '.kova', program)
        observed = self.diagnostic_codes(path)
        for code in codes:
            self.assertIn(code, observed, (name, sorted(observed)))

    def test_wave1_effect_diagnostics_and_runtime(self) -> None:
        for index, (code, program) in enumerate((('E0209', 'extern \"C\" fn work()\n@pure\nfn wrapper() { unsafe { work() } }'), ('E0209', '@pure\nfn wrapper() { println("effect") }'), *[('E0209', f'@pure\nfn wrapper() {{ let read = context.{slot} }}') for slot in ('io', 'clock', 'rng', 'fs', 'net')], ('E0219', 'extern \"C\" fn work()\n@no_alloc\nfn f() { unsafe { work() } }'), ('E0219', 'struct S { n: i64 };\n@no_alloc\nfn f() { let r = new S { n: 0 } }'), ('E0219', '@no_alloc\nfn f() { let x = "a" + "b" }'), ('E0220', 'extern \"C\" fn work()\n@no_suspend\nfn f() { unsafe { work() } }'), ('E0220', 'extern "C" fn work();\n@no_suspend\nfn f() { unsafe { work() } }'), ('E0886', 'trait Work { fn work(self) };\n@no_suspend\nfn f(x: dyn Work) { x.work() }'), ('E0220', '@no_suspend\nfn f(work: fn()) { work() }'), ('E0729', 'fn work() {}; fn f() { let cb: @no_suspend fn() = work }'), ('E0729', 'fn work() {}; fn f(cb: @pure fn()) {}; fn outer() { f(work) }'), ('E0729', 'fn work() {}; fn f() -> @no_alloc fn() { return work }'), ('E0729', '@no_alloc\nfn fast() {}\nfn slow() { let allocated = new 42 }\nfn f() { let mut cb: @no_alloc fn() = fast; cb = slow }'))):
            self.assert_codes(f'effect-{index}', program + '\n', code)
        source = self.source('effects.kova', '@pure\n@no_alloc\n@no_suspend\nfn plus(n: i64) -> i64 { return n + 1 }\n@no_suspend\nfn run(callback: @no_suspend fn(i64) -> i64) -> i64 { return callback(41) }\nfn main() -> i64 {\n    let callback: @no_suspend fn(i64) -> i64 = plus\n    let weaker: fn(i64) -> i64 = callback\n    assert_eq(run(plus), 42)\n    assert_eq(callback(2), 3)\n    assert_eq(weaker(10), 11)\n    println("effect contracts")\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, 'effect contracts\n')

    def test_wave1_ownership_diagnostics(self) -> None:
        resource = self.RESOURCE.replace("@unique", '@unique\n@must_use("consume the ticket")')
        cases = (('E0709', resource + 'fn f() { let h = Ticket { n: 1 } }'), ('E0709', resource + 'fn f() {\n    let mut h = Pair { ticket: Ticket { n: 1 } }\n    h = Pair { ticket: Ticket { n: 2 } }\n}'), ('E0713', resource + 'fn f() { let h = Ticket { n: 1 }; let duplicate = h }'), ('E0713', resource + 'fn f() { let h = Payload.Has(Ticket { n: 1 }); let duplicate = h }'), ('E0714', resource + 'fn f() { let h = new Pair { ticket: Ticket { n: 1 } } }'), ('E0715', resource + 'fn f(h: Ticket) { let same = h == h }'), ('E0715', 'struct N { x: f64 }; enum V { N(N) }; fn f(a: V) { let same = a != a }'), ('E0208', resource + 'fn f(flag: bool) {\n    let h = Ticket { n: 1 }\n    if flag { h.destroy() }\n    let code = h.n\n}'), ('E0208', resource + 'fn f(flag: bool) {\n    let h = Ticket { n: 1 }\n    while flag { h.destroy() }\n}'), ('E0208', resource + 'fn f() {\n    let h = Ticket { n: 1 }\n    defer h.destroy()\n    h.destroy()\n}'), ('E0709', resource + 'fn f() {\n    let mut pair = Pair { ticket: Ticket { n: 1 } }\n    pair.ticket = Ticket { n: 2 }\n    pair.ticket.destroy()\n}'), ('E0208', resource + 'fn f() {\n    let pair = Pair { ticket: Ticket { n: 1 } }\n    let ticket = move pair.ticket\n    let n = pair.ticket.n\n    ticket.destroy()\n}'), ('E0713', resource + 'enum GenericPayload[T] { Held(T), Empty }\nfn f() {\n    let original = GenericPayload[Ticket].Held(Ticket { n: 1 })\n    let copy = original\n}'), ('E0715', 'enum Payload[T] { Held(T), Empty }\nfn f(x: Payload[f64]) { let same = x == x }'), ('E0710', 'enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; fn f() { let pending = fail(); let duplicate = pending }'), ('E0710', 'enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; fn drain(r: Result[i64, E]) { let v = r catch e { 0 } }; fn f() { let pending = fail(); drain(pending) }'), ('E0711', 'enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; fn f() { fail(); }'), ('E0711', 'enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; fn f() { let _ = fail() }'), ('E0711', 'enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; fn f() { let pending = fail() }'), ('E0711', 'enum E { Fail }; fn fail() -> Result[i64, E] { return Err(E.Fail) }; fn f(flag: bool) {\n    let pending = fail()\n    if flag { return }\n    let value = pending catch err { 0 }\n}'), ('E0920', '@view\nstruct View { n: i64 }; fn f() -> View { return View { n: 1 } }'), ('E0920', '@view\nstruct View { n: i64 }; fn f() { let v = new View { n: 1 } }'), ('E0920', '@view\nstruct View { n: i64 }; struct Stored { v: Option[View] }'), ('E0920', '@view\nstruct View { n: i64 }; enum Stored { Held(View) }'), ('E0920', '@view\nstruct View { n: i64 }; fn f() -> fn() -> i64 { let v = View { n: 1 }; let cb = || v.n; return cb }'))
        for index, (code, program) in enumerate(cases):
            self.assert_codes(f'ownership-{index}', program + '\n', code)

    def test_wave1_trait_completeness_diagnostics_and_runtime(self) -> None:
        for index, (code, program) in enumerate((('E0721', 'package p\nstruct T {}\ntype Alias = T\ntrait Show { fn show(self) }\nimpl Show for T { fn show(self) {} }\nimpl Show for Alias { fn show(self) {} }'), ('E0722', 'struct T {}; trait Iter { type Item }; impl Iter for T {}'), ('E0723', 'struct T {}; trait Show { fn show(self) }; impl Show for T {}'), ('E0724', 'struct T {}; trait Iter { type Item }; impl Iter for T { type Item = void }'), ('E0724', 'struct T {}\ntrait Mark {}\ntrait Iter { type Item: Mark }\nimpl Iter for T { type Item = i64 }'), ('E0724', 'struct T {}\ntrait Show {\n    @no_suspend\n    @pure\n    fn show(self, value: i64) -> i64\n}\nimpl Show for T {\n    @pure\n    fn show(self, value: i64) -> i64 { return value }\n}'), ('E0724', 'struct T {}\ntrait Show { fn show(self, value: bool) -> i64 }\nimpl Show for T { fn show(self, value: i64) -> i64 { return value } }'))):
            self.assert_codes(f'trait-{index}', program + '\n', code)
        source = self.source('traits.kova', 'package wave.traits\nstruct Entry { n: i64 }\ntrait Iterate {\n    type Item\n    @no_suspend\n    fn next(self) -> Self.Item\n    @pure\n    fn offset(self, by: i64) -> i64\n}\nimpl Iterate for Entry {\n    type Item = i64\n    @no_suspend\n    @no_alloc\n    fn next(self) -> Self.Item { return self.n }\n    @pure\n    @no_suspend\n    fn offset(self, by: i64) -> i64 { return self.n + by }\n}\n@pure\nfn abstract(entry: dyn Iterate[Item = i64]) -> i64 { return entry.offset(2) }\nfn main() -> i64 {\n    let entry = Entry { n: 40 }\n    assert_eq(entry.next(), 40)\n    assert_eq(abstract(entry), 42)\n    println("coherent traits")\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, 'coherent traits\n')

    def test_dynamic_trait_diagnostics(self) -> None:
        cases = (('E0880', 'trait Draw { fn draw(self) -> i64 }\nstruct Widget { n: i64 }\nfn f(w: Widget) { let d: dyn Draw = w }'), ('E0880', 'trait Draw { fn draw(self) -> i64 }\nstruct Widget { n: i64 }\nimpl Draw for Widget { fn draw(self) -> i64 { 1 } }\nimpl Draw for Widget { fn draw(self) -> i64 { 2 } }\nfn f(w: Widget) { let d: dyn Draw = w }'), ('E0881', 'trait Base { fn base(self) -> i64 }\ntrait Draw: Base { fn draw(self) -> i64 }\nstruct Widget { n: i64 }\nimpl Draw for Widget { fn draw(self) -> i64 { 1 } }\nfn f(w: Widget) { let d: dyn Draw = w }'), ('E0882', 'trait Iter { type Item; fn next(self) -> Option[Self.Item] }; fn f(x: dyn Iter) {}'), ('E0883', 'trait Iter { type Item; fn next(self) -> Self.Item }\nstruct X { n: i64 }\nimpl Iter for X { type Item = i64; fn next(self) -> i64 { self.n } }\nfn f(x: X) { let d: dyn Iter[Item = String] = x }'))
        for index, (code, program) in enumerate(cases):
            self.assert_codes(f'dyn-{index}', program + '\n', code)
        self.assert_codes('dyn-associated-mismatch', 'trait Iter { type Item; fn next(self) -> Self.Wrong }; fn f(x: dyn Iter[Item = i64]) {}\n', 'E0724')

    def test_spawn_rejects_borrowed_capture_inputs(self) -> None:
        source = self.source('spawn-invalid.kova', 'import std.task\nimport std.mem\nstruct Data { n: i64 }\nstruct ManagerHolder { arena: ArenaMgr }\nfn allocate() -> ref Data { new Data { n: 1 } }\nfn bad(mgr: TaskMgr) {\n    let arena = ArenaMgr.create(65536)\n    let data = new (arena) Data { n: 1 }\n    let holder = new ManagerHolder { arena: arena }\n    match mgr.spawn(move || { print_i64(data.n) }) { .Ok(_) => void, .Err(_) => void }\n    match mgr.spawn(move || { arena.destroy() }) { .Ok(_) => void, .Err(_) => void }\n    match mgr.spawn(move || { holder.arena.destroy() }) { .Ok(_) => void, .Err(_) => void }\n    with (mem: arena) {\n        let message = "request" + " arena"\n        let indirect = allocate()\n        match mgr.spawn(move || { println(message) }) { .Ok(_) => void, .Err(_) => void }\n        match mgr.spawn(move || { print_i64(indirect.n) }) { .Ok(_) => void, .Err(_) => void }\n    }\n    let n = 42\n    match mgr.spawn(|| { print_i64(n) }) { .Ok(_) => void, .Err(_) => void }\n    arena.destroy()\n}\n')
        _, report = self.diagnostics(source)
        counts = {}
        for item in report['diagnostics']:
            counts[item['code']] = counts.get(item['code'], 0) + 1
        # Retired @view declarations are covered by E0920 ownership cases.
        self.assertEqual(counts.get('E0707'), 3)
        self.assertIn('E0202', counts)

class AdditionalContractTests(Case):

    def test_try_in_defer_current_diagnostic(self) -> None:
        source = self.source('try-in-defer.kova', 'enum E { Fail }\nfn fallible() -> Result[i64, E] { return Ok(1) }\nfn test_bad() -> Result[void, E] {\n    defer { let _x = try fallible() }\n    return Ok(void)\n}\n')
        self.assertIn('E0205', self.diagnostic_codes(source))

    def test_placement_and_context_diagnostic_matrix(self) -> None:
        for index, (code, program) in enumerate((('E0730', 'fn f() { with (io: 1) {} }'), ('E0733', 'const ID: Key[i64] = Key[i64] {}'), ('E0732', 'fn f() { with (budget: 0, budget: 1) {} }'), ('E0733', 'fn f() { let id = 1; let x = context.get(id) }'), ('E0733', 'fn f() { let id = 1; with (id: 1) {} }'))):
            path = self.source(f'placement-{index}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), program)

    def test_callback_effect_diagnostics(self) -> None:
        cases = (
            ('E0920', '@effects_of(f)\nfn run(f: fn()) { f() }'),
            ('E0729', '@no_alloc\nfn run(f: @no_alloc fn()) { f() }\n'
             'fn allocate() { let value = new 42 }\nfn call() { run(allocate) }'),
            ('E0729', 'extern "C" fn work()\n@no_suspend\n'
             'fn run(f: @no_suspend fn()) { f() }\nfn call() { run(work) }'),
            ('E0209', '@pure\nfn run(f: @pure fn()) { println("independent"); f() }'),
            ('E0209', '@pure\nfn run(f: fn()) { f() }'),
        )
        for index, (code, program) in enumerate(cases):
            with self.subTest(code=code, program=program):
                path = self.source(f'callback-effect-{index}.kova', program + '\n')
                self.assertIn(code, self.diagnostic_codes(path), program)

    def test_dynamic_trait_runtime_contract(self) -> None:
        source = self.source('dynamic-traits.kova', 'trait Stable { fn marker(self) -> i64 }\ntrait Counter: Stable {\n    type Item\n    @no_suspend\n    @no_alloc\n    fn current(self) -> Self.Item\n    fn step(mut self, by: Item) -> Self.Item\n}\nstruct IntCounter { n: i64 }\nimpl Stable for IntCounter { fn marker(self) -> i64 { 7 } }\nimpl Counter for IntCounter {\n    type Item = i64\n    @no_suspend\n    @no_alloc\n    fn current(self) -> i64 { self.n }\n    fn step(mut self, by: i64) -> i64 { self.n += by; self.n }\n}\n@no_suspend\n@no_alloc\nfn read(d: dyn Counter[Item = i64]) -> i64 { d.current() }\nfn boxed() -> dyn Counter[Item = i64] { return IntCounter { n: 37 } }\nfn main() {\n    assert_eq(sizeof[dyn Counter[Item = i64]](), 16)\n    assert_eq(sizeof[Option[dyn Counter[Item = i64]]](), 16)\n    let mut d = boxed()\n    assert_eq(d.step(5), 42)\n    assert_eq(read(d), 42)\n    let present: Option[dyn Counter[Item = i64]] = Some(IntCounter { n: 42 })\n    assert_eq(match present { Some(value) => read(value), None => 0 }, 42)\n    let missing: Option[dyn Counter[Item = i64]] = None\n    assert_eq(match missing { Some(value) => read(value), None => 12 }, 12)\n    let choose = missing ?? d\n    assert_eq(read(choose), 42)\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual((run.returncode, run.stdout), (0, ''))

    def test_generic_trait_heads_diagnostics_and_runtime(self) -> None:
        for index, (code, program) in enumerate((('E0721', 'package coherence\nstruct Pair[A, B] {}\ntrait Check {}\nimpl[T] Check for Pair[T, T] {}\nimpl Check for Pair[i64, i64] {}'), ('E0723', 'struct Box[T] {}\ntrait Check { fn check(self) }\nimpl[T] Check for Box[T] {}'))):
            path = self.source(f'generic-trait-{index}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), program)

class AnnotationContractTests(Case):

    def test_comptime_and_annotation_diagnostics(self) -> None:
        cases = (
            ('E0920', '@preview("simd_v1")\nfn preview_fn() -> void {}'),
            ('E0800', '@unknown_magic\nfn bad_anno() -> void {}'),
            ('E0920', '@inline\nstruct S {}'),
            ('E0801', '@unique\nfn f() {}'),
            ('E0920', '@cold\n@hot\nfn f() {}'),
            ('E0803', '@annotation(targets: [.fn])\nstruct Tag { count: i64 }\n@Tag(count: false)\nfn f() {}'),
            ('E0804', '@annotation(targets: [.fn])\n@unique\nstruct Tag {}'),
            ('E0805', '@allow(must_use, reason: " ")\nfn f() {}'),
            ('E0920', '@forbid(must_use)\nfn f() { @allow(must_use, reason: "why") return }'),
            ('E0807', '@deny(E0711)\nfn f() {}'),
            ('E0920', '@forbid(unknown)\nfn f() {}'),
            ('E0815', '@repr(.u8)\nstruct S {}'),
            ('E0920', '@align(3)\nstruct S {}'),
            ('E0817', '@export(abi: .cpp)\nfn f() {}'),
            ('E0827', '@derive(Unregistered)\nstruct S {}'),
            ('E0810', 'const A = comptime B; const B = comptime A;'),
            ('E0811', 'fn f() { let value = comptime println(1) }'),
            ('E0814', 'comptime fn parse(s: String) -> Result[i64, String] { return Err(s) }\nconst BAD = comptime parse("invalid input");'),
            ('E0813', 'const OVERFLOW = comptime (-9223372036854775808 / -1);'),
            ('E0812', 'comptime fn inf_loop() -> i64 { while true {} return 0 }\nconst X = comptime inf_loop();'),
        )
        for index, (code, program) in enumerate(cases):
            path = self.source(f'annot-{index}.kova', program + '\n')
            _, report = self.diagnostics(path)
            codes = {item['code'] for item in report['diagnostics']}
            self.assertIn(code, codes, program)
            if code == 'E0814':
                self.assertIn('invalid input', '\n'.join((item['message'] for item in report['diagnostics'])))

    def test_codegen_annotation_directives_and_rejections(self) -> None:
        self.use_bundled_sources()
        source = self.source('attributes.kova', '@repr(.packed)\nstruct Packed { byte: u8, number: i64 }\n@repr(align: 32)\nstruct Aligned { number: i64 }\n@repr(.u8)\nenum Tiny { First, Second }\n@repr(.c)\nstruct CPoint { x: i64, y: i64 }\n@repr(.c)\nstruct CFloat { x: f64, y: f64 }\n@export("point_roundtrip")\nfn point(p: CPoint) -> CPoint { return p }\n@export("float_roundtrip")\nfn float_point(p: CFloat) -> CFloat { return p }\n@export("positional_export")\nfn positional(value: i64) -> i64 { return value }\n@export("named_export")\nfn named(value: i64) -> i64 { return value }\n@export("string_abi_export")\nfn string_abi(value: i64) -> i64 { return value }\n@cold\nfn slow(flag: bool) -> i64 {\n    if @unlikely(flag) { return 1 }\n    return 2\n}\n@hot\n@export("fast_flag")\nfn fast(flag: bool) -> i64 { @must_tail return slow(flag) }\nfn main() -> i64 {\n    let t = Tiny.First\n    if t == Tiny.Second { return 1 }\n    let p = Packed { byte: 0, number: 7 }\n    let a = Aligned { number: p.number }\n    assert_eq(a.number, 7)\n    return 0\n}\n')
        llvm = self.check_llvm(source)
        for directive in ('cold', 'hot', '@fast_flag', 'musttail call', 'branch_weights', 'align 32', 'type <{ i8, i64 }>', '@point_roundtrip', '@float_roundtrip', '@positional_export', '@named_export', '@string_abi_export', '%enum.Tiny = type { i8, [0 x i8] }'):
            self.assertIn(directive, llvm, directive)
        for index, (code, program) in enumerate((('E0815', '@repr(.transparent)\nstruct Pair { a: i64, b: i64 }'), ('E0817', '@export\nfn f(x: Option[i64]) {}'), ('E0818', '@export("same")\nfn f() {}\n@export("same")\nfn g() {}'), ('E0817', '@export("")\nfn f() {}'), ('E0817', '@export("not-valid")\nfn f() {}'), ('E0818', '@export("dup")\nfn f() {}\n@export("dup")\nfn g() {}'), ('E0819', 'fn f() -> i64 { @must_tail return 1 }'), ('E0819', 'fn f() -> i64 { return 1 } fn g() -> i64 { defer f(); @must_tail return f() }'))):
            path = self.source(f'invalid-attribute-{index}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), program)

    def test_annotation_recipe_diagnostics_and_runtime(self) -> None:
        self.use_bundled_sources()
        for index, (code, program) in enumerate((('E0820', 'struct S {\n    @validate(non_empty)\n    x: i64\n}'), ('E0820', 'struct S {\n    @validate(min_len: 8, max_len: 2)\n    x: String\n}'), ('E0891', '@invariant(self.x)\nstruct S { x: i64 }'), ('E0822', 'enum E {\n    @error("bad {0:X}")\n    A(String)\n}'), ('E0822', 'enum E {\n    @error("missing {name}")\n    A(i64)\n}'), ('E0800', '@cli\nstruct C {}'), ('E0800', '@config\nstruct C {}'), ('E0800', 'struct C {\n    @arg\n    field: i64\n}'), ('E0827', '@derive(Cli)\nstruct C {}'), ('E0827', '@derive(copy_from)\nstruct S {}'), ('E0826', '@derive(Debug)\nstruct S { next: ref S }'), ('E0827', '@derive(Unsupported)\nstruct S {}'))):
            path = self.source(f'recipe-{index}.kova', program + '\n')
            self.assertIn(code, self.diagnostic_codes(path), program)
        source = self.source('recipes.kova', '@annotation(targets: [.fn], repeatable: true)\nstruct Audited { count: i64 = 1, description: String }\n@Audited(description: "recipe fixture")\n@Audited(1 + 1, "second")\nfn audited() {}\n@invariant(self.minimum < 0)\nstruct Config {\n    @validate(min: 2, max: 10)\n    minimum: i64,\n    @validate(non_empty, min_len: 3)\n    label: String,\n}\nenum Fault {\n    @error("invalid value {0:X}")\n    Invalid(i64),\n    @error("path {path:?}")\n    Missing { path: String },\n    Other,\n}\nfn main() -> i64 {\n    let invalid = Config { minimum: 1, label: "" }\n    match invalid.validate() {\n        Ok => { return 1 },\n        Err(message) => { print_str(message) },\n    };\n    println(Fault.Invalid(42).error_message())\n    println(Fault.Other.error_message())\n    return 0\n}\n')
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(run.stdout.startswith('minimum violates min\nlabel violates non_empty\nlabel violates min_len\nstruct invariant failed\n'), run.stdout)
        self.assertIn('invalid value 2A\nFault.Other\n', run.stdout)

    def test_annotation_governance_public_diagnostics(self) -> None:
        source = self.source('policy.kova', '@deny(must_use)\npackage policy\n@deprecated(since: "1.0", note: "use the new API", replace_with: "next")\nfn old() {}\n@must_use("read the computed value")\nfn required() -> i64 { return 2 }\n@must_use("handle this aggregate")\nstruct Important { n: i64 }\nfn result() -> Important { return Important { n: 4 } }\nfn warnings() { old(); }\n@allow(deprecated, reason: "migration")\nfn exempt() { old(); }\nfn statement_exempt() { @allow(deprecated, reason: "migration") old(); }\nfn ignored() { required(); }\nfn ignored_type() { result(); }\n@allow(must_use, reason: "legacy caller")\nfn suppressed() { required(); }\n@deny(deprecated)\nfn forbidden() { old(); }\n')
        result = self.invoke(['check', source, '--format=json'])
        self.assertNotEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertEqual(sum((item['code'] == 'E0809' for item in report['diagnostics'])), 3)
        deprecated = [item for item in report['diagnostics'] if item['code'] == 'W0110']
        self.assertEqual(len(deprecated), 1)
        self.assertEqual(deprecated[0]['severity'], 'warning')
        self.assertIn('since 1.0', deprecated[0]['message'])

    def check_llvm(self, path: Path) -> str:
        return self.emit_llvm(path)

class MetadataContractTests(Case):

    def test_wave1_metadata_json_contract(self) -> None:
        source = self.source('wave1-api.kova', 'package api\n@unique\npub struct Ticket { pub id: i64 }\npub struct Box { pub ticket: Ticket }\npub struct Window { pub id: i64 }\npub trait Source {\n    type Item;\n    @no_suspend\n    fn read(self) -> Self.Item\n}\nimpl Source for Box {\n    type Item = i64;\n    @no_suspend\n    fn read(self) -> i64 { return self.ticket.id }\n}\npub const Z: i64 = 2\npub const A: i64 = 1\n@pure\n@no_suspend\npub fn strong(callback: @no_alloc fn(i64) -> i64) -> i64 { return 1 }\npub fn weak() -> i64 { return 2 }\n')
        original = self.bmeta(source)
        commented = self.source('wave1-api-comment.kova', '// comment\n' + read(source))
        self.assertEqual(self.bmeta(source), self.bmeta(commented))
        copy = self.source('wave1-api-copy.kova', read(source))
        self.assertEqual(self.bmeta(source), self.bmeta(copy))
        summary = original['summary']
        self.assertEqual([item['name'] for item in summary['fns']], ['strong', 'weak'])
        strong = summary['fns'][0]
        self.assertEqual(strong['effect_mask'], 5)
        self.assertEqual(strong['params'], ['@no_alloc fn(i64)->i64'])
        trait = summary['traits'][0]
        self.assertEqual(trait['methods'][0]['effect_mask'], 1)
        self.assertEqual(trait['methods'][0]['params'], ['Self'])
        self.assertEqual(summary['impls'][0]['trait'], 'api.Source')
        self.assertEqual(summary['impls'][0]['type'], 'api.Box')
        self.assertEqual(len(summary['structs']), 3)
        self.assertTrue(all((item['owner'] == 'api' for item in summary['structs'])))
        self.assertTrue(next((item for item in summary['structs'] if item['name'] == 'Ticket'))['unique'])
        self.assertFalse(next((item for item in summary['structs'] if item['name'] == 'Window'))['view'])
        self.assertEqual(summary['keys'], [])
        self.assertEqual(
            [(item['name'], item['value']) for item in summary['consts']],
            [('A', '1'), ('Z', '2')],
        )

        consumer = self.source('consumer.kova', 'import api\nfn main() -> i64 { return 0 }\n')
        metadata = self.work / 'api.bmeta'
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                payload = original if wrapped else summary
                write(metadata, json.dumps(payload))
                self.ok(['check', consumer])
                legacy = {**summary, 'keys': [{'name': 'REQUEST_ID', 'type': 'i64'}]}
                payload = {**original, 'summary': legacy} if wrapped else legacy
                write(metadata, json.dumps(payload))
                self.assertEqual(self.diagnostic_codes(consumer), {'E0733'})

    def test_annotation_metadata_and_consumer_defaults(self) -> None:
        source = self.source('producer.kova', 'package producer\n@repr(.c, align: 32)\npub struct Aligned { hidden: u8, pub value: i64 }\n@annotation(targets: [.fn], repeatable: true)\npub struct Marker { name: String, retries: i64 = 3 }\n@deprecated(note: "old API", since: "1.0")\n@must_use("preserve answer")\npub comptime fn answer(n: i64) -> i64 { return n + 2 }\n')
        first = self.bmeta(source)
        second = self.bmeta(source)
        self.assertEqual(first, second)
        self.assertEqual(first['summary']['required_features'], ['target_layout'])
        answer = first['summary']['fns'][0]
        self.assertTrue(answer['comptime'])
        self.assertEqual(answer['must_use'], 'preserve answer')
        self.assertEqual(answer['deprecated'], {'note': 'old API', 'since': '1.0'})
        self.assertNotIn('body', answer)
        self.assertNotIn('comptime_body', answer)
        marker = next((item for item in first['summary']['structs'] if item['name'] == 'Marker'))
        self.assertEqual(marker['annotation_schema']['targets'], ['fn'])
        self.assertTrue(marker['annotation_schema']['repeatable'])
        self.assertEqual(marker['annotation_schema']['fields'][1]['default'], '3')
        write(self.work / 'producer.bmeta', json.dumps(first['summary'], separators=(',', ':')) + '\n')
        consumer = self.source('consumer.kova', 'package consumer\nimport producer\n@Marker(name: "imported")\n@producer.Marker(name: "qualified", retries: 2)\nfn main() -> i64 { return 0 }\n')
        run, _ = self.build_and_run(consumer)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_dynamic_trait_metadata_contract(self) -> None:
        source = self.source('dyn-api.kova', 'package dyn_api\npub trait Parent { fn parent(self) -> bool }\npub trait Reader: Parent {\n    @no_alloc\n    fn size(self) -> i64\n    type Item\n    @no_suspend\n    @no_alloc\n    fn read(mut self, n: i64) -> Option[Self.Item]\n}\npub type View = dyn Reader[Item = i64]\npub fn get(mut source: View) -> Option[i64] { source.read(1) }\n')
        metadata = self.bmeta(source)
        self.assertEqual(metadata, self.bmeta(source))
        aliases = metadata['summary']['aliases']
        self.assertEqual(aliases[0]['target'], 'dyn Reader[Item=i64]')
        traits = metadata['summary']['traits']
        self.assertEqual(traits[1]['name'], 'Reader')
        self.assertEqual(traits[1]['supertraits'], ['Parent'])
        self.assertEqual(traits[1]['associated_types'], [{'name': 'Item', 'decl_index': 0}])
        self.assertEqual([item['name'] for item in traits[1]['methods']], ['read', 'size'])
        read_slot = traits[1]['methods'][0]
        self.assertEqual(read_slot['slot'], 1)
        self.assertEqual(read_slot['ret'], 'Option[Self.Item]')
        self.assertEqual(read_slot['param_mut'], [True, False])
        self.assertEqual(read_slot['effect_mask'], 3)

    def test_sema_json_preserves_public_types_and_references(self) -> None:
        source = self.source('sema-api.kova', 'package api\n@unique\npub struct Ticket { pub id: i64 }\ntrait Show { fn show(self) -> String }\npub enum Fault { Bad(i64), Missing { name: String } }\npub fn f(x: Ticket) -> i64 { return x.id }\n')
        report = self.sema_json(source)
        self.assertEqual(report['schema_version'], 1)
        names = {(item['qualified_name'], item['type']) for item in report['symbols']}
        self.assertIn(('api.Ticket', 'Ticket'), names)
        self.assertIn(('api.Ticket.id', 'i64'), names)
        self.assertIn(('api.Show.show', 'fn(dyn Show) -> String'), names)
        self.assertIn(('api.Fault', 'Fault'), names)
        self.assertIn(('api.f', 'fn(Ticket) -> i64'), names)
        references = {(item['name'], item['target_kind'], item['type']) for item in report['references']}
        self.assertIn(('Ticket', 'struct', 'Ticket'), references)
        self.assertIn(('x', 'local', 'Ticket'), references)
        self.assertIn(('id', 'field', 'i64'), references)
        self.assertEqual(report['diagnostics'], [])
        self.assertEqual(report['inferred_effects'][0]['function'], 'api.f')
        self.assertFalse(report['inferred_effects'][0]['may_allocate'])

class Phase0CliTests(Case):

    def test_option_rejections_and_observability_json(self) -> None:
        source = self.source('case_test.kova', 'extern "C" fn keel_env_get(name: String) -> String\n\n@test("observability environment")\nfn observability_environment() -> void {\n    assert_msg(unsafe { keel_env_get("KEEL_SIM_ENABLED") } == "1", "sim")\n    assert_msg(unsafe { keel_env_get("KEEL_SIM_SEED") } == "18446744073709551615", "seed")\n    assert_msg(unsafe { keel_env_get("KEEL_SIM_SHRINK") } == "1", "shrink")\n    assert_msg(unsafe { keel_env_get("KEEL_TRACK_ALLOC") } == "cold_err", "track")\n    assert_msg(unsafe { keel_env_get("KEEL_SANITIZE_MEM") } == "1", "sanitize")\n    assert_msg(unsafe { keel_env_get("KEEL_SANITIZE_QUARANTINE") } == "1", "quarantine")\n}\n')
        for index, args in enumerate((['build', source, '--release-symbols=full'], ['test', source, '--seed=18446744073709551616'], ['test', source, '--track-alloc='], ['test', source, '--sanitize=quarantine'])):
            result = self.invoke(args)
            self.assertEqual(result.returncode, 2, f'{args}: {result.stderr}')
        result = self.ok(['test', source, '--sim', '--seed=18446744073709551615', '--shrink', '--track-alloc=cold_err', '--sanitize=mem,quarantine', '--json'])
        report = json.loads(result.stdout)
        self.assertEqual(report['schema_version'], 1)
        self.assertEqual(report['data']['exit_code'], 0)
        self.assertIn('[PASS] observability environment', report['data']['output'])

    def test_release_symbols_line_tables_builds_executable(self) -> None:
        source = self.source('symbols.kova', 'fn main() -> i64 { return 0 }\n')
        binary = self.work / f'symbols{SUFFIX}'
        args = ['build', source, '-O3', '--release-symbols=line-tables', '-o', binary]
        if os.name == 'nt':
            result = self.invoke(args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('release line-table sidecars require a Mach-O or ELF executable', result.stderr)
            self.assertFalse(binary.exists())
            return
        self.ok(args)
        self.assertIsFile(binary)
        run = subprocess.run([str(binary)], cwd=self.work, env=self.env, text=True, capture_output=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)

class ObservabilityGapsTests(unittest.TestCase):
    """Public CLI gaps recorded against the original C++ suite.

    ``FUNCTION_GAPS`` records whole groups whose public boundary is insufficient
    (or whose only supported input is a private helper). ``ASSERTION_GAPS``
    records each original assertion site that has no equivalent public
    observation. All other original ``check``/``expect_*`` sites are covered by
    the classes above or by the executable evidence of the same CLI command.
    """
    FUNCTION_GAPS = {'test_phase0_cli': ['kova-bootstrap presence and both-compiler parity', 'debug crash packet repair report internals', 'minimal WASM micro archive member and exit-hook exclusion'], 'test_issue22_build_options_and_links_native': ['TargetTriple field parsing and validate_links_native_unique'], 'test_issue21_step_dag_and_lazypath': ['StepDag prune/schedule order, UpdateSourceFiles guard and cycle internals'], 'test_issue9_dual_track_and_type_metadata': ['in-process checker metadata cross-check between optimized levels'], 'test_tir_last_use_storage_reuse': ['TIR storage-reuse annotation identity'], 'test_issue8_tir_mgr_graph_and_policy': ['in-process manager graph node/edge and policy expression checks'], 'test_issue7_comptime_and_annotations': ['comptime reflection/evaluator internals and lazy unused division'], 'test_annotation_codegen': ['single-module directive identity beyond the public emit-llvm fixture'], 'test_annotation_recipes': ['generated @derive(Debug) method (Stage-1 reports E0201)', 'recipe expansion order and generated declaration identities'], 'test_llvm_constant_arrays': ['in-process array fixture type-check and emitted-function presence'], 'test_wave1_trait_orphan_rule': ['merged multi-package orphan/impl identity checks'], 'test_try_in_defer': ['E0216 try-in-defer; Stage-1 currently diagnoses E0205 for the same source'], 'test_issue4_visibility_and_bmeta': ['private-fn-body/comment bmeta fingerprint equality', 'merged multi-package AST mutation helpers and cross-package E0211/E0212 pair'], 'test_issue3_scalars_and_canonical_error_unions': ['TypePool scalar classifiers, error-union canonicalization and compatibility'], 'test_m1_m2_closure_e2e': ['64-hex semantic_hash_hex (public .bmeta exposes only the 16-hex fingerprint)', 'BmetaReader/comptime meta.builder/static SQL symbols', 'BuildEvalDomain GraphKey and std.net host-escape rejection'], 'test_virtual_thread_ffi': ['legacy_spawn_arena output (shared-cache lock unavailable in this sandbox)'], 'test_minver_resolver_and_v1_v2_coexistence': ['MinVer resolver selection and version-family coexistence internals'], 'test_sparse_registry_lockfile_and_cap_audit': ['sparse registry parser and capability-escalation audit internals'], 'test_context_slot_monomorphic_devirt_release_aot': ['ContextDevirtAnalysis closed-world/direct-target internals'], 'test_context_slot_types_and_override_folding': ['in-process context-slot type and override-fold checks'], 'test_llvm_integer_range_proofs': ['range-proof instruction selection, exact trap-mode assertions and input parity'], 'test_llvm_selected_aggregate_call': ['selected aggregate call LLVM shape'], 'test_llvm_context_loop_hoisting': ['context lookup hoisting LLVM shape'], 'test_target_abi_descriptor': ['TargetAbiDescriptor fingerprint and descriptor fields'], 'test_kir_backend_c_abi': ['public KIR C ABI compile/object preservation and execution'], 'test_capturing_spawn': ['successful spawned-closure output (Stage-1 reports E0203 for its mutable capture)', 'two of the original five E0707 borrowed-capture sites'], 'test_kir_spawn_closure': ['.kir is not accepted as public compiler input'], 'test_generic_channels': ['boxed large/String/reference channel transfers across tasks and cleanup branches'], 'test_kir_channel_slots': ['.kir is not accepted as public compiler input'], 'test_restricted_const_generics': ['one explicit-instantiation case reports E0871+E0872 rather than E0871 alone'], 'test_dynamic_trait_contract': ['Self.Wrong associated-type projection reports E0724 instead of E0883'], 'test_dynamic_trait_metadata': ['import-mutation E0891 witness; public emit-bmeta exposes the valid contract only'], 'test_wave1_metadata': ['legacy/truncated BmetaReader parsing and E0220/E0720/E0721 import diagnostics'], 'test_wave1_trait_completeness': ['merged-package trait coherence internals beyond the public diagnostic matrix'], 'test_wave1_generic_trait_heads': ['nested Box[Option[T]]/Box[Option[i64]] overlap is accepted by Stage-1', 'generic associated-type runtime (`-> T.Value`) is rejected with E0101'], 'test_wave1_value_and_ownership_runtime': ['shared runtime output; Stage-1 rejects its ref allocations (E0908) and moved pair use (E0208)'], 'test_modal_activations': ['isolate_alias E0911 sites not reported by Stage-1', 'collection_escape E0905 sites outer.push(s), map.insert(1, s), cell.set(99)'], 'test_modal_reference_storage': ['E0903/E0916 site matrix and runtime transfer output'], 'test_nested_mutable_projections': ['projected write-back runtime fixture'], 'test_wave1_placement_and_context_errors': ['fixture-driven E0730-E0733 matrix; same codes are checked from generated sources'], 'test_p1_isolation': ['isolate_calls success (Stage-1 E0200 duplicate `isolate`)', 'isolate_alias handle.destroy() now diagnoses E0910, not original E0911', 'isolate_explicit, negative-modal body and both inline E0911/E0912 sites'], 'test_p1_effect_forwarding': ['effects_of runtime output and one already-covered metadata site'], 'test_typed_error_manager': ['typed error evidence runtime output and V1 decision/slot internals', 'error_manager_suspend suspendable() now diagnoses E0209, not original E0912'], 'test_annotation_bmeta': ['BmetaReader/import internals for malformed metadata extensions'], 'test_p1_field_reflection': ['reflection runtime output, E0915 matrix and comptime private-field witness'], 'test_p1_stack_evidence': ['stack-evidence frame alloca/push/pop LLVM shape and suspended-trap output'], 'test_wave1_placement_and_context': ['placement/context runtime output'], 'test_p1_cleanup': ['sticky-cancellation fixture stdout (Stage-1 E0200 duplicate `Handle`)', 'cancel_exit output (shared-cache lock unavailable)'], 'test_p1_definition_bounds': ['E0913 multi-site definition-bound matrix'], **{name: ['.kir is not accepted as public compiler input'] for name in ('test_kir_v2_wave1_reference_extensions', 'test_kir_v2_structs_and_scalars', 'test_kir_v2_fixed_width_scalars', 'test_kir_v2_fixed_width_intops', 'test_kir_v2_scalar_traps', 'test_kir_v2_match', 'test_kir_v2_defers_and_loops', 'test_kir_v2_try_catch_and_context', 'test_kir_v2_branch_blocks', 'test_kir_v2_match_expression_blocks', 'test_kir_v2_with_expression_blocks', 'test_kir_v2_traits')}, 'test_kir_deserialization_errors': ['.kir is not accepted as public compiler input']}
    ASSERTION_GAPS = [(124, 'check_bench_envelope', 'in-process benchmark JSON envelope internals'), (128, 'check_bench_envelope', 'in-process benchmark JSON envelope internals'), (133, 'check_bench_envelope', 'in-process benchmark counter internals'), (146, 'check_bench_envelope', 'in-process benchmark latency internals'), (150, 'check_bench_envelope', 'in-process benchmark PMU internals'), (202, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (220, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (223, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (225, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (226, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (242, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (244, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (249, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (254, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (260, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (265, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (273, 'test_phase0_cli', 'in-process benchmark/crash-packet/archive internals'), (207, 'test_phase0_cli', 'benchmark fixture build internals'), (310, 'compile_and_run_keel', 'phase failure branches'), (318, 'compile_and_run_keel', 'phase failure branches'), (326, 'compile_and_run_keel', 'phase failure branches'), (327, 'compile_and_run_keel', 'phase failure branches'), (339, 'compile_and_run_keel', 'phase failure branches'), (343, 'compile_and_run_keel', 'phase failure branches'), (508, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (509, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (510, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (514, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (527, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (531, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (534, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (542, 'test_issue22_build_options_and_links_native', 'BuildOptions/TargetTriple/links_native internals'), (559, 'test_issue21_step_dag_and_lazypath', 'StepDag prune/guard/cycle internals'), (561, 'test_issue21_step_dag_and_lazypath', 'StepDag prune/guard/cycle internals'), (569, 'test_issue21_step_dag_and_lazypath', 'StepDag prune/guard/cycle internals'), (578, 'test_issue21_step_dag_and_lazypath', 'StepDag prune/guard/cycle internals'), (588, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (594, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (602, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (603, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (604, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (609, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (610, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (616, 'test_issue9_dual_track_and_type_metadata', 'in-process metadata LLVM comparison'), (647, 'test_tir_last_use_storage_reuse', 'TIR storage-reuse annotations'), (651, 'test_tir_last_use_storage_reuse', 'TIR storage-reuse annotations'), (653, 'test_tir_last_use_storage_reuse', 'TIR storage-reuse annotations'), (656, 'test_tir_last_use_storage_reuse', 'TIR storage-reuse annotations'), (657, 'test_tir_last_use_storage_reuse', 'TIR storage-reuse annotations'), (664, 'test_tir_last_use_storage_reuse', 'TIR storage-reuse annotations'), (698, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (701, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (712, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (713, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (715, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (722, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (727, 'test_issue8_tir_mgr_graph_and_policy', 'manager graph policy internals'), (766, 'test_issue7_comptime_and_annotations', 'comptime reflection/evaluator internals'), (792, 'test_issue7_comptime_and_annotations', 'comptime reflection/evaluator internals'), (868, 'test_annotation_codegen', 'single-module annotation directive identity'), (1135, 'test_annotation_recipes', 'generated derive/method identity'), (1136, 'test_annotation_recipes', 'generated derive/method identity'), (1138, 'test_annotation_recipes', 'generated derive/method identity'), (1161, 'test_annotation_recipes', 'generated derive/method identity'), (1194, 'test_annotation_governance', 'governance diagnostic identity details'), (1197, 'test_annotation_governance', 'governance diagnostic identity details'), (1219, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1221, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1223, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1226, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1228, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1231, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1256, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1260, 'test_annotation_bmeta', 'BmetaReader/import internals'), (1244, 'test_annotation_bmeta', 'metadata-default consumer executes in-process only'), (1284, 'test_wave1_trait_orphan_rule', 'merged-package orphan identity'), (1332, 'test_try_in_defer', 'E0216 try-in-defer; Stage-1 currently diagnoses E0205 for the same source'), (1374, 'test_issue4_visibility_and_bmeta', 'merged-package visibility/bmeta identity'), (1375, 'test_issue4_visibility_and_bmeta', 'merged-package visibility/bmeta identity'), (1393, 'test_issue4_visibility_and_bmeta', 'merged-package visibility/bmeta identity'), (1394, 'test_issue4_visibility_and_bmeta', 'merged-package visibility/bmeta identity'), (1399, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1400, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1401, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1403, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1410, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1411, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1412, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1438, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1439, 'test_issue3_scalars_and_canonical_error_unions', 'TypePool scalar/error-union internals'), (1460, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1463, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1464, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1485, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1486, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1487, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1488, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1490, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1491, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1505, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1507, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1508, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1513, 'test_m1_m2_closure_e2e', 'builder/GraphKey/static-SQL internals'), (1588, 'test_virtual_thread_ffi', 'pure virtual-thread fixture output'), (1589, 'test_virtual_thread_ffi', 'legacy_spawn_arena output'), (1595, 'test_virtual_thread_ffi', 'legacy_spawn_arena output'), (1603, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1617, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1618, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1620, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1621, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1622, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1631, 'test_minver_resolver_and_v1_v2_coexistence', 'MinVer resolver internals'), (1637, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1638, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1645, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1657, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1665, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1670, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1672, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1677, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1686, 'test_sparse_registry_lockfile_and_cap_audit', 'sparse registry/cap-audit internals'), (1718, 'test_context_slot_monomorphic_devirt_release_aot', 'ContextDevirtAnalysis internals'), (1720, 'test_context_slot_monomorphic_devirt_release_aot', 'ContextDevirtAnalysis internals'), (1724, 'test_context_slot_monomorphic_devirt_release_aot', 'ContextDevirtAnalysis internals'), (1725, 'test_context_slot_monomorphic_devirt_release_aot', 'ContextDevirtAnalysis internals'), (1726, 'test_context_slot_monomorphic_devirt_release_aot', 'ContextDevirtAnalysis internals'), (1727, 'test_context_slot_monomorphic_devirt_release_aot', 'ContextDevirtAnalysis internals'), (1787, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1794, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1795, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1799, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1808, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1817, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1818, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1820, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1823, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1829, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1832, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1836, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1841, 'test_context_slot_types_and_override_folding', 'context-slot internals'), (1910, 'emit_and_link_optimization_fixture', 'helper failure branch only'), (1917, 'emit_and_link_optimization_fixture', 'helper failure branch only'), (2041, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2053, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2056, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2058, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2062, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2078, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2081, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2084, 'test_llvm_integer_range_proofs', 'range-proof instruction/trap mode'), (2135, 'test_llvm_selected_aggregate_call', 'selected aggregate LLVM shape'), (2148, 'test_llvm_selected_aggregate_call', 'selected aggregate LLVM shape'), (2156, 'test_llvm_selected_aggregate_call', 'selected aggregate LLVM shape'), (2158, 'test_llvm_selected_aggregate_call', 'selected aggregate LLVM shape'), (2235, 'test_llvm_context_loop_hoisting', 'context lookup hoisting LLVM shape'), (2247, 'test_llvm_context_loop_hoisting', 'context lookup hoisting LLVM shape'), (2250, 'test_llvm_context_loop_hoisting', 'context lookup hoisting LLVM shape'), (2255, 'test_llvm_context_loop_hoisting', 'context lookup hoisting LLVM shape'), (2263, 'test_llvm_context_loop_hoisting', 'context lookup hoisting LLVM shape'), (2265, 'test_llvm_context_loop_hoisting', 'context lookup hoisting LLVM shape'), (2275, 'test_target_abi_descriptor', 'TargetAbiDescriptor fields/fingerprint'), (2276, 'test_target_abi_descriptor', 'TargetAbiDescriptor fields/fingerprint'), (2277, 'test_target_abi_descriptor', 'TargetAbiDescriptor fields/fingerprint'), (2279, 'test_target_abi_descriptor', 'TargetAbiDescriptor fields/fingerprint'), (2327, 'test_kir_backend_c_abi', 'KIR C ABI compile/object/execution'), (2328, 'test_kir_backend_c_abi', 'KIR C ABI compile/object/execution'), (2330, 'test_kir_backend_c_abi', 'KIR C ABI compile/object/execution'), (2344, 'run_kir_v2', 'KIR runner helper'), (2350, 'run_kir_v2', 'KIR runner helper'), (2354, 'run_kir_v2', 'KIR runner helper'), (2355, 'run_kir_v2', 'KIR runner helper'), (2539, 'test_capturing_spawn', 'successful spawned-closure fixture output'), (2572, 'test_capturing_spawn', 'two missing E0707 borrowed-capture sites'), (2577, 'test_capturing_spawn', 'two missing E0707 borrowed-capture sites'), (2654, 'test_generic_channels', 'boxed large/String/ref channel branches'), (2658, 'test_generic_channels', 'boxed large/String/ref channel branches'), (2665, 'test_generic_channels', 'boxed large/String/ref channel branches'), (2729, 'test_generic_channels', 'boxed large/String/ref channel branches'), (2965, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (2967, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (2971, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (2973, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (2978, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (2987, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (2993, 'test_dynamic_trait_metadata', 'imported dynamic-contract validation internals'), (3108, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3116, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3117, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3118, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3119, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3125, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3130, 'test_wave1_trait_completeness', 'merged-package trait coherence internals'), (3170, 'test_wave1_generic_trait_heads', 'generic overlap diagnostics beyond the generated pair case'), (3177, 'test_wave1_generic_trait_heads', 'nested Box[Option[T]]/Box[Option[i64]] overlap'), (3184, 'test_wave1_generic_trait_heads', 'missing generic trait method diagnostics'), (3186, 'test_wave1_generic_trait_heads', 'generic trait method signature helper'), (3215, 'test_wave1_generic_trait_heads', 'associated-type generic trait runtime (E0101)'), (3418, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3420, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3425, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3427, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3428, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3429, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3430, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3431, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3432, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3434, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3437, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3452, 'test_modal_activations', 'missing hardening sites/fixture runtime'), (3457, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3458, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3459, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3460, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3461, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3462, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3463, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3464, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3465, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3466, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3467, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3468, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3469, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3470, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3471, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3474, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3480, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3493, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3499, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3504, 'test_modal_reference_storage', 'E0903/E0916 site matrix'), (3507, 'test_modal_reference_storage', 'E0902 viewpoints fixture'), (3514, 'test_modal_reference_storage', 'E0902 projections fixture'), (3520, 'test_modal_reference_storage', 'frozen_view hardening fixture'), (3521, 'test_modal_reference_storage', 'outer_view hardening fixture'), (3522, 'test_modal_reference_storage', 'index_store hardening fixture'), (3547, 'test_modal_reference_storage', 'managed reference runtime transfer output'), (3559, 'test_nested_mutable_projections', 'projection write-back runtime'), (3562, 'test_nested_mutable_projections', 'projection write-back runtime'), (3568, 'test_nested_mutable_projections', 'projection write-back runtime'), (3586, 'test_nested_mutable_projections', 'projection write-back runtime'), (3627, 'test_p1_cleanup', 'canceled fixture stdout'), (3632, 'test_p1_cleanup', 'canceled fixture stdout'), (3638, 'test_p1_cleanup', 'canceled fixture stdout'), (3649, 'test_p1_cleanup', 'canceled fixture stdout'), (3658, 'test_p1_cleanup', 'canceled fixture stdout'), (3640, 'test_p1_cleanup', 'E0910 using-double-use diagnostic variant'), (3674, 'test_p1_definition_bounds', 'multi-site E0913 matrix'), (3676, 'test_p1_definition_bounds', 'multi-site E0913 matrix'), (3677, 'test_p1_definition_bounds', 'multi-site E0913 matrix'), (3681, 'test_p1_definition_bounds', 'multi-site E0913 matrix'), (3703, 'test_p1_definition_bounds', 'multi-site E0913 matrix'), (3704, 'test_p1_definition_bounds', 'multi-site E0913 matrix'), (3717, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3719, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3720, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3721, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3726, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3728, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3734, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3745, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3753, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3758, 'test_p1_isolation', 'missing E0911 sites/E0910 substitution'), (3773, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3776, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3777, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3778, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3779, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3780, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3784, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3789, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3792, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3796, 'test_p1_effect_forwarding', 'effects_of metadata/remaining sites'), (3808, 'test_typed_error_manager', 'typed error runtime/evidence internals'), (3823, 'test_typed_error_manager', 'typed error runtime/evidence internals'), (3827, 'test_typed_error_manager', 'typed error runtime/evidence internals'), (3835, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3838, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3842, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3846, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3854, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3859, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3863, 'test_p1_field_reflection', 'reflection runtime/private witness'), (3914, 'test_p1_stack_evidence', 'stack-evidence LLVM frame shape'), (3918, 'test_p1_stack_evidence', 'stack-evidence LLVM frame shape'), (3923, 'test_p1_stack_evidence', 'stack-evidence LLVM frame shape'), (3925, 'test_p1_stack_evidence', 'stack-evidence LLVM frame shape'), (3930, 'test_p1_stack_evidence', 'stack-evidence LLVM frame shape'), (3936, 'test_p1_stack_evidence', 'stack-evidence LLVM frame shape'), (4008, 'test_wave1_placement_and_context', 'placement/context runtime'), (4660, 'test_kir_deserialization_errors', 'no equivalent public observation'), (4661, 'test_kir_deserialization_errors', 'no equivalent public observation')]
    COVERED = {'test_formatter_cli_exit_codes': 4, 'test_sema_rejects_unhandled_result_and_immutable_assign': 3, 'test_sema_rejects_move_pure_and_trait_bounds': 4, 'test_sema_enum_alias_match_exhaustiveness': 1, 'test_stage0_ptr_intrinsics_require_unsafe': 2, 'test_hello_world_llvm': 2, 'test_order_demo_llvm': 3, 'test_full_features_demo_llvm': 3, 'test_multifile_arena_app_llvm': 4, 'test_issue20_manifest_and_default_dag': 8, 'test_tail_call_after_expression_cleanup': 1, 'test_explicit_aggregate_layout': 1, 'test_stage0_template_execution': 8, 'test_structural_patterns': 3, 'test_issue7_comptime_and_annotations': 8, 'test_annotation_codegen': 3, 'test_annotation_recipes': 4, 'test_annotation_governance': 1, 'test_llvm_optimization_levels': 7, 'test_llvm_constant_arrays': 5, 'test_restricted_const_generics': 16, 'test_dynamic_trait_contract': 11, 'test_wave1_metadata': 13, 'test_wave1_value_and_ownership_runtime': 1, 'test_wave1_placement_and_context_errors': 10, 'test_phase0_cli': 5, 'test_annotation_bmeta': 1, 'test_native_select': 8, 'test_dyn_trait_vtable_dispatch': 2, 'test_ffi_extern_c_and_unsafe': 4, 'test_kova_test_runner': 1, 'test_wave1_trait_completeness': 1, 'test_wave1_effect_contracts': 15, 'test_wave1_ownership_errors': 25, 'test_typed_error_manager': 1}
    HELPER_OWNERS = {'check_bench_envelope', 'compile_and_run_keel', 'emit_and_link_optimization_fixture', 'run_kir_v2'}

    def test_gap_register_preserves_original_inventory(self) -> None:
        # These totals were audited against the original C++ suite at migration.
        self.assertEqual(len(self.FUNCTION_GAPS), 62)
        self.assertEqual(len(self.COVERED), 35)
        self.assertEqual(len(self.ASSERTION_GAPS), 291)

        functions = set(self.FUNCTION_GAPS) | set(self.COVERED)
        gap_owners = {owner for _, owner, _ in self.ASSERTION_GAPS}
        self.assertEqual(len(functions | (gap_owners - self.HELPER_OWNERS)), 84)
        self.assertLessEqual(self.HELPER_OWNERS, gap_owners)

        for name, checks in self.FUNCTION_GAPS.items():
            self.assertTrue(checks and all(check.strip() for check in checks), name)
        for name, count in self.COVERED.items():
            self.assertGreater(count, 0, name)

        self.assertEqual(len({line for line, _, _ in self.ASSERTION_GAPS}), 291)
        for line, owner, reason in self.ASSERTION_GAPS:
            self.assertGreater(line, 0)
            self.assertTrue(owner in self.HELPER_OWNERS or owner.startswith('test_'), owner)
            self.assertTrue(reason.strip(), line)


if __name__ == '__main__':
    unittest.main(verbosity=2)
