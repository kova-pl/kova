"""L3 migration of tests/test_lint_check.cpp through the public kova CLI."""
import argparse
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from compiler_sidecar import stage_distribution_compiler

ROOT = Path(__file__).resolve().parents[2]
COMPILER = None
BOOTSTRAP = None

def canonical_path(path):
    return Path(os.path.realpath(os.fspath(path))).as_posix()

def warning_rules(document):
    return {warning['rule'] for warning in document['warnings']}

def find_named(document, key, name):
    for item in document[key]:
        if item['name'] == name:
            return item
    return None

def find_rule(document, key, rule):
    for item in document[key]:
        if item['rule'] == rule:
            return item
    return None

def find_warning(document, rule):
    for warning in document['warnings']:
        if warning['rule'] == rule:
            return warning
    return None

def string_array_contains(values, needle):
    return any((needle in item for item in values))
TAIL_ALLOCATION = """pub fn build_batch(items: i64) -> Option[ref Item] {
    let mut last: Option[ref Item] = None
    let mut i = 0
    while i < items {
        last = Some(new Item { value: i })
        i = i + 1
    }
    return last
}
"""
TAIL_ITEM = "struct Item { value: i64 }\n\n"
ACK_MAIN = "package ackdemo.main\n\n" + TAIL_ITEM + TAIL_ALLOCATION
LINT_MAIN = 'package lintdemo.main\n\nimport std.math\nimport std.io\nimport helper\n\n@deprecated(since: "0.1", note: "use fresh")\npub fn legacy() -> String { return "old" }\n\n@io\npub fn main() -> i64 {\n    let mut counter = 0\n    let unused = 7\n    let text = "" + "hello"\n    if counter == 0 {\n        return 0\n        println("unreachable")\n    }\n    let shadow_me = 1\n    if shadow_me == 1 {\n        let shadow_me = 2\n        return shadow_me\n    }\n    let old = legacy()\n    println(text + old)\n    return counter\n}\n'
AI_CONTEXT_MAIN = 'package demo.ai\n\nimport std.math\nimport std.mem\n\nstruct Small {\n    x: i64,\n}\n\nstruct BigPayload {\n    a: i64,\n    b: i64,\n    c: i64,\n    d: i64,\n    e: i64,\n    f: i64,\n    g: i64,\n    h: i64,\n    i: i64,\n}\n\n@io\npub fn compute(input: BigPayload) -> i64 {\n    let slot = context.budget ?? 0\n    let arena = ArenaMgr.create(ByteSize.b(4096))\n    defer arena.destroy()\n    with (mem: arena) {\n        let item = new Small { x: slot }\n        assert_eq(item.x, slot)\n    }\n    return helper(input)\n}\n\n@pure\nfn helper(payload: BigPayload) -> i64 {\n    return payload.a\n}\n\npub fn main() -> i64 {\n    return 0\n}\n'
LARGE_VALUE_MAIN = 'package demo.large\n\nstruct Huge {\n    a: i64,\n    b: i64,\n    c: i64,\n    d: i64,\n    e: i64,\n    f: i64,\n    g: i64,\n    h: i64,\n    i: i64,\n}\n\npub fn consume(payload: Huge) -> i64 {\n    return payload.a\n}\n\npub fn main() -> i64 {\n    return 0\n}\n'

def cleanup_temp_directory(directory):
    """Retry transient Windows sharing violations and nonempty POSIX directories."""
    delays = (0.05, 0.1, 0.2, 0.4, 0.5, 0.5, 0.5, 0.5)
    for attempt in range(len(delays) + 1):
        try:
            directory.cleanup()
            return
        except OSError as error:
            retryable = (
                os.name == 'nt' and isinstance(error, PermissionError)
                and getattr(error, 'winerror', None) == 32
            ) or (os.name == 'posix' and error.errno == errno.ENOTEMPTY)
            if not retryable or attempt == len(delays):
                raise
            time.sleep(delays[attempt])


class CleanupTempDirectoryTests(unittest.TestCase):
    """Verify bounded retries during tearDown cleanup."""

    def test_retries_transient_enotempty_on_posix(self):
        directory = mock.Mock()
        directory.cleanup.side_effect = [
            OSError(errno.ENOTEMPTY, 'Directory not empty', 'kova'),
            OSError(errno.ENOTEMPTY, 'Directory not empty', 'kova'),
            None,
        ]

        with mock.patch.object(os, 'name', 'posix'), mock.patch.object(time, 'sleep') as sleep:
            cleanup_temp_directory(directory)
        self.assertEqual(directory.cleanup.call_count, 3)
        self.assertEqual(sleep.call_args_list, [mock.call(0.05), mock.call(0.1)])

    def test_retries_transient_winerror_32_on_windows(self):
        attempts = 0

        class StubDirectory:
            def cleanup(self):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    error = PermissionError('file in use')
                    error.winerror = 32
                    raise error

        with mock.patch.object(os, 'name', 'nt'), mock.patch.object(time, 'sleep') as sleep:
            cleanup_temp_directory(StubDirectory())
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_preserves_winerror_32_after_retries_exhaust(self):
        attempts = 0
        original = PermissionError('still locked')
        original.winerror = 32

        class StubDirectory:
            def cleanup(self):
                nonlocal attempts
                attempts += 1
                raise original

        with mock.patch.object(os, 'name', 'nt'), mock.patch.object(time, 'sleep') as sleep:
            with self.assertRaises(PermissionError) as raised:
                cleanup_temp_directory(StubDirectory())
        self.assertIs(raised.exception, original)
        self.assertEqual(attempts, 9)
        self.assertEqual(sleep.call_count, 8)

    def test_does_not_retry_other_permission_errors(self):
        attempts = 0

        class StubDirectory:
            def cleanup(self):
                nonlocal attempts
                attempts += 1
                error = PermissionError('access denied')
                error.winerror = 5
                raise error

        with mock.patch.object(os, 'name', 'nt'), mock.patch.object(time, 'sleep') as sleep:
            with self.assertRaises(PermissionError):
                cleanup_temp_directory(StubDirectory())
        self.assertEqual(attempts, 1)
        sleep.assert_not_called()

    def test_does_not_retry_on_posix(self):
        attempts = 0

        class StubDirectory:
            def cleanup(self):
                nonlocal attempts
                attempts += 1
                error = PermissionError('busy')
                error.winerror = 32
                raise error

        with mock.patch.object(os, 'name', 'posix'), mock.patch.object(time, 'sleep') as sleep:
            with self.assertRaises(PermissionError):
                cleanup_temp_directory(StubDirectory())
        self.assertEqual(attempts, 1)
        sleep.assert_not_called()


def public_metadata(text):
    header = json.loads(text)
    header.pop('fingerprint', None)
    header.pop('semantic_fingerprint', None)
    header['summary']['bmeta_layers'].pop('l2_private_impl_summary')
    return header


class LintCheckMigrationTests(unittest.TestCase):
    """Migrate test_lint_check.cpp assertions to observable subprocess contracts."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory(prefix='keel-lint-check-')
        self.root = Path(self._directory.name).resolve()
        self.fixture = self.root / 'fixture'
        self.home = self.root / 'home'
        self.tmp = self.root / 'tmp'
        for directory in (self.fixture, self.home, self.tmp, self.home / '.cache'):
            directory.mkdir(parents=True, exist_ok=True)
        self.base_env = dict(os.environ)
        self.base_env.pop('KEEL_STD_DIR', None)
        self.base_env.pop('KOVA_STD_DIR', None)
        self.base_env['KEEL_SOURCE_ROOT'] = str(ROOT)
        self.base_env['HOME'] = str(self.home)
        self.base_env['TMPDIR'] = str(self.tmp)
        self.base_env['XDG_CACHE_HOME'] = str(self.home / '.cache')

    def tearDown(self):
        cleanup_temp_directory(self._directory)

    def env(self, **overrides):
        environment = dict(self.base_env)
        for name, value in overrides.items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = str(value)
        return environment

    def path(self, relative):
        return self.fixture / relative

    def write(self, relative, contents, base=None):
        target = (self.fixture if base is None else Path(base)) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents.encode('utf-8'))
        return target

    def run_cli(self, arguments, compiler=None, cwd=None, env=None, timeout=120):
        executable = compiler or COMPILER
        self.assertTrue(executable, 'a kova executable is required')
        return subprocess.run([str(executable), *(str(argument) for argument in arguments)], capture_output=True, text=True, cwd=None if cwd is None else str(cwd), env=self.base_env if env is None else env, timeout=timeout)

    def run_lint(self, *arguments, compiler=None, cwd=None, env=None, timeout=120):
        return self.run_cli(['lint', *arguments], compiler=compiler, cwd=cwd, env=env, timeout=timeout)

    def run_check(self, *arguments, compiler=None, cwd=None, env=None, timeout=120):
        return self.run_cli(['check', *arguments], compiler=compiler, cwd=cwd, env=env, timeout=timeout)

    def run_ai_context(self, *arguments, cwd=None, env=None, timeout=120):
        return self.run_cli(['inspect', 'ai-context', *arguments], cwd=cwd, env=env, timeout=timeout)

    def write_lint_project(self):
        self.write('mod.kova', 'Mod {name: "lintdemo"}\n')
        self.write('src/main.kova', LINT_MAIN)
        self.write('src/helper.kova', 'package lintdemo.helper\n\npub fn ping() -> i64 { return 1 }\n')

    def write_ack_project(self):
        self.write('mod.kova', 'Mod {name: "ackdemo"}\n')
        self.write('src/main.kova', ACK_MAIN)

    def test_lint_detection_and_exit_codes(self):
        """C++ 285-347: human/JSON rules, discovery, deny-warnings, and exit codes."""
        self.write_lint_project()
        main = self.path('src/main.kova')
        human = self.run_lint(main)
        self.assertEqual(human.returncode, 0, f'lint must treat warnings as success: {human.stderr}')
        for expected in ('unused_imports', 'unused_variables', 'unused_mut', 'redundant_concat', 'unreachable_code', 'shadowed_binding', 'deprecated'):
            self.assertIn(expected, human.stdout, f'human lint output is missing rule {expected}: {human.stdout}')
        self.assertIn('warning[W0102]', human.stdout, 'human lint output must include W01xx rule codes')
        self.assertIn('fixable:', human.stdout, 'human lint output must mark fixable warnings')
        linted = self.run_lint(main, '--format=json')
        self.assertEqual(linted.returncode, 0, f'JSON lint must keep warnings non-fatal: {linted.stderr}')
        document = json.loads(linted.stdout)
        self.assertEqual(document['error_count'], 0, 'unexpected lint errors')
        rules = warning_rules(document)
        for expected in ('unused_imports', 'unused_variables', 'unused_mut', 'redundant_concat', 'unreachable_code', 'shadowed_binding', 'deprecated'):
            self.assertIn(expected, rules, f'JSON lint output is missing rule {expected}')
        for warning in document['warnings']:
            if warning['rule'] == 'unused_imports':
                self.assertNotIn('std.io', warning['message'], 'virtual std.io import must not be reported as unused')
        tree = self.run_lint('./...', '--format=json', cwd=self.fixture)
        self.assertEqual(tree.returncode, 0, f'recursive lint discovery must keep warnings non-fatal: {tree.stderr}')
        self.assertEqual(json.loads(tree.stdout)['checked'], 2, 'recursive lint discovery must find both project sources')
        denied = self.run_lint(main, '--deny-warnings')
        self.assertEqual(denied.returncode, 1, '--deny-warnings must fail on warnings')
        broken = self.write('src/broken.kova', 'package lintdemo.broken\npub fn broken() -> i64 {\n    let value: i64 = "not an integer"\n    return value\n}\n')
        errors = self.run_lint(broken, '--format=json')
        self.assertEqual(errors.returncode, 1, 'lint must fail on compiler errors')
        self.assertIn('"E0202"', errors.stdout, 'lint JSON must expose Stage-1 compiler diagnostics')
        self.assertEqual(self.run_lint(self.path('missing.kova')).returncode, 2, 'lint must return 2 for a missing target')
        self.assertEqual(self.run_lint(main, '--bogus').returncode, 2, 'lint must return 2 for invalid arguments')

    def test_split_stdlib_import_usage(self):
        """C++ 349-395: relocated compiler and split stdlib import usage."""
        distribution = self.path('split-distribution')
        relocated = stage_distribution_compiler(Path(COMPILER), distribution)
        for tree in ('std', 'runtime'):
            shutil.copytree(ROOT / tree, distribution / tree)
        main = self.write('main.kova', 'package split_lint\n\nimport std.collections.{HashMap}\n\n@io\npub fn main() {\n    let mut counts = HashMap[String, i64].create()\n    let _inserted = counts.insert("a", 1)\n    println("ok")\n}\n')
        result = self.run_lint(main, '--format=json', compiler=relocated)
        self.assertEqual(result.returncode, 0, f'split stdlib lint must succeed: {result.stderr}')
        self.assertNotIn('unused_imports', warning_rules(json.loads(result.stdout)), 'a member re-exported from a split stdlib module must count as a used import')
        fixtures = ROOT / 'tests/fixtures'
        for name in ('std_http_sse_test_demo.kova', 'std_sync_col_demo.kova', 'std_ux_core_demo.kova'):
            source = fixtures / name
            if name == 'std_sync_col_demo.kova':
                bundled_fixture = distribution / 'std' / 'test-fixtures' / name
                bundled_fixture.parent.mkdir()
                shutil.copy2(source, bundled_fixture)
                source = bundled_fixture
            demo = self.run_lint(source, '--format=json', compiler=relocated)
            self.assertEqual(demo.returncode, 0, f'split stdlib demo lint must succeed for {name}: {demo.stdout}{demo.stderr}')
            self.assertNotIn('unused_imports', warning_rules(json.loads(demo.stdout)), f'split stdlib imports in {name} must not be reported as unused')
        backend = self.run_lint(ROOT / 'examples/sql_demo/std_ux_backend_demo.kova', '--format=json', compiler=relocated)
        self.assertEqual(backend.returncode, 0, f'split stdlib backend demo lint must succeed: {backend.stderr}')
        unused_imports = 0
        for warning in json.loads(backend.stdout)['warnings']:
            if warning['rule'] != 'unused_imports':
                continue
            unused_imports += 1
            self.assertEqual(warning['message'], 'unused import `std.sync`', 'backend demo must not report used split imports as unused')
        self.assertEqual(unused_imports, 1, 'backend demo must report one unused import')

    def test_stdlib_root_resolution(self):
        """C++ 397-498: compiler, configured, checkout, invalid, and symlinked std roots."""
        for package in ('os', 'task'):
            source = f'package std.{package}\npub struct Unrelated {{ borrowed: ref i64, bytes: []u8 }}\n'
            self.write(f'std/{package}/{package}.kova', source)
            self.write(f'std/{package}.kova', source)
        project = self.fixture / 'tmp/project'
        project.mkdir(parents=True, exist_ok=True)
        relocated = stage_distribution_compiler(Path(COMPILER), self.fixture / 'install')

        def verify(environment, executable):
            for package in ('os', 'task'):
                source = self.write(f'tmp/project/{package}/main.kova', f'package std_root_test\nimport std.{package}\npub fn main() {{}}\n')
                for command in ('check', 'lint'):
                    result = self.run_cli([command, source, '--format=json'], compiler=executable, cwd=source.parent, env=environment)
                    diagnostics = result.stdout + result.stderr
                    self.assertNotIn('E0901', diagnostics, f'compiler std.{package} must retain layout exemptions')
                    self.assertNotIn('E0906', diagnostics, f'compiler std.{package} must retain layout exemptions')
                    self.assertEqual(result.returncode, 0, f'std.{package} must resolve: {diagnostics}')
        installed_std = self.fixture / 'install/std'
        shutil.copytree(ROOT / 'std', installed_std)
        shutil.copytree(ROOT / 'runtime', self.fixture / 'install/runtime')
        verify(self.env(KEEL_STD_DIR='', KEEL_INSTALLED_ROOT=None), relocated)
        shutil.rmtree(installed_std)
        configured_root = self.fixture / 'configured'
        configured = configured_root / 'std/override'
        shutil.copytree(ROOT / 'std', configured)
        self.write('root_probe.kova', 'package std.root_probe\npub struct ConfiguredLayout { bytes: []u8 }\npub fn value() -> i64 { return 42 }\n', base=configured)
        shutil.copytree(ROOT / 'runtime', configured_root / 'runtime')
        configured_compiler = stage_distribution_compiler(Path(COMPILER), configured_root)
        configured_env = self.env(KEEL_STD_DIR=configured, KEEL_INSTALLED_ROOT=configured_root)
        verify(configured_env, configured_compiler)
        probe = self.write('tmp/project/probe.kova', 'package configured_root_test\nimport std.root_probe\npub fn main() -> i64 { return value() }\n')
        result = self.run_check(probe, compiler=configured_compiler, cwd=project, env=configured_env)
        self.assertEqual(result.returncode, 0, 'explicit std root must resolve and retain layout exemptions: ' + result.stdout + result.stderr)
        installed_only = self.run_check(probe, '--format=json', compiler=configured_compiler, cwd=project,
                                        env=self.env(KEEL_STD_DIR=None, KEEL_INSTALLED_ROOT=configured_root))
        self.assertNotEqual(installed_only.returncode, 0)
        self.assertIn('cannot resolve imported module `std.root_probe`', installed_only.stdout)
        checkout = self.fixture / 'compiler-source'
        self.write('compiler-source/CMakeLists.txt', 'project(kova)\n')
        self.write('compiler-source/compiler/runtime_abi.kova', 'package kova_stage1\n')
        entry = self.write('compiler-source/compiler/kova_s1.kova', 'package bootstrap_root_test\nimport std.checkout_probe\npub fn main() {}\n')
        self.write('compiler-source/std/checkout_probe.kova', 'package std.checkout_probe\nimport checkout_leaf\npub struct CheckoutLayout { bytes: []u8 }\n')
        leaf = self.write('compiler-source/std/checkout_leaf.kova', 'package std.checkout_probe\n')
        checkout_compiler = stage_distribution_compiler(Path(COMPILER), checkout)
        header = 'runtime/abi/include/kova/runtime/rt_types.h'
        self.write(f'compiler-source/{header}', (ROOT / header).read_text(encoding='utf-8'))
        checkout_env = self.env(KEEL_STD_DIR=None, KEEL_INSTALLED_ROOT=None)
        initial = self.run_check(entry, '--format=json', compiler=checkout_compiler, cwd=checkout, env=checkout_env)
        self.assertEqual(initial.returncode, 0, 'compiler checkout std must retain layout exemptions: ' + initial.stdout + initial.stderr)
        leaf.unlink()
        deleted = self.run_check(entry, '--format=json', compiler=checkout_compiler, cwd=checkout, env=checkout_env)
        self.assertNotEqual(deleted.returncode, 0)
        self.assertIn('cannot resolve imported module `checkout_leaf`', deleted.stdout, 'a compiler checkout must use its own std sources: ' + deleted.stdout + deleted.stderr)
        missing = self.run_check(project / 'os/main.kova', '--format=json', compiler=relocated, cwd=project, env=self.env(KEEL_STD_DIR=self.fixture / 'missing-std'))
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('E0151', missing.stdout, 'an invalid explicit std root must not fall back to ancestor or compiler std: ' + missing.stdout + missing.stderr)
        if os.name != 'nt':
            std_link = self.fixture / 'install/std'
            if not std_link.exists():
                os.symlink(ROOT / 'std', std_link, target_is_directory=True)
            verify(self.env(KEEL_STD_DIR=std_link, KEEL_INSTALLED_ROOT=None), Path(COMPILER))
            alias = self.fixture / 'std-alias'
            if not alias.exists():
                os.symlink(configured, alias, target_is_directory=True)
            verify(self.env(KEEL_STD_DIR='../../.././std-alias', KEEL_INSTALLED_ROOT=configured_root), configured_compiler)
        user = self.write('configured-std-extra/escape.kova', 'package std.escape\npub struct UserLayout { borrowed: ref i64, bytes: []u8 }\n')
        borrow = self.write('configured-std-extra/borrow.kova', '''package std.borrow
pub struct Window { bytes: []u8 }
pub fn leak(input: Window) -> Window { input }
''')
        rejected = self.run_check(user, '--format=json', compiler=configured_compiler, cwd=project, env=configured_env)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('E0901', rejected.stdout, 'a std package name outside the selected root must not gain layout exemptions: ' + rejected.stdout + rejected.stderr)
        rejected = self.run_check(borrow, '--format=json', compiler=configured_compiler, cwd=project, env=configured_env)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('E0712', rejected.stdout, 'a std package name outside the selected root must not gain borrow exemptions: ' + rejected.stdout + rejected.stderr)
        if os.name != 'nt':
            os.symlink(user, configured / 'escape.kova')
            escape = self.write('tmp/project/escape.kova', 'package escaped_root_test\nimport std.escape\npub fn main() {}\n')
            escaped = self.run_check(escape, '--format=json', compiler=configured_compiler, cwd=project, env=configured_env)
            self.assertNotEqual(escaped.returncode, 0)
            self.assertIn('E0901', escaped.stdout, 'a symlink escaping std must not gain layout exemptions: ' + escaped.stdout + escaped.stderr)
            os.symlink(borrow, configured / 'borrow.kova')
            escape.write_text('package escaped_root_test\nimport std.borrow\npub fn main() {}\n')
            escaped = self.run_check(escape, '--format=json', compiler=configured_compiler, cwd=project, env=configured_env)
            self.assertNotEqual(escaped.returncode, 0)
            self.assertIn('E0712', escaped.stdout, 'a symlink escaping std must not gain borrow exemptions: ' + escaped.stdout + escaped.stderr)

    def test_stage1_cross_package_generic_static(self):
        """C++ 500-505: cross-package generic static call trusts its trait contract."""
        main = ROOT / 'tests/stage1_conformance/wfix_stage1_cross_pkg_generic_static/main.kova'
        result = self.run_check(main)
        self.assertEqual(result.returncode, 0, 'a cross-package T.combine[U](...) call must trust the trait contract: ' + result.stderr + result.stdout)

    def test_stage1_private_static_type_access(self):
        """C++ 507-517: reject private struct methods and enum variants through member access."""
        main = ROOT / 'tests/stage1_conformance/wfix_stage1_private_static_types/main.kova'
        result = self.run_check(main)
        diagnostics = result.stderr + result.stdout
        self.assertEqual(result.returncode, 1, 'private types used through `::` must be rejected')
        self.assertIn('E0211', diagnostics, f'private static type access must report E0211: {diagnostics}')
        self.assertIn('HiddenStruct', diagnostics, 'both a private struct method and a private enum variant must be rejected')
        self.assertIn('HiddenEnum', diagnostics, 'both a private struct method and a private enum variant must be rejected')

    def test_stage1_generic_type_parameter_escapes(self):
        """C++ 519-538: generic type parameters cannot escape expression syntax."""
        source = ROOT / 'tests/stage1_conformance/wfix_stage1_generic_type_parameter_escape.kova'
        result = self.run_check(source)
        diagnostics = result.stderr + result.stdout
        self.assertEqual(result.returncode, 1, 'generic type parameters must not escape through concrete expression syntax')
        self.assertGreaterEqual(diagnostics.count('`T::method(...)`'), 3, 'T.inherent(), T.Red and T.secret() must each require a bounded static call: ' + diagnostics)
        self.assertIn('cannot be constructed with a struct literal', diagnostics, 'T { ... } must be rejected for a generic type parameter')
        self.assertNotIn('E0101', diagnostics, 'type-parameter escapes must not produce secondary parse errors')
        self.assertNotIn('E0831', diagnostics, 'type-parameter escapes must not produce secondary parse errors')

    def test_stage1_with_err_suspend_transitive(self):
        """C++ 540-569: transitive suspension inside `with (err: ...)`."""
        tests = ROOT / 'tests'
        transitive = self.run_check(tests / 'stage1_conformance/wfix_stage1_with_err_suspend_helpers.kova')
        diagnostics = transitive.stderr + transitive.stdout
        self.assertEqual(transitive.returncode, 1, 'suspension reachable through helpers or methods must be rejected inside with (err: ...)')
        for callee in ('helper_yield', 'helper_channel', 'helper_reactor', 'helper_select', '$impl.Channel.send', 'sleep'):
            self.assertIn(f'suspendable function `{callee}`', diagnostics, f'{callee} must be reported as reachable suspension: {diagnostics}')
        direct_select = self.run_check(tests / 'stage1_conformance/wfix_stage1_with_err_direct_select.kova')
        select_diagnostics = direct_select.stderr + direct_select.stdout
        self.assertEqual(direct_select.returncode, 1)
        self.assertIn('cannot use `select`', select_diagnostics, 'a direct select inside with (err: ...) must report E0220')
        pure = self.run_check(tests / 'stage1_conformance/wfix_stage1_with_err_pure_helpers.kova')
        self.assertEqual(pure.returncode, 0, 'pure helpers and println must remain valid inside with (err: ...): ' + pure.stderr + pure.stdout)
        managers = self.run_check(tests / 'fixtures/custom_managers_demo.kova')
        self.assertEqual(managers.returncode, 0, 'manager calls used by custom_managers_demo must not be treated as coroutine suspension: ' + managers.stderr + managers.stdout)

    def test_lint_fix(self):
        """C++ 571-608: --fix rewrites fixable findings and preserves the rest."""
        self.write_lint_project()
        main = self.path('src/main.kova')
        fixed = self.run_lint(main, '--fix', '--format=json')
        self.assertEqual(fixed.returncode, 0, f'lint --fix must succeed when only warnings remain: {fixed.stderr}')
        self.assertGreaterEqual(json.loads(fixed.stdout)['applied_fixes'], 4, 'lint --fix must report every applied edit')
        rewritten = main.read_text()
        self.assertNotIn('import std.math', rewritten, 'unused imports must be removed from disk')
        self.assertIn('import std.io', rewritten, 'virtual std.io import must survive lint --fix')
        self.assertNotIn('let mut counter', rewritten, 'unnecessary mut must be removed from disk')
        self.assertIn('"" +', rewritten, 'advisory concatenation lint must preserve the source')
        self.assertIn('_unused', rewritten, 'unused variables must be prefixed with an underscore')
        checked = self.run_check(main)
        self.assertEqual(checked.returncode, 0, 'auto-fixed source must still compile: ' + checked.stderr + checked.stdout)
        again = self.run_lint(main, '--format=json')
        self.assertEqual(again.returncode, 0, f'lint after --fix must still succeed: {again.stderr}')
        rules = warning_rules(json.loads(again.stdout))
        for gone in ('unused_imports', 'unused_variables', 'unused_mut'):
            self.assertNotIn(gone, rules, f'auto-fixed rule must disappear after --fix: {gone}')
        self.assertTrue({'unreachable_code', 'shadowed_binding', 'deprecated', 'redundant_concat'} <= rules, 'non-fixable warnings must remain after --fix')

    def test_finding_ids_and_inline_allow(self):
        """C++ 610-702: stable finding ids, line shifts, reasoned and bare @allow."""
        self.write_ack_project()
        main = self.path('src/main.kova')
        initial = self.run_lint(main, '--format=json')
        self.assertEqual(initial.returncode, 0, f'tail-latency lint must be a non-fatal warning: {initial.stderr}')
        initial_document = json.loads(initial.stdout)
        tail = find_warning(initial_document, 'W_TAIL_ALLOC_IN_LOOP')
        self.assertIsNotNone(tail, f'expected W_TAIL_ALLOC_IN_LOOP: {initial.stdout}')
        finding_id = tail['finding_id']
        self.assertEqual(len(finding_id), 12, 'finding ids must be 12 hex characters')
        self.assertEqual(tail['symbol'], 'build_batch', 'finding must be anchored to its function')
        self.assertEqual(tail['category'], 'tail_latency', 'tail finding category is wrong')
        self.assertEqual(tail['ack_status'], 'unacked', 'new tail finding must be unacked')
        self.assertIn(finding_id, tail['ack_command'], 'ack_command must contain the stable finding id')
        self.assertIn('with (mem: arena)', tail['ai_hint'], 'tail finding must carry the arena hint')
        main.write_text(ACK_MAIN.replace(TAIL_ALLOCATION, "// inserted comment\n\n" + TAIL_ALLOCATION))
        shifted = self.run_lint(main, '--format=json')
        self.assertEqual(shifted.returncode, 0, f'shifted lint must still run: {shifted.stderr}')
        shifted_document = json.loads(shifted.stdout)
        shifted_tail = find_warning(shifted_document, 'W_TAIL_ALLOC_IN_LOOP')
        self.assertIsNotNone(shifted_tail, 'shifted source must still report the tail finding')
        self.assertEqual(shifted_tail['finding_id'], finding_id, 'finding id must survive inserting blank/comment lines above the function')
        self.assertGreater(shifted_tail['line'], tail['line'], 'the shifted finding must report its new line number')
        main.write_text(ACK_MAIN.replace(
            TAIL_ALLOCATION, '@allow(W_TAIL_ALLOC_IN_LOOP, reason: "cold path bounded to eight items")\n' + TAIL_ALLOCATION,
        ))
        allowed = self.run_lint(main, '--format=json')
        self.assertEqual(allowed.returncode, 0, f'reasoned @allow must suppress the warning cleanly: {allowed.stderr}')
        allowed_document = json.loads(allowed.stdout)
        self.assertEqual(allowed_document['warning_count'], 0, 'reasoned @allow must leave no visible warnings')
        self.assertEqual(allowed_document['acked_count'], 1, 'reasoned @allow must count as an inline acknowledgement')
        self.assertNotIn('W_TAIL_ALLOC_IN_LOOP', warning_rules(allowed_document), 'reasoned @allow must keep the tail warning out of the default warning list')
        allowed_denied = self.run_lint(main, '--deny-warnings')
        self.assertEqual(allowed_denied.returncode, 0, 'inline-acked warnings must not fail --deny-warnings')
        main.write_text(ACK_MAIN.replace(TAIL_ALLOCATION, "@allow(W_TAIL_ALLOC_IN_LOOP)\n" + TAIL_ALLOCATION))
        bare = self.run_lint(main, '--format=json')
        self.assertEqual(bare.returncode, 1, bare.stdout + bare.stderr)
        self.assertIn('E0805', {error['code'] for error in json.loads(bare.stdout)['errors']})

    def test_baseline_ack_workflow(self):
        """C++ 704-794: ack ledger fields, deny/show behavior, and regressions."""
        self.write_ack_project()
        main = self.path('src/main.kova')
        baseline_path = self.path('kova.baseline.json')
        initial = self.run_lint(main, '--format=json')
        initial_document = json.loads(initial.stdout)
        finding_id = find_warning(initial_document, 'W_TAIL_ALLOC_IN_LOOP')['finding_id']
        self.assertTrue(finding_id, 'initial tail finding must have an id')
        acked = self.run_lint(main, '--ack', finding_id, '--reason', 'reviewed safe', '--format=json')
        self.assertEqual(acked.returncode, 0, f'kova lint --ack must succeed: {acked.stderr}')
        acked_document = json.loads(acked.stdout)
        self.assertEqual(acked_document['acked_count'], 1, 'ack must report one acknowledged finding')
        self.assertEqual(acked_document['warning_count'], 0, 'acked findings must leave the default warning list')
        self.assertTrue(baseline_path.is_file(), 'ack must create kova.baseline.json')
        ledger = json.loads(baseline_path.read_text())
        self.assertEqual(ledger['schema_version'], 2, 'baseline schema_version must be 2')
        self.assertEqual(len(ledger['entries']), 1, 'baseline must contain exactly one entry')
        entry = ledger['entries'][0]
        self.assertEqual(entry['id'], finding_id, 'baseline entry must keep the finding id')
        self.assertEqual(entry['rule'], 'W_TAIL_ALLOC_IN_LOOP', 'baseline entry must record the rule')
        self.assertEqual(entry['rel_file'], 'src/main.kova', 'baseline entry must record the project-relative file')
        self.assertEqual(entry['symbol'], 'build_batch', 'baseline entry must record the enclosing symbol')
        self.assertEqual(entry['status'], 'confirmed_ok', 'baseline entry status must be confirmed_ok')
        self.assertEqual(entry['reason'], 'reviewed safe', 'baseline entry must keep the confirmation reason')
        self.assertEqual(len(entry['confirmed_at']), 10, 'baseline entry must record a YYYY-MM-DD date')
        denied = self.run_lint(main, '--deny-warnings', '--format=json')
        self.assertEqual(denied.returncode, 0, f'baseline-acked findings must not fail --deny-warnings: {denied.stderr}')
        denied_document = json.loads(denied.stdout)
        self.assertEqual(denied_document['warning_count'], 0, 'deny-warnings must not display acked findings by default')
        self.assertEqual(denied_document['acked_count'], 1, 'deny-warnings must still count the baseline acknowledgement')
        shown = self.run_lint(main, '--show-acked', '--format=json')
        self.assertEqual(shown.returncode, 0, f'--show-acked must succeed: {shown.stderr}')
        shown_warning = find_warning(json.loads(shown.stdout), 'W_TAIL_ALLOC_IN_LOOP')
        self.assertIsNotNone(shown_warning, '--show-acked must include acked warnings')
        self.assertEqual(shown_warning['ack_status'], 'acked_baseline', '--show-acked must report acked_baseline')
        self.assertEqual(shown_warning['ack_reason'], 'reviewed safe', '--show-acked must report the baseline reason')
        main.write_text(ACK_MAIN + "\n" + TAIL_ALLOCATION.replace("build_batch", "second_batch"))
        regressed = self.run_lint(main, '--deny-warnings', '--format=json')
        self.assertEqual(regressed.returncode, 1, 'a new unacked warning must fail --deny-warnings')
        regressed_document = json.loads(regressed.stdout)
        self.assertEqual(regressed_document['acked_count'], 1, 'adding a new warning must not disturb the existing baseline entry')
        self.assertEqual(regressed_document['warning_count'], 1, 'only the new unacked warning should be visible')
        new_tail = find_warning(regressed_document, 'W_TAIL_ALLOC_IN_LOOP')
        self.assertIsNotNone(new_tail)
        self.assertNotEqual(new_tail['finding_id'], finding_id, 'the new warning must have its own finding id')

    def test_baseline_stale_prune(self):
        """C++ 795-828: stale baseline reporting and --update-baseline pruning."""
        self.write_ack_project()
        main = self.path('src/main.kova')
        baseline_path = self.path('kova.baseline.json')
        initial = self.run_lint(main, '--format=json')
        finding_id = find_warning(json.loads(initial.stdout), 'W_TAIL_ALLOC_IN_LOOP')['finding_id']
        acknowledged = self.run_lint(main, '--ack', finding_id, '--reason', 'reviewed safe')
        self.assertEqual(acknowledged.returncode, 0, 'initial acknowledgement must succeed')
        self.write('src/main.kova', 'package ackdemo.main\n\npub fn build_batch(items: i64) -> i64 {\n    return items\n}\n')
        stale = self.run_lint(main, '--show-acked', '--format=json')
        self.assertEqual(stale.returncode, 0, f'stale baseline detection must be non-fatal: {stale.stderr}')
        stale_document = json.loads(stale.stdout)
        self.assertEqual(stale_document['stale_baseline_count'], 1, 'removing the underlying code must make the baseline entry stale')
        self.assertIn('W_STALE_BASELINE_ENTRY', warning_rules(stale_document), 'stale baseline entries must be reported with W_STALE_BASELINE_ENTRY')
        pruned = self.run_lint(main, '--update-baseline', '--format=json')
        self.assertEqual(pruned.returncode, 0, f'--update-baseline must prune cleanly: {pruned.stderr}')
        self.assertEqual(json.loads(pruned.stdout)['stale_baseline_count'], 0, 'pruning must clear the stale baseline count')
        self.assertEqual(json.loads(baseline_path.read_text())['entries'], [], 'pruned baseline must contain no stale entries')

    def test_baseline_update_is_scoped(self):
        """C++ 830-895: updating one source must preserve the sibling's ledger entry."""
        self.write('mod.kova', 'Mod {name: "scoped"}\n')
        first = self.write('src/a.kova', "package scoped.a\n\n" + TAIL_ITEM + TAIL_ALLOCATION)
        second = self.write('src/b.kova', "package scoped.b\n\n" + TAIL_ITEM + TAIL_ALLOCATION)
        baseline_path = self.path('kova.baseline.json')
        first_lint = self.run_lint(first, '--format=json')
        second_lint = self.run_lint(second, '--format=json')
        first_id = find_warning(json.loads(first_lint.stdout), 'W_TAIL_ALLOC_IN_LOOP')['finding_id']
        second_id = find_warning(json.loads(second_lint.stdout), 'W_TAIL_ALLOC_IN_LOOP')['finding_id']
        self.assertTrue(first_id and second_id and (first_id != second_id), 'scoped baseline fixtures need distinct findings')
        self.assertEqual(self.run_lint(first, '--ack', first_id, '--reason', 'first reviewed').returncode, 0, 'acknowledging a.kova must succeed')
        self.assertEqual(self.run_lint(second, '--ack', second_id, '--reason', 'second reviewed').returncode, 0, 'acknowledging b.kova must succeed')
        updated = self.run_lint(first, '--update-baseline', '--format=json')
        self.assertEqual(updated.returncode, 0, f'--update-baseline must succeed: {updated.stderr}')
        updated_document = json.loads(updated.stdout)
        self.assertEqual(updated_document['stale_baseline_count'], 0, "linting a.kova must not report b.kova's baseline as stale")
        self.assertNotIn('W_STALE_BASELINE_ENTRY', warning_rules(updated_document), 'scoped update must not emit W_STALE_BASELINE_ENTRY for b.kova')
        ledger = json.loads(baseline_path.read_text())
        kept_first = False
        kept_second = False
        for entry in ledger['entries']:
            if entry['id'] == first_id:
                kept_first = True
                self.assertEqual(entry['rel_file'], 'src/a.kova', 'a.kova entry must stay scoped to src/a.kova')
            if entry['id'] == second_id:
                kept_second = True
                self.assertEqual(entry['rel_file'], 'src/b.kova', 'b.kova entry must stay scoped to src/b.kova')
        self.assertTrue(kept_first and kept_second, 'linting a.kova --update-baseline must preserve b.kova entries')

    def test_lint_does_not_mutate_source(self):
        """C++ 897-930: lint preserves content, mtime, and inode."""
        self.write('mod.kova', 'Mod {name: "readonly"}\n')
        main = self.write('src/main.kova', "package readonly.main\n\n" + TAIL_ITEM +
                          '@allow(W_TAIL_ALLOC_IN_LOOP, reason: "bounded cold path")\n' + TAIL_ALLOCATION)
        before_content = main.read_bytes()
        before_stat = main.stat()
        linted = self.run_lint(main, '--format=json')
        self.assertEqual(linted.returncode, 0, f'read-only lint must succeed: {linted.stderr}')
        self.assertEqual(main.read_bytes(), before_content, 'lint must not rewrite user source')
        after_stat = main.stat()
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns, 'lint must not touch source mtime')
        if os.name != 'nt':
            self.assertEqual(after_stat.st_ino, before_stat.st_ino, 'lint must not replace the user source inode')

    def test_prefix_syntax_migration_hints(self):
        source = self.write('main.kova', """package main
fn legacy(xs: [2]i64, v: Result[i64, String]) -> Result[i64, String] {
    return Ok(try v)
}
fn current(xs: [i64; 2], v: Result[i64, String]) -> Result[i64, String] {
    return Ok(v?)
}
""")
        for flags in [(), ('--ai-hints',)]:
            result = self.run_lint(source, *flags, '--format=json')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            hints = [w for w in json.loads(result.stdout)['warnings'] if w['code'] in ('W0115', 'W0114')]
            self.assertCountEqual([w['code'] for w in hints], ['W0115', 'W0114'] if flags else [])
            for hint in hints:
                self.assertIn('[T; N]' if hint['code'] == 'W0115' else 'expr?', hint['ai_hint'])

    def test_bare_anyerror_erasure(self):
        """C++ 932-951: only the public bare AnyError boundary is hinted."""
        source = ROOT / 'tests/issues/071_err_tree/boundary.kova'
        linted = self.run_lint(source, '--ai-hints', '--format=json')
        self.assertEqual(linted.returncode, 0, 'bare erasure must be a nonfatal AI hint: ' + linted.stderr + linted.stdout)
        count = 0
        for warning in json.loads(linted.stdout)['warnings']:
            if warning['rule'] != 'bare_anyerror_erasure':
                continue
            count += 1
            self.assertEqual(warning['code'], 'W0111')
            self.assertTrue(warning['symbol'].endswith('bare'), 'the finding must identify only the public package boundary')
            self.assertIn('.context_coded(', warning['ai_hint'], 'the finding must describe how to attach context')
        self.assertEqual(count, 1, 'one boundary should erase a foreign error without context')
        ordinary = self.run_lint(source, '--format=json')
        self.assertEqual(ordinary.returncode, 0)
        self.assertNotIn('bare_anyerror_erasure', warning_rules(json.loads(ordinary.stdout)), 'bare erasure should stay silent without --ai-hints')

    def test_ai_hints_and_hard_error_immunity(self):
        """C++ 953-1028: AI candidate hints and hard-error/baseline immunity."""
        self.write('mod.kova', 'Mod {name: "aidemo"}\n')
        leaf = self.write('src/leaf.kova', 'package aidemo.leaf\n\npub fn add(left: i64, right: i64) -> i64 {\n    return left + right\n}\n')
        hinted = self.run_lint(leaf, '--ai-hints', '--format=json')
        self.assertEqual(hinted.returncode, 0, f'--ai-hints must keep hints non-fatal: {hinted.stderr}')
        hinted_document = json.loads(hinted.stdout)
        pure = find_warning(hinted_document, 'W_MISSING_PURE_CANDIDATE')
        no_alloc = find_warning(hinted_document, 'W_MISSING_NO_ALLOC_CANDIDATE')
        self.assertIsNotNone(pure, '--ai-hints must report W_MISSING_PURE_CANDIDATE')
        self.assertIsNotNone(no_alloc, '--ai-hints must report W_MISSING_NO_ALLOC_CANDIDATE')
        for warning in (pure, no_alloc):
            self.assertEqual(warning['category'], 'ai_optimization', 'AI candidate category must be ai_optimization')
            self.assertTrue(warning['ai_hint'], 'AI candidate must carry a rich ai_hint')
            self.assertTrue(warning['suggested_annotation'], 'AI candidate must carry a suggested_annotation')
            self.assertIn(warning['finding_id'], warning['ack_command'], 'AI candidate ack_command must contain its finding id')
        self.assertEqual(pure['suggested_annotation'], '@pure', 'pure candidate must suggest @pure')
        self.assertEqual(no_alloc['suggested_annotation'], '@no_alloc', 'no_alloc candidate must suggest @no_alloc')
        self.assertIn('W_MISSING_PURE_CANDIDATE', warning_rules(hinted_document), 'AI hints must be visible when requested')
        silent = self.run_lint(leaf, '--format=json')
        silent_rules = warning_rules(json.loads(silent.stdout))
        self.assertNotIn('W_MISSING_PURE_CANDIDATE', silent_rules)
        self.assertNotIn('W_MISSING_NO_ALLOC_CANDIDATE', silent_rules, 'optimization candidates must stay silent without --ai-hints')
        broken = self.write('src/broken.kova', 'package aidemo.broken\n\n@allow(W_TAIL_ALLOC_IN_LOOP, reason: "attempt to hide a hard error")\npub fn broken() -> i64 {\n    let value: i64 = "not an integer"\n    return value\n}\n')
        errors = self.run_lint(broken, '--format=json')
        self.assertEqual(errors.returncode, 1, 'hard errors must fail even when wrapped in @allow')
        error_document = json.loads(errors.stdout)
        self.assertGreaterEqual(error_document['error_count'], 1, 'hard errors must remain in the error list')
        self.assertIn('"E0202"', errors.stdout, '@allow must never suppress a hard E* diagnostic')
        self.write('kova.baseline.json', '{\n  "schema_version": 1,\n  "entries": [\n    {\n      "id": "000000000001",\n      "rule": "E0202",\n      "file": "src/broken.kova",\n      "symbol": "broken",\n      "status": "confirmed_ok",\n      "reason": "attempt to hide a hard error",\n      "confirmed_at": "2026-11-26"\n    }\n  ]\n}\n')
        baseline_errors = self.run_lint(broken, '--format=json')
        self.assertEqual(baseline_errors.returncode, 1, 'a baseline entry must never suppress a hard error')
        self.assertIn('"E0202"', baseline_errors.stdout, 'hard E* diagnostics must survive baseline matching')

    def test_inspect_ai_context_slim(self):
        params = ', '.join(f'argument_with_really_long_name_{i}: i64' for i in range(16))
        source = self.write('sample.kova', 'package demo.slim\n'
                            'fn sample(value: i64) -> i64 { return value }\n'
                            'struct Counter { value: i64 }\n'
                            'impl Counter {\n'
                            '    fn consume(move self, other: ref Counter) -> i64 { return self.value + other.value }\n'
                            '}\n'
                            f'fn wide({params}) -> i64 {{ return argument_with_really_long_name_0 }}\n')
        expected = dict(pkg='demo.slim', symbol='sample', signature='fn sample(value: i64) -> i64', ownership='')
        args = (source, '--format=json', '--slim')
        one = self.run_ai_context(*args, '--symbol', 'demo.slim.sample')
        self.assertEqual(one.returncode, 0, one.stderr)
        self.assertLessEqual(len(one.stdout.encode('utf-8')), 512)
        self.assertEqual(json.loads(one.stdout), expected)
        self.assertEqual(self.run_ai_context(*args, '--symbol', 'sample').stdout, one.stdout)

        method = self.run_ai_context(*args, '--symbol', 'demo.slim.Counter.consume')
        self.assertEqual(method.returncode, 0, method.stderr)
        self.assertLessEqual(len(method.stdout.encode('utf-8')), 512)
        expected_method = dict(expected, symbol='consume',
                               signature='fn consume(move self: Counter, other: ref Counter) -> i64',
                               ownership='self: move, other: ref')
        self.assertEqual(json.loads(method.stdout), expected_method)

        wide = self.run_ai_context(*args, '--symbol', 'wide')
        self.assertEqual(wide.returncode, 0, wide.stderr)
        full = self.run_ai_context(source, '--format=json', '--symbol', 'wide')
        self.assertEqual(full.returncode, 0, full.stderr)
        signature = json.loads(full.stdout)['symbols'][0]['signature']
        self.assertGreater(len(signature), 512)
        oversize = dict(expected, symbol='wide', signature=signature, oversize=True)
        self.assertEqual(json.loads(wide.stdout), oversize)
        all_symbols = self.run_ai_context(*args)
        self.assertEqual(all_symbols.returncode, 0, all_symbols.stderr)
        self.assertCountEqual(json.loads(all_symbols.stdout), [
            expected, expected_method, oversize,
            dict(expected, symbol='Counter', signature='struct Counter'),
            dict(expected, symbol='Counter', signature='impl Counter'),
        ])

    def test_inspect_ai_context_slim_rejects_profile_options(self):
        source = self.write('sample.kova', 'fn sample() -> i64 { return 1 }\n')
        missing = self.path('missing.json')
        for options, flag in (
            (('--slim', '--with-profile', missing), '--with-profile'),
            ((f'--with-profile={missing}', '--slim'), '--with-profile'),
            (('--slim', '--with-profile='), '--with-profile'),
            ((f'--obs-manifest={missing}', '--slim'), '--obs-manifest'),
        ):
            with self.subTest(options=options):
                result = self.run_ai_context(source, '--format=json', *options)
                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertEqual(result.stdout, '')
                self.assertIn(f'--slim cannot be used with {flag}', result.stderr)

        help_result = self.run_ai_context('--help')
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn('--slim | --with-profile <file> [--obs-manifest <file>]', help_result.stdout)
        full = self.run_ai_context(source, '--format=json', '--with-profile', missing)
        self.assertEqual(full.returncode, 0, full.stderr)
        attribution = json.loads(full.stdout)
        self.assertEqual(attribution['status'], 'partial')
        self.assertTrue(attribution['profile']['coverage']['missing'][0].startswith('profile report unavailable:'))


    def test_inspect_ai_context_rejects_malformed_profile_json(self):
        source = self.write('sample_prof.kova', 'fn sample() -> i64 { return 1 }\n')
        cases = (
            ('truncated.json', '{"build_id": "b1", "metric": "cpu"'),
            ('trailing.json', '{"build_id": "b1", "metric": "cpu"} trailing'),
            ('array.json', '[{"build_id": "b1"}]'),
            ('empty.json', ''),
        )
        for name, body in cases:
            with self.subTest(profile=name):
                profile_path = self.write(name, body)
                result = self.run_ai_context(source, '--format=json', '--with-profile', profile_path)
                self.assertEqual(result.returncode, 0, result.stderr)
                attribution = json.loads(result.stdout)
                self.assertEqual(attribution['status'], 'partial')
                self.assertTrue(
                    attribution['profile']['coverage']['missing'][0].startswith('profile report unavailable:'),
                    attribution,
                )

    def test_inspect_ai_context_unavailable_body(self):
        source = self.write('broken.kova', 'package broken\npub fn broken() -> i64 { return missing() }\n')
        result = self.run_ai_context(source, '--format=json')
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertIs(document['body_facts_available'], False)
        for field in ('inferred_effects', 'call_graph', 'context_uses', 'mgr_graph'):
            self.assertEqual(document[field], ['UNKNOWN'])
        symbol = find_named(document, 'symbols', 'broken')
        for field in ('allocation_sites', 'calls', 'callers', 'context_slots_touched'):
            self.assertEqual(symbol[field], ['UNKNOWN'])

    def test_inspect_ai_context_json(self):
        """C++ 1073-1169: ai-context JSON, symbol filtering, human output, and acking."""
        self.write('mod.kova', 'Mod {name: "demo"}\n')
        main = self.write('src/main.kova', AI_CONTEXT_MAIN)
        result = self.run_ai_context(main, '--format=json')
        self.assertEqual(result.returncode, 0, 'inspect ai-context must succeed: ' + result.stderr + result.stdout)
        document = json.loads(result.stdout)
        self.assertEqual(document['schema_version'], 1, 'ai-context schema_version must be 1')
        self.assertEqual(document['command'], 'inspect.ai-context', 'ai-context command name is wrong')
        self.assertIn('main.kova', document['file'], 'ai-context must report the inspected file')
        self.assertEqual(document['package'], 'demo.ai', 'ai-context must report the Stage-1 package')
        self.assertTrue(string_array_contains(document['imports'], 'std.math'), 'ai-context must report Stage-1 imports')
        symbols = document['symbols']
        self.assertGreaterEqual(len(symbols), 4, 'ai-context must list file symbols')
        big = find_named(document, 'symbols', 'BigPayload')
        compute = find_named(document, 'symbols', 'compute')
        helper = find_named(document, 'symbols', 'helper')
        self.assertIsNotNone(big)
        self.assertIsNotNone(compute)
        self.assertIsNotNone(helper, 'ai-context must list BigPayload, compute, and helper')
        self.assertEqual(big['kind'], 'struct', 'BigPayload must stay a struct symbol')
        self.assertEqual(big['estimated_bytes'], 72, 'ai-context must estimate BigPayload at 72 bytes')
        self.assertTrue(string_array_contains(helper['annotations'], '@pure'), 'ai-context must expose function annotations')
        self.assertTrue(string_array_contains(compute['context_slots_touched'], 'context.budget'), 'ai-context must detect context slots')
        self.assertTrue(string_array_contains(compute['context_slots_touched'], 'with(mem: '), 'ai-context must detect with(...) slots')
        self.assertTrue(string_array_contains(compute['calls'], 'helper'), 'ai-context must expose direct callees')
        self.assertTrue(any((site['kind'] == 'new' for site in compute['allocation_sites'])), 'ai-context must report managed allocation sites')
        self.assertTrue(document['call_graph'], 'ai-context must forward Stage-1 call records')
        self.assertTrue(document['context_uses'], 'ai-context must forward Stage-1 context records')
        self.assertTrue(document['mgr_graph']['nodes'], 'ai-context must forward Stage-1 manager records')
        self.assertTrue(string_array_contains(big['callers'], 'compute'))
        self.assertTrue(string_array_contains(big['callers'], 'helper'), 'ai-context must expose in-file callers')
        large = find_rule(document, 'findings', 'W_LARGE_VALUE_COPY')
        self.assertIsNotNone(large, 'ai-context findings must include W_LARGE_VALUE_COPY')
        self.assertEqual(large['category'], 'tail_latency', 'large value findings must be tail_latency')
        self.assertEqual(len(large['finding_id']), 12, 'ai-context findings need stable finding ids')
        self.assertIn('72', large['ai_hint'], 'large value ai_hint must include the estimated byte size')
        self.assertIn(large['finding_id'], large['ack_command'], 'ai-context findings need an ack command')
        self.assertEqual(large['suggested_annotation'], 'ref', 'large value findings should suggest a reference parameter')
        self.assertEqual(document['acked_findings_count'], 0, 'fresh ai-context must report zero acked findings')
        self.assertTrue(document['summary']['module_boundaries'], 'ai-context summary must describe module boundaries')
        self.assertTrue(document['summary']['tail_latency_risks'], 'ai-context summary must list tail-latency risks')
        filtered = self.run_ai_context(main, '--symbol', 'compute', '--format=json')
        self.assertEqual(filtered.returncode, 0, f'ai-context --symbol must succeed: {filtered.stderr}')
        filtered_document = json.loads(filtered.stdout)
        self.assertEqual(len(filtered_document['symbols']), 1, 'ai-context --symbol must filter to one symbol')
        self.assertEqual(filtered_document['symbols'][0]['name'], 'compute', 'ai-context --symbol must keep the requested symbol')
        human = self.run_ai_context(main)
        self.assertEqual(human.returncode, 0, f'ai-context human output must succeed: {human.stderr}')
        self.assertIn('package: demo.ai', human.stdout)
        self.assertIn('compute', human.stdout)
        self.assertIn('findings:', human.stdout, 'ai-context human output must stay concise and informative')
        finding_id = large['finding_id']
        self.run_lint(main, '--ack', finding_id, '--reason', 'cold admin path')
        self.assertTrue(self.path('kova.baseline.json').is_file(), 'acking an ai-context finding must create kova.baseline.json')
        after_ack = self.run_ai_context(main, '--format=json')
        self.assertEqual(after_ack.returncode, 0, f'ai-context after ack must succeed: {after_ack.stderr}')
        self.assertGreaterEqual(json.loads(after_ack.stdout)['acked_findings_count'], 1, 'ai-context must count findings acknowledged through kova.baseline.json')

    def test_ai_context_ack_argv_quotes_paths(self):
        """C++ 1171-1220: structured ack argv and shell-quoted spaced paths."""
        self.write('mod.kova', 'Mod {name: "spacedemo"}\n')
        main = self.write('dir with spaces/main.kova', 'package spacedemo.main\n\nstruct WidePayload {\n    a: i64,\n    b: i64,\n    c: i64,\n    d: i64,\n    e: i64,\n    f: i64,\n    g: i64,\n    h: i64,\n    i: i64,\n}\n\npub fn consume(payload: WidePayload) -> i64 {\n    return payload.a\n}\n\npub fn main() -> i64 {\n    return 0\n}\n')
        result = self.run_ai_context(main, '--format=json')
        self.assertEqual(result.returncode, 0, 'ai-context with a spaced path must succeed: ' + result.stderr + result.stdout)
        document = json.loads(result.stdout)
        finding = find_rule(document, 'findings', 'W_LARGE_VALUE_COPY')
        self.assertIsNotNone(finding, 'spaced fixture must report a large value finding')
        argv = finding['ack_argv']
        self.assertGreaterEqual(len(argv), 7, 'ai-context findings must expose a structured ack argv')
        self.assertEqual(argv[0], 'kova')
        self.assertEqual(argv[1], 'lint', 'ack argv must start with `kova lint`')
        file_argument = argv[2]
        self.assertIn('dir with spaces', file_argument, 'ack argv must keep the spaced path as one argument')
        self.assertEqual(argv[3], '--ack')
        self.assertEqual(argv[4], finding['finding_id'], 'ack argv must carry the finding id')
        self.assertIn("'" + file_argument + "'", finding['ack_command'], 'ack command text must shell-quote paths containing spaces')
        human = self.run_ai_context(main)
        self.assertEqual(human.returncode, 0, f'human ai-context must succeed: {human.stderr}')
        self.assertIn('ack: ', human.stdout)
        self.assertIn("'" + file_argument + "'", human.stdout, 'human ai-context ack command must quote the spaced path: ' + human.stdout)

    def test_large_value_copy_lint(self):
        """C++ 1245-1294: large-value warning details and reasoned suppression."""
        self.write('mod.kova', 'Mod {name: "large"}\n')
        main = self.write('src/main.kova', LARGE_VALUE_MAIN)
        initial = self.run_lint(main, '--format=json')
        self.assertEqual(initial.returncode, 0, f'large value copy must be a non-fatal warning: {initial.stderr}')
        large = find_warning(json.loads(initial.stdout), 'W_LARGE_VALUE_COPY')
        self.assertIsNotNone(large, f'expected W_LARGE_VALUE_COPY: {initial.stdout}')
        self.assertIn('72', large['message'], 'W_LARGE_VALUE_COPY message must include the exact byte size')
        self.assertIn('72', large['ai_hint'], 'W_LARGE_VALUE_COPY ai_hint must include the exact byte size')
        self.assertEqual(large['category'], 'tail_latency', 'W_LARGE_VALUE_COPY must be a tail-latency finding')
        self.write('src/main.kova', 'package demo.large\n\nstruct Huge {\n    a: i64,\n    b: i64,\n    c: i64,\n    d: i64,\n    e: i64,\n    f: i64,\n    g: i64,\n    h: i64,\n    i: i64,\n}\n\n@allow(W_LARGE_VALUE_COPY, reason: "cold admin path")\npub fn consume(payload: Huge) -> i64 {\n    return payload.a\n}\n\npub fn main() -> i64 {\n    return 0\n}\n')
        allowed = self.run_lint(main, '--format=json')
        self.assertEqual(allowed.returncode, 0, f'reasoned @allow must silence large value copies: {allowed.stderr}')
        allowed_document = json.loads(allowed.stdout)
        self.assertNotIn('W_LARGE_VALUE_COPY', warning_rules(allowed_document), 'reasoned @allow must remove W_LARGE_VALUE_COPY from visible warnings')
        self.assertEqual(allowed_document['warning_count'], 0, 'reasoned @allow must leave no visible large-value warning')
        self.assertEqual(allowed_document['acked_count'], 1, 'reasoned @allow must count as an inline acknowledgement')

    def test_annotation_driven_lints(self):
        """C++ 1296-1356: allocation and suspension inside negative-effect annotations."""
        self.write('mod.kova', 'Mod {name: "annotated"}\n')
        alloc = self.write('src/alloc.kova', 'package demo.alloc\n\nstruct Value { count: i64 }\n\n@no_alloc\npub fn fast() -> ref Value {\n    return new Value { count: 1 }\n}\n')
        alloc_result = self.run_lint(alloc, '--format=json')
        self.assertEqual(alloc_result.returncode, 1, alloc_result.stdout + alloc_result.stderr)
        self.assertIn('E0219', {error['code'] for error in json.loads(alloc_result.stdout)['errors']})
        suspend = self.write('src/suspend.kova', 'package demo.suspend\n\nimport std.sync\n\n@no_suspend\npub fn wait(channel: Channel) -> i64 {\n    return channel.recv() catch { return 0 }\n}\n')
        suspend_result = self.run_lint(suspend, '--format=json')
        self.assertEqual(suspend_result.returncode, 1, suspend_result.stdout + suspend_result.stderr)
        self.assertIn('E0220', {error['code'] for error in json.loads(suspend_result.stdout)['errors']})
        query = self.write('src/query.kova', 'package demo.query\n\n@no_suspend\npub fn query(value: i64) -> i64 {\n    return value * 2\n}\n\n@no_suspend\npub fn caller(value: i64) -> i64 {\n    return query(value)\n}\n')
        quiet_result = self.run_lint(query, '--format=json')
        self.assertEqual(quiet_result.returncode, 0, quiet_result.stdout + quiet_result.stderr)

    def test_check_recursive_targets(self):
        """C++ 1358-1395: recursive, src/..., and post-`--` target routing."""
        self.write('mod.kova', 'Mod {name: "checkdemo"}\n')
        self.write('src/main.kova', 'package checkdemo.main\npub fn main() -> i64 { return 0 }\n')
        self.write('src/nested/bad.kova', 'package checkdemo.nested.bad\npub fn broken() -> i64 {\n    let value: i64 = "text"\n    return value\n}\n')
        human = self.run_check('./...', cwd=self.fixture)
        self.assertEqual(human.returncode, 1, './... must fail when a nested target is broken')
        self.assertIn('checked 2 target(s): 1 passed, 1 failed', human.stdout, f'recursive check summary must count nested targets: {human.stdout}')
        checked = self.run_check('./...', '--format=json', cwd=self.fixture)
        self.assertEqual(checked.returncode, 1, 'recursive JSON check must propagate failures')
        document = json.loads(checked.stdout)
        self.assertEqual(document['checked'], 2)
        self.assertEqual(document['passed'], 1)
        self.assertEqual(document['failed'], 1, 'recursive JSON summary is inconsistent')
        routed = self.run_check('src/...', cwd=self.fixture)
        self.assertEqual(routed.returncode, 1)
        self.assertIn('checked 2 target(s): 1 passed, 1 failed', routed.stdout, 'kova check src/... must route through the multi-target check tool: ' + routed.stdout + routed.stderr)
        after_separator = self.run_check('--', 'src/main.kova', 'src/nested/bad.kova', cwd=self.fixture)
        self.assertEqual(after_separator.returncode, 1)
        self.assertIn('checked 2 target(s): 1 passed, 1 failed', after_separator.stdout, 'check must keep routing multiple positionals after --: ' + after_separator.stdout + after_separator.stderr)

    def test_check_explicit_targets(self):
        """C++ 1397-1442: directory/files selection, JSON schema, paths, and lints."""
        self.write('mod.kova', 'Mod {name: "checkdemo"}\n')
        first = self.write('sub/a.kova', 'package checkdemo.a\npub fn a() -> i64 { let unused: i64 = 42; return 0 }\n')
        second = self.write('sub/b.kova', 'package checkdemo.b\npub fn b() -> i64 { return 1 }\n')
        self.write('other/bad.kova', 'package checkdemo.bad\npub fn broken() -> i64 { return "text" }\n')
        for inputs in (('sub',), ('sub/a.kova', 'sub/b.kova')):
            human = self.run_check(*inputs, cwd=self.fixture)
            self.assertEqual(human.returncode, 0)
            self.assertIn('checked 2 target(s): 2 passed, 0 failed', human.stdout)
            self.assertIn('checking sub/a.kova\n', human.stdout)
            self.assertIn('checking sub/b.kova\n', human.stdout, 'check must run only the requested targets: ' + human.stdout + human.stderr)
        checked = self.run_check('sub', '--format=json', cwd=self.fixture)
        self.assertEqual(checked.returncode, 0, 'JSON check must ignore the broken sibling: ' + checked.stdout + checked.stderr)
        document = json.loads(checked.stdout)
        self.assertEqual(document['schema_version'], 1)
        self.assertEqual(document['command'], 'check')
        self.assertEqual(document['checked'], 2)
        self.assertEqual(document['passed'], 2)
        self.assertEqual(document['failed'], 0, 'JSON check must report its schema, command, and target counts')
        targets = document['targets']
        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0]['path'], canonical_path(first))
        self.assertEqual(targets[1]['path'], canonical_path(second), 'JSON check must report both requested targets')
        for target in targets:
            self.assertEqual(target['status'], 'pass')
            self.assertIsInstance(target['diagnostics'], list)
            self.assertIsInstance(target['lints'], list, 'JSON check must report diagnostic and lint arrays for each target')
        self.assertTrue(any((lint['rule'] == 'unused_variables' for lint in targets[0]['lints'])), 'JSON check must keep target lints: ' + checked.stdout)

    def test_check_all_targets(self):
        """C++ 1444-1488: plain check versus --all-targets discovery and JSON counts."""
        self.write('mod.kova', 'Mod {name: "demo"}\n')
        self.write('src/main.kova', 'package demo.main\npub fn main() -> i64 { return 0 }\n')
        self.write('src/lib.kova', 'package demo\npub fn answer() -> i64 { return 42 }\n')
        self.write('src/extra.kova', 'package demo.extra\npub fn broken() -> i64 {\n    let value: i64 = "nope"\n    return value\n}\n')
        self.write('tests/logic_test.kova', 'package demo.logic_test\npub fn check_logic() -> i64 { return 0 }\n')
        self.write('examples/sample.kova', 'package demo.sample\npub fn sample() -> i64 { return 1 }\n')
        normal = self.run_check(self.fixture, cwd=ROOT)
        self.assertEqual(normal.returncode, 0, 'plain kova check must only inspect the entry source')
        all_targets = self.run_check(self.fixture, '--all-targets', cwd=ROOT)
        self.assertEqual(all_targets.returncode, 1, '--all-targets must catch the unreferenced src/extra.kova error')
        self.assertIn('checked 5 target(s): 4 passed, 1 failed', all_targets.stdout, '--all-targets must discover bin, lib, tests, examples, and extra src files: ' + all_targets.stdout)
        reported = {
            canonical_path(ROOT / line.removeprefix('checking '))
            for line in all_targets.stdout.splitlines()
            if line.startswith('checking ')
        }
        expected = ('src/main.kova', 'src/lib.kova', 'src/extra.kova',
                    'tests/logic_test.kova', 'examples/sample.kova')
        self.assertEqual(reported, {canonical_path(self.path(path)) for path in expected})
        checked = self.run_check(self.fixture, '--all-targets', '--format=json', cwd=ROOT)
        self.assertEqual(checked.returncode, 1, '--all-targets JSON must propagate the failure')
        document = json.loads(checked.stdout)
        self.assertEqual(document['checked'], 5)
        self.assertEqual(document['failed'], 1, '--all-targets JSON summary is inconsistent')

    def test_stage1_comptime_companion(self):
        """C++ 1490-1527: stable .bmeta and refreshed executable comptime companion."""
        producer = self.write('lib/api.kova', 'package api\ncomptime fn helper(n: i64) -> i64 { return n + 1 }\npub comptime fn answer(n: i64) -> i64 { return helper(n) }\n')
        consumer = self.write('lib/main.kova', 'package consumer\nimport api\nfn main() -> i64 {\n    assert_eq(comptime answer(40), 42)\n    return 0\n}\n')
        header_path = producer.parent / 'api.bmeta'
        companion_path = producer.parent / 'api.comptime'

        def export_header():
            with header_path.open('w', encoding='utf-8') as output:
                result = subprocess.run([COMPILER, 'check', str(producer), '--emit-bmeta'], stdout=output, stderr=subprocess.PIPE, text=True, cwd=str(self.fixture), env=self.base_env, timeout=120)
            self.assertEqual(result.returncode, 0, 'Stage-1 could not export comptime metadata: ' + result.stderr)
        export_header()
        header = header_path.read_bytes()
        companion = companion_path.read_bytes()
        self.assertNotIn(b'comptime_body', header, 'the executable comptime body must be stored outside .bmeta')
        self.write('lib/api.kova', 'package api\ncomptime fn helper(n: i64) -> i64 { return n + 2 }\npub comptime fn answer(n: i64) -> i64 { return helper(n) }\n')
        export_header()
        self.assertEqual(public_metadata(header_path.read_bytes()), public_metadata(header),
                         'private comptime edits must preserve L1 public contracts and L3 ABI')
        self.assertNotEqual(json.loads(header_path.read_bytes())['summary']['bmeta_layers']['l2_private_impl_summary'],
                            json.loads(header)['summary']['bmeta_layers']['l2_private_impl_summary'])
        self.assertNotEqual(companion_path.read_bytes(), companion, 'changing a private comptime function must refresh its executable asset')
        producer.rename(self.fixture / 'producer.kova')
        result = self.run_cli(['run', consumer], cwd=self.fixture)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_memory_sanitizer_cli(self):
        """C++ 1529-1553: --sanitize=mem reaches run args and tests."""
        main = self.write('main.kova', 'package sanitize_demo\n\nimport std.os\nimport std.process.{env_get}\n\nfn main() -> i64 {\n    assert_eq(env_get("KEEL_SANITIZE_MEM") ?? "", "1")\n    let arguments = args()\n    assert_eq(arguments.len(), 2)\n    assert_eq(arguments[1], "--sanitize=mem")\n    return 0\n}\n\n@test("memory sanitizer flag reaches tests")\nfn memory_sanitizer_flag_reaches_tests() -> void {\n    assert_eq(env_get("KEEL_SANITIZE_MEM") ?? "", "1")\n}\n')
        run = self.run_cli(['run', main, '--sanitize=mem', '--', '--sanitize=mem'], cwd=self.fixture, timeout=240)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        test = self.run_cli(['test', main, '--sanitize=mem'], cwd=self.fixture, timeout=240)
        self.assertEqual(test.returncode, 0, test.stdout + test.stderr)

    def test_stage1_body_snapshot(self):
        """C++ 1555-1628: body facts, sidecar refresh, manager graph, and pure-leaf lint."""
        fixture = ROOT / 'tests/stage1_conformance/v1_p1_bmeta_snapshot.kova'
        result = self.run_check(fixture, '--emit-sema-json', cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        snapshot = json.loads(result.stdout)
        self.assertTrue(snapshot.get('body_facts_available'), 'Stage-1 must emit typed body facts')
        dispatch = 'conformance.bmeta_snapshot.dispatch'
        process = 'conformance.bmeta_snapshot.process'
        for kind in ('direct', 'method', 'indirect', 'dyn'):
            self.assertTrue(any((call['caller'] == dispatch and call['kind'] == kind for call in snapshot['call_graph'])), f'missing call kind {kind}')
        for slot, operation in (('mem', 'bind'), ('budget', 'bind'), ('budget', 'read')):
            self.assertTrue(any((use['function'] == process and use['slot'] == slot and (use['operation'] == operation) for use in snapshot['context_uses'])), f'missing context operation {slot}/{operation}')
        self.assertTrue(any((fact['function'] == process and fact['may_allocate'] and fact['has_side_effects'] for fact in snapshot['inferred_effects'])), 'managed allocation and context reads must change inferred effects')
        graph = snapshot['mgr_graph']

        def node_id(name):
            for node in graph['nodes']:
                if node['name'] == name and node['function'] == process:
                    return node['id']
            return ''
        mem = node_id('mem')
        request = node_id('budget')
        self.assertTrue(mem and request)
        self.assertTrue(any((edge['from'] == mem and edge['to'] == request for edge in graph['edges'])), 'mgr_graph must preserve nested scope hierarchy')
        updated = self.root / 'updated'
        updated.mkdir(parents=True, exist_ok=True)
        source = fixture.read_text()
        first = source.find('@io\npub fn process()')
        end = source.find('fn main()', first)
        self.assertGreaterEqual(first, 0)
        self.assertGreaterEqual(end, 0, 'missing body-cutoff fixture function')
        source = source[:first] + 'fn additional_helper() -> i64 { return 43 }\n@io\npub fn process() -> i64 { return additional_helper() }\n\n' + source[end:]
        modified = self.write('snapshot.kova', source, base=updated)

        def invoke(path, flag):
            output = self.run_check(path, flag, cwd=ROOT)
            self.assertEqual(output.returncode, 0, output.stdout + output.stderr)
            return output.stdout
        self.assertEqual(public_metadata(invoke(fixture, '--emit-bmeta')), public_metadata(invoke(modified, '--emit-bmeta')), 'private edits must preserve the L1 public contract and L3 entry ABI')
        updated_json = invoke(modified, '--emit-sema-json')
        changed = json.loads(updated_json)
        self.assertTrue(changed.get('body_facts_available'))
        self.assertTrue(any((call['caller'] == process and call['callee'].endswith('.additional_helper') for call in changed['call_graph'])), 'a private implementation change must refresh the sidecar call graph')
        self.assertFalse(any((node['function'] == process and node['kind'] == 'scope' for node in changed['mgr_graph']['nodes'])), 'a private implementation change must refresh the sidecar manager graph')
        linted = self.run_lint(modified, '--ai-hints', '--format=json', cwd=ROOT)
        self.assertEqual(linted.returncode, 0, linted.stdout + linted.stderr)
        self.assertTrue(any((warning['rule'] == 'W_MISSING_PURE_CANDIDATE' and warning['symbol'] == 'additional_helper' for warning in json.loads(linted.stdout)['warnings'])), 'lint must use Stage-1 inferred effects for a newly introduced pure leaf')

    def test_bmeta_body_cutoff(self):
        """C++ 1630-1668: private implementation changes preserve .bmeta bytes."""
        contracts = 'package api\npub const LIMIT: i64 = 4 + 5\npub struct Entry { pub count: i64 = LIMIT }\npub enum Choice { Empty, Count(i64) }\npub trait Read { type Item; fn read(self) -> Self.Item; }\npub fn fixed[const N: i64](values: [N]i64) -> i64 { return N }\npub fn refs(a: ref Entry, b: ref mut Entry, c: ref frozen Entry) -> i64 { return a.count }\n'

        def run(executable):
            result = self.run_check(self.path('api.kova'), '--emit-bmeta', compiler=executable, cwd=self.fixture)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout
        self.write('api.kova', contracts + 'fn helper(n: i64) -> i64 { return n + 1 }\n@io\npub fn process(n: i64) -> i64 { return helper(n) }\n')
        header = run(COMPILER)
        if BOOTSTRAP:
            self.assertEqual(header, run(BOOTSTRAP), 'Stage-0 and Stage-1 must agree on header bytes')
        self.write('api.kova', contracts + 'fn extra(n: i64) -> i64 { return n + 2 }\nfn dynamic(input: dyn Read[Item = i64]) -> i64 { return input.read() }\nfn helper(n: i64) -> i64 { return extra(n) }\n@io\npub fn process(n: i64) -> i64 { print_i64(n); return n }\n')
        self.assertEqual(public_metadata(run(COMPILER)), public_metadata(header), 'private helpers and body effects must preserve L1 contracts and L3 ABI')
        if BOOTSTRAP:
            self.assertEqual(public_metadata(run(BOOTSTRAP)), public_metadata(header))
        self.write('api.kova', contracts + 'pub fn read_dynamic(input: dyn Read[Item = i64]) -> i64 { return input.read() }\n@no_suspend\n@must_use("preserve result")\npub fn process(n: i64) -> i64 { return n }\n')
        changed = run(COMPILER)
        if BOOTSTRAP:
            self.assertEqual(changed, run(BOOTSTRAP), 'Stage-0 and Stage-1 must agree on explicit effects')
        process = next(fn for fn in json.loads(changed)['summary']['fns'] if fn['name'] == 'process')
        self.assertEqual(process['must_use'], 'preserve result')
        self.assertNotEqual(json.loads(changed)['semantic_fingerprint'], json.loads(header)['semantic_fingerprint'], 'an explicit effect annotation must invalidate the package fingerprint')

    def test_check_raw_modes(self):
        """C++ 1670-1705: semantic/syntax raw modes, manifest fetch, and concatenation."""
        source = self.write('raw.kova', 'package raw\npub fn main() -> i64 { return 0 }\n')
        semantic = self.run_check(source, '--emit-sema-json', cwd=self.fixture)
        self.assertEqual(semantic.returncode, 0, '--emit-sema-json must succeed')
        self.assertIn('"schema_version"', semantic.stdout, '--emit-sema-json must emit the Stage-1 snapshot')
        syntax = self.run_check(source, '--syntax-only', cwd=self.fixture)
        self.assertEqual(syntax.returncode, 0, '--syntax-only must succeed for valid source')
        self.write('app/mod.kova', 'Mod {name: "app", paths: ["src"],\ndeps: .{mounted: .{package: "library", path: "../lib"}}}')
        self.write('lib/mod.kova', 'Mod {name: "library", paths: ["src"]}')
        self.write('lib/src/lib.kova', 'package library\npub fn answer() -> i64 { return 42 }\n')
        first = self.write('app/src/first.kova', 'package app.first\nimport mounted.{answer}\nfn main() -> i64 { return answer() }\n')
        second = self.write('app/src/second.kova', 'package app.second\nimport mounted.{answer}\nfn main() -> i64 { return answer() }\n')
        fetch = self.run_cli(['fetch'], cwd=self.fixture / 'app')
        self.assertEqual(fetch.returncode, 0, "could not fetch the fixture's local manifest dependency: " + fetch.stdout + fetch.stderr)
        first_snapshot = self.run_check(first, '--emit-sema-json', cwd=ROOT)
        second_snapshot = self.run_check(second, '--emit-sema-json', cwd=ROOT)
        self.assertEqual(first_snapshot.returncode, 0)
        self.assertEqual(second_snapshot.returncode, 0, 'single-target semantic snapshots must resolve the manifest alias: ' + first_snapshot.stdout + second_snapshot.stdout + first_snapshot.stderr + second_snapshot.stderr)
        combined = self.run_check(first, second, '--emit-sema-json', cwd=ROOT)
        self.assertEqual(combined.returncode, 0)
        self.assertEqual(combined.stdout, first_snapshot.stdout + second_snapshot.stdout, 'multi-target semantic snapshots must match single-target checks: ' + combined.stdout + combined.stderr)

    def test_check_watch(self):
        """C++ 1963-2016: watch discovery excludes neighbors and repairs the target."""
        self.write('mod.kova', 'Mod {name: "watch"}\n')
        untargeted = self.write('sub/untargeted.kova', 'package watch.untargeted\npub fn broken() -> i64 { return "text" }\n')
        added = self.path('sub/added.kova')
        ignored = self.path('other/ignored.kova')
        ignored.parent.mkdir(parents=True, exist_ok=True)
        source = self.write('sub/main.kova', 'package watch.main\npub fn main() -> i64 {\n    let value: i64 = "broken"\n    return value\n}\n')

        log = self.tmp / 'watch.log'
        deadline = time.monotonic() + 60
        with log.open('wb') as output, subprocess.Popen(
            [COMPILER, 'check', str(source), '--watch', '--watch-cycles=3'],
            cwd=self.fixture, env=self.base_env, stdout=output, stderr=subprocess.STDOUT,
        ) as watched:
            def wait_for_report(summary):
                while True:
                    report = log.read_text(encoding='utf-8', errors='replace')
                    if summary in report:
                        return
                    if watched.poll() is not None or time.monotonic() >= deadline:
                        self.fail(f'watch did not report {summary!r}:\n{report}')
                    time.sleep(0.05)

            def edit(path, contents):
                staged = self.tmp / path.name
                staged.write_text(contents, encoding='utf-8')
                staged.replace(path)

            try:
                wait_for_report('checked 1 target(s): 0 passed, 1 failed')
                edit(ignored, 'package watch.ignored\npub fn broken() -> i64 { return "text" }\n')
                edit(added, 'package watch.added\npub fn added() -> i64 { return 1 }\n')
                wait_for_report('checked 2 target(s): 1 passed, 1 failed')
                edit(source, 'package watch.main\npub fn main() -> i64 {\n    let value: i64 = 42\n    return value\n}\n')
                watched.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if watched.poll() is None:
                    watched.kill()
        report = log.read_text(encoding='utf-8', errors='replace')
        self.assertEqual(watched.returncode, 0, 'watch must exit 0 after the edited target becomes clean: ' + report)
        self.assertIn('[watch]', report)
        self.assertIn('changed:', report, 'watch must delimit changed-file re-checks with a timestamp')

        def displayed_path(text):
            path = Path(text)
            return canonical_path(path if path.is_absolute() else self.fixture / path)
        observed = set()
        for line in report.splitlines():
            if line.startswith('[watch]') and 'changed: ' in line:
                observed.add(displayed_path(line.split('changed: ', 1)[1]))
            elif line.startswith('checking '):
                observed.add(displayed_path(line.removeprefix('checking ')))
        self.assertIn(canonical_path(added), observed, f'watch must discover a newly created .kova file: {report}')
        self.assertNotIn(canonical_path(untargeted), observed)
        self.assertNotIn(canonical_path(ignored), observed, 'watch must skip existing neighbors and files created in sibling directories: ' + report)
        self.assertIn('checked 1 target(s): 1 passed, 0 failed', report, 'watch must re-check the repaired target')

    def test_lint_symlink_dispatch(self):
        """C++ 2018-2031: a symlinked keel binary still dispatches lint."""
        if os.name == 'nt':
            self.skipTest('symlinked compiler dispatch is Unix-only in the C++ baseline')
        self.write_lint_project()
        alias = self.path('keel')
        try:
            os.symlink(COMPILER, alias)
        except OSError as error:
            self.skipTest(f'could not create compiler symlink: {error}')
        result = self.run_cli(['lint', self.path('src/main.kova')], compiler=alias, cwd=self.fixture)
        self.assertEqual(result.returncode, 0, 'symlinked keel binary must still dispatch lint: ' + result.stdout + result.stderr)

    @unittest.skip('blocked: test_check_stage1_result (C++ 1707-1738) registers a custom C ABI Stage-1 analyzer, supplies a SourceOverlay handle, and inspects a legacy/lite snapshot selected by analyzer flags; no public kova CLI exposes these inputs or the resulting in-process snapshot fields.')
    def test_check_stage1_result(self):
        """Blocked in-process analyzer snapshot mapping (C++ 1707-1738)."""

    @unittest.skip('blocked: test_check_stage1_result_validation (C++ 1740-1769) must feed malformed custom analyzer JSON and observe check_with_stage1 acceptance/rejection; the public CLI has no custom-analyzer registration or snapshot-validation surface.')
    def test_check_stage1_result_validation(self):
        """Blocked in-process analyzer validation mapping (C++ 1740-1769)."""

    @unittest.skip('blocked: test_stage1_analyzer_arena_cleanup (C++ 1771-1827) observes request arena identity, managed-ref retirement, unique_ptr destruction, caller cleanup restoration, trap text, and exception propagation; none are observable through the public CLI.')
    def test_stage1_analyzer_arena_cleanup(self):
        """Blocked runtime arena/cleanup mapping (C++ 1771-1827)."""

    @unittest.skip('blocked: test_stage1_analyzer_trap_cleanup_guard (C++ 1829-1915) inspects cleanup-node stack/heap release counts, trap reason, invalid pop exit status, and caller cleanup-chain restoration; these require direct runtime C ABI hooks.')
    def test_stage1_analyzer_trap_cleanup_guard(self):
        """Blocked runtime cleanup-guard mapping (C++ 1829-1915)."""

    @unittest.skip('blocked: test_tracking_oom_runs_outer_rollbacks (C++ 1917-1961) injects a malloc failure and asserts ordered inner/outer rollback output plus the exact exit status 101; the public CLI cannot replace malloc or drive cleanup rollback.')
    def test_tracking_oom_runs_outer_rollbacks(self):
        """Blocked runtime OOM rollback mapping (C++ 1917-1961)."""

def default_compiler():
    candidate = ROOT / 'build/macos-arm64-release/kova'
    return str(candidate) if candidate.is_file() else ''

def main():
    parser = argparse.ArgumentParser(description='Migrated lint/check L3 tests')
    parser.add_argument('compiler', nargs='?')
    parser.add_argument('bootstrap', nargs='?')
    arguments, remaining = parser.parse_known_args()
    global COMPILER, BOOTSTRAP
    compiler = arguments.compiler or default_compiler()
    if not compiler:
        parser.error('provide the path to kova')
    if not Path(compiler).is_file():
        parser.error(f'compiler does not exist: {compiler}')
    COMPILER = canonical_path(compiler)
    BOOTSTRAP = canonical_path(arguments.bootstrap) if arguments.bootstrap else ''
    if BOOTSTRAP and (not Path(BOOTSTRAP).is_file()):
        parser.error(f'bootstrap compiler does not exist: {BOOTSTRAP}')
    unittest.main(argv=[sys.argv[0], *remaining])
if __name__ == '__main__':
    main()
