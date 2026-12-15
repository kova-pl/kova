#!/usr/bin/env python3
"""Black-box migration of tests/test_tool_dispatch.cpp.

Run as: python3 test_tool_dispatch.py /path/to/kova [--stage0-compiler PATH]

Each original routing assertion is exercised through the public kova CLI. A
test-local mock records argv[0], the exact forwarded argument vector, KOVA_BIN
and its exit status, so a successful status alone never stands in for the
destination or for argument boundaries.

The C++ test also called two internal helpers directly. Their behavior is
observed equivalently here by routing the exact valid and invalid name sets:
valid names must launch their derived keel-<name> mock, and every invalid name
must not launch an installed decoy.

Assertion map (original check -> migrated observable):
1. `is_safe_external_tool_name(name)` for the six valid names -> each CLI
   dispatch launches `keel-<name>` and forwards the trailing argument.
2. `is_safe_external_tool_name(name)` for the thirteen invalid names -> each CLI
   dispatch exits 2 with "unknown command" and leaves an installed decoy
   unexecuted.
3. `external_tool_executable_name("demo") == "keel-demo"` -> a `demo` dispatch
   launches the mock installed only under that derived filename.
4. `test_tool_path_discovery`: status 37; argv0 is the KEEL_TOOL_PATH mock;
   argv is `--flag`, `two words`, `--help`; KOVA_BIN is the compiler.
5. `test_tool_path_lists`: status 0; argv0 is the tool mock; argv contains the
   exact `list-<index>` argument; both ':' and ';' tool-path separators work.
6. `test_sibling_discovery`: status 23; argv0 is the sibling mock; argv is
   `from-sibling`; KOVA_BIN is the copied compiler, proving sibling precedence
   over both KEEL_TOOL_PATH and PATH.
7. `test_path_discovery`: status 11; argv0 is the PATH mock; argv is
   `from-path`.
8. `test_path_directory_with_semicolon`: status 29; argv0 is the mock under a
   directory literally named `vendor;stable`; argv is `semicolon`.
9. `test_symlink_parent_execution`: status 37; argv0 resolves to the real
   `keel-demo`, not the lexical decoy; argv is `symlink-parent`.
10. `test_missing_tool`: status 127; stderr contains all five original
    diagnostics.
11. `test_unsafe_names_are_rejected`: status 2; stderr contains
    "unknown command"; no record is written for the installed decoys.
12. `test_unknown_flag_compatibility`: status 2; stderr contains
    "unknown command: --unknown"; the decoy is not launched.
13. `test_bare_help`: status 0; stdout contains "Usage"; `keel-help` is not
    launched.
14. `test_stage0_bare_help`: the same bare-help checks against the optional
    bootstrap compiler.

Known gaps:
- The nine exact quote_windows_argument cases are internal and have no public
  CLI entry point.
- Windows .exe lookup, PATH-list rules and _spawnv argv reconstruction are not
  run because the mock is a POSIX shell wrapper.
"""

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from compiler_sidecar import stage_shared_bridge


ROOT = Path(__file__).resolve().parents[2]
COMPILER = None
STAGE0_COMPILER = None
BUILD_PRESETS = (
    "macos-arm64-release",
    "macos-arm64-debug",
    "linux-x64-release",
    "linux-x64-debug",
)

VALID_NAMES = ("a", "demo", "demo2", "demo_tool", "demo-tool", "x-y_z9")
INVALID_NAMES = (
    "", "Demo", "1demo", "_demo", "-demo", ".", "..", "../evil",
    "foo/bar", "foo\\bar", "foo bar", "foo.bar", "foo@bar",
)
UNSAFE_NAMES = ("foo/bar", "../evil", "foo\\bar")

MOCK_SOURCE = """\
import json
import os
import sys

record = os.environ.get("KEEL_TOOL_DISPATCH_RECORD")
if not record:
    sys.exit(91)
payload = {
    "argv0": os.environ.get("KEEL_MOCK_ARGV0", sys.argv[0]),
    "args": sys.argv[1:],
    "kova_bin": os.environ.get("KOVA_BIN", "<unset>"),
}
try:
    with open(record, "w", encoding="utf-8") as output:
        json.dump(payload, output, ensure_ascii=False)
except OSError:
    sys.exit(92)
exit_text = os.environ.get("KEEL_TOOL_DISPATCH_EXIT")
try:
    status = int(exit_text) if exit_text is not None else 0
except ValueError:
    status = 0
sys.exit(status)
"""

UNOBSERVABLE_GAPS = (
    "Windows argument quoting: quote_windows_argument is internal and has no "
    "public CLI entry point, so its nine input/output cases cannot be observed "
    "without calling C++.",
    "Windows spawning/lookup: the test-local mock is a POSIX shell wrapper, so "
    ".exe lookup, _spawnv, Windows PATH-list rules and quoted argv "
    "reconstruction are not run.",
)
STAGE0_GAP = "Stage0 bare-help: no --stage0-compiler was supplied."

POSIX_ONLY = unittest.skipUnless(
    os.name == "posix", "the test-local executable mock requires a POSIX shell"
)


def resolve_compiler():
    if COMPILER is not None:
        return Path(COMPILER).expanduser().resolve()
    for name in ("KOVA", "KOVA_BIN"):
        value = os.environ.get(name)
        if value:
            return Path(value).expanduser().resolve()
    executable = "kova.exe" if os.name == "nt" else "kova"
    for preset in BUILD_PRESETS:
        candidate = ROOT / "build" / preset / executable
        if candidate.is_file():
            return candidate.resolve()
    build = ROOT / "build"
    if build.is_dir():
        for candidate in sorted(build.glob(f"*/{executable}")):
            if candidate.is_file():
                return candidate.resolve()
    return None


class ToolDispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = resolve_compiler()
        if compiler is None:
            raise RuntimeError(
                "tool dispatch tests require the public kova path; pass it as the "
                "first argument, set KOVA, or configure build/macos-arm64-release"
            )
        if not compiler.is_file():
            raise RuntimeError(f"compiler does not exist: {compiler}")
        if os.name == "posix" and not os.access(compiler, os.X_OK):
            raise RuntimeError(f"compiler is not executable: {compiler}")
        cls.compiler = compiler

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="keel-tool-dispatch-", ignore_cleanup_errors=(os.name == "nt")
        )
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name).resolve()
        python = Path(sys.executable)
        if not python.is_file():
            found = shutil.which("python3")
            if not found:
                self.fail("cannot locate the Python interpreter for the mock")
            python = Path(found)
        self.python = python.resolve()
        self.mock_module = self.work / "mock_tool.py"
        self.mock_module.write_text(MOCK_SOURCE, encoding="utf-8")
        self.base_env = dict(os.environ)
        for name in (
            "KEEL_TOOL_PATH",
            "KOVA_BIN",
            "KEEL_TOOL_DISPATCH_ACTIVE",
            "KEEL_TOOL_DISPATCH_RECORD",
            "KEEL_TOOL_DISPATCH_EXIT",
            "KEEL_MOCK_ARGV0",
        ):
            self.base_env.pop(name, None)

    def wrapper_text(self):
        return (
            "#!/bin/sh\n"
            'KEEL_MOCK_ARGV0="$0"\n'
            "export KEEL_MOCK_ARGV0\n"
            f"exec {shlex.quote(str(self.python))} "
            f"{shlex.quote(str(self.mock_module))} \"$@\"\n"
        )

    def install_mock(self, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(self.wrapper_text(), encoding="utf-8")
        destination.chmod(0o755)
        return destination

    def copy_executable(self, source, destination):
        source = Path(source)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        stage_shared_bridge(source, destination)
        destination.chmod(destination.stat().st_mode | 0o111)
        return destination

    def environment(self, **updates):
        env = dict(self.base_env)
        for name, value in updates.items():
            if value is not None:
                env[name] = str(value)
        return env

    def mock_environment(self, record_path, exit_code, **updates):
        env = self.environment(**updates)
        env["KEEL_TOOL_DISPATCH_RECORD"] = str(record_path)
        env["KEEL_TOOL_DISPATCH_EXIT"] = str(exit_code)
        return env

    def run_cli(self, arguments, *, env=None, compiler=None, timeout=120):
        executable = Path(compiler) if compiler is not None else self.compiler
        command = [str(executable), *(str(argument) for argument in arguments)]
        return subprocess.run(
            command,
            cwd=self.work,
            env=env if env is not None else self.base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )

    @staticmethod
    def transcript(result):
        return (
            f"{result.args} exited {result.returncode}\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

    def read_record(self, path, result=None):
        path = Path(path)
        message = self.transcript(result) if result is not None else ""
        if not path.is_file():
            self.fail(f"mock record was not written: {path}\n{message}")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            self.fail(f"invalid mock record {path}: {error}\n{message}")
        if not isinstance(record, dict):
            self.fail(f"mock record is not an object: {record!r}\n{message}")
        self.assertEqual(set(record), {"argv0", "args", "kova_bin"}, message)
        self.assertIsInstance(record["argv0"], str, message)
        self.assertIsInstance(record["args"], list, message)
        self.assertIsInstance(record["kova_bin"], str, message)
        for argument in record["args"]:
            self.assertIsInstance(argument, str, message)
        return record

    def assert_same_path(self, actual, expected, message):
        actual_path = os.path.realpath(str(actual))
        expected_path = os.path.realpath(str(expected))
        self.assertEqual(
            actual_path, expected_path, f"{message}: expected {expected}, got {actual}"
        )

    def assert_routed(self, result, record_path, executable, arguments, status,
                      expected_kova=None):
        message = f"dispatch {result.args}"
        self.assertEqual(result.returncode, status, self.transcript(result))
        record = self.read_record(record_path, result)
        self.assert_same_path(record["argv0"], executable, f"{message}: destination")
        self.assertEqual(record["args"], list(arguments), f"{message}: forwarded argv")
        self.assert_same_path(
            record["kova_bin"], expected_kova or self.compiler,
            f"{message}: KOVA_BIN",
        )

    def assert_failure(self, result, status, fragments, record_path=None):
        self.assertEqual(result.returncode, status, self.transcript(result))
        for fragment in fragments:
            self.assertIn(fragment, result.stderr, self.transcript(result))
        if record_path is not None:
            self.assertFalse(
                Path(record_path).exists(),
                f"destination executed unexpectedly: {record_path}\n"
                f"{self.transcript(result)}",
            )

    @POSIX_ONLY
    def test_identifier_validation(self):
        valid_tools = self.work / "valid-tools"
        for index, name in enumerate(VALID_NAMES):
            with self.subTest(name=name):
                mock = self.install_mock(valid_tools / f"keel-{name}")
                record_path = self.work / f"valid-{index}.json"
                env = self.mock_environment(
                    record_path, 0, KEEL_TOOL_PATH=str(valid_tools)
                )
                result = self.run_cli([name, "valid-marker"], env=env)
                self.assert_routed(result, record_path, mock, ["valid-marker"], 0)

        for index, name in enumerate(INVALID_NAMES):
            with self.subTest(name=name):
                tools = self.work / f"invalid-{index}"
                tools.mkdir()
                self.install_mock(tools / f"keel-{name}")
                record_path = self.work / f"invalid-{index}.json"
                env = self.mock_environment(record_path, 37, KEEL_TOOL_PATH=str(tools))
                result = self.run_cli([name, "must-not-run"], env=env)
                self.assert_failure(result, 2, ("unknown command",), record_path)

    @unittest.skip(
        "quote_windows_argument is internal and has no public CLI entry point; "
        "the exact nine quoted-string cases cannot be observed black-box without C++."
    )
    def test_windows_argument_quoting(self):
        pass

    @POSIX_ONLY
    def test_tool_path_discovery(self):
        tools = self.work / "tool dir"
        mock = self.install_mock(tools / "keel-demo")
        path_tools = self.work / "path-tools"
        self.install_mock(path_tools / "keel-demo")
        inherited = os.environ.get("PATH", "")
        path_value = str(path_tools) + (":" + inherited if inherited else "")
        record_path = self.work / "record.json"
        env = self.mock_environment(
            record_path, 37, KEEL_TOOL_PATH=str(tools), PATH=path_value
        )
        result = self.run_cli(["demo", "--flag", "two words", "--help"], env=env)
        self.assert_routed(
            result, record_path, mock, ["--flag", "two words", "--help"], 37
        )

    @POSIX_ONLY
    def test_tool_path_lists(self):
        empty = self.work / "empty"
        empty.mkdir()
        tools = self.work / "tools"
        mock = self.install_mock(tools / "keel-demo")
        path_tools = self.work / "path-tools"
        self.install_mock(path_tools / "keel-demo")
        inherited = os.environ.get("PATH", "")
        path_value = str(path_tools) + (":" + inherited if inherited else "")

        for index, separator in enumerate((":", ";")):
            with self.subTest(separator=separator):
                record_path = self.work / f"record-{index}.json"
                env = self.mock_environment(
                    record_path,
                    0,
                    KEEL_TOOL_PATH=str(empty) + separator + str(tools),
                    PATH=path_value,
                )
                result = self.run_cli(["demo", f"list-{index}"], env=env)
                self.assert_routed(
                    result, record_path, mock, [f"list-{index}"], 0
                )

    @POSIX_ONLY
    def test_sibling_discovery(self):
        bin_dir = self.work / "install" / "bin"
        compiler_copy = self.copy_executable(self.compiler, bin_dir / self.compiler.name)
        sibling_mock = self.install_mock(bin_dir / "keel-demo")
        env_tools = self.work / "env-tools"
        self.install_mock(env_tools / "keel-demo")
        path_tools = self.work / "path-tools"
        self.install_mock(path_tools / "keel-demo")
        inherited = os.environ.get("PATH", "")
        path_value = str(path_tools) + (":" + inherited if inherited else "")
        record_path = self.work / "record.json"
        env = self.mock_environment(
            record_path, 23, KEEL_TOOL_PATH=str(env_tools), PATH=path_value
        )
        result = self.run_cli(["demo", "from-sibling"], env=env, compiler=compiler_copy)
        self.assert_routed(
            result, record_path, sibling_mock, ["from-sibling"], 23,
            expected_kova=compiler_copy,
        )

    @POSIX_ONLY
    def test_path_discovery(self):
        tools = self.work / "tools"
        mock = self.install_mock(tools / "keel-demo")
        inherited = os.environ.get("PATH", "")
        path_value = str(tools) + (":" + inherited if inherited else "")
        record_path = self.work / "record.json"
        env = self.mock_environment(record_path, 11, PATH=path_value)
        result = self.run_cli(["demo", "from-path"], env=env)
        self.assert_routed(result, record_path, mock, ["from-path"], 11)

    @POSIX_ONLY
    def test_path_directory_with_semicolon(self):
        tools = self.work / "vendor;stable" / "bin"
        mock = self.install_mock(tools / "keel-demo")
        inherited = os.environ.get("PATH", "")
        path_value = str(tools) + ":" + inherited
        record_path = self.work / "record.json"
        env = self.mock_environment(record_path, 29, PATH=path_value)
        result = self.run_cli(["demo", "semicolon"], env=env)
        self.assert_routed(result, record_path, mock, ["semicolon"], 29)

    @POSIX_ONLY
    def test_symlink_parent_execution(self):
        base = self.work
        resolved_dir = base / "real"
        resolved_mock = self.install_mock(resolved_dir / "keel-demo")
        self.install_mock(base / "keel-demo")
        link_target = resolved_dir / "jump"
        link_target.mkdir()
        link = base / "link"
        os.symlink(str(link_target), str(link), target_is_directory=True)
        record_path = base / "record.json"
        env = self.mock_environment(
            record_path, 37, KEEL_TOOL_PATH=str(link / "..")
        )
        result = self.run_cli(["demo", "symlink-parent"], env=env)
        self.assert_routed(result, record_path, resolved_mock, ["symlink-parent"], 37)

    def test_missing_tool(self):
        empty = self.work / "empty"
        empty_path = self.work / "empty-path"
        empty.mkdir()
        empty_path.mkdir()
        env = self.environment(KEEL_TOOL_PATH=str(empty), PATH=str(empty_path))
        result = self.run_cli(["nonexistent"], env=env)
        self.assertEqual(result.returncode, 127, self.transcript(result))
        for fragment in (
            "unknown subcommand 'nonexistent'",
            "external tool 'kova-nonexistent'",
            "not found",
            "install 'kova-nonexistent'",
            "'keel-nonexistent' is the legacy fallback",
            "'kova nonexistent'",
        ):
            self.assertIn(fragment, result.stderr, self.transcript(result))

    @POSIX_ONLY
    def test_unsafe_names_are_rejected(self):
        tools = self.work
        self.install_mock(tools / "keel-foo" / "bar")
        self.install_mock(tools / "keel-.." / "evil")
        self.install_mock(tools / "keel-foo\\bar")

        for index, name in enumerate(UNSAFE_NAMES):
            with self.subTest(name=name):
                record_path = self.work / f"record-{index}.json"
                env = self.mock_environment(record_path, 37, KEEL_TOOL_PATH=str(tools))
                result = self.run_cli([name], env=env)
                self.assert_failure(result, 2, ("unknown command",), record_path)

    @POSIX_ONLY
    def test_unknown_flag_compatibility(self):
        tools = self.work
        self.install_mock(tools / "keel---unknown")
        record_path = self.work / "record.json"
        env = self.mock_environment(record_path, 37, KEEL_TOOL_PATH=str(tools))
        result = self.run_cli(["--unknown"], env=env)
        self.assert_failure(result, 2, ("unknown command: --unknown",), record_path)

    def assert_bare_help(self, compiler):
        tools = self.work / "tools"
        mock = self.install_mock(tools / "keel-help")
        record_path = self.work / "help-record.json"
        env = self.mock_environment(
            record_path, 41, KEEL_TOOL_PATH=str(tools), PATH=str(tools)
        )
        result = self.run_cli(["help"], env=env, compiler=compiler)
        self.assertEqual(result.returncode, 0, self.transcript(result))
        self.assertIn("Usage", result.stdout, self.transcript(result))
        self.assertFalse(
            record_path.exists(),
            f"bare help launched {mock}\n{self.transcript(result)}",
        )

    @POSIX_ONLY
    def test_bare_help(self):
        self.assert_bare_help(self.compiler)

    @POSIX_ONLY
    def test_stage0_bare_help(self):
        if STAGE0_COMPILER is None:
            self.skipTest("pass --stage0-compiler to cover the legacy bootstrap variant")
        stage0 = Path(STAGE0_COMPILER)
        self.assertTrue(stage0.is_file(), f"stage0 compiler does not exist: {stage0}")
        self.assert_bare_help(stage0)


def tearDownModule():
    gaps = UNOBSERVABLE_GAPS
    if STAGE0_COMPILER is None:
        gaps = (*gaps, STAGE0_GAP)
    for gap in gaps:
        print(f"UNCOVERED: {gap}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "compiler", type=Path, nargs="?",
        help="self-hosted kova from the build tree",
    )
    parser.add_argument(
        "--stage0-compiler", type=Path,
        help="legacy bootstrap compiler for the stage0 bare-help variant",
    )
    args = parser.parse_args()
    if args.compiler is not None:
        if not args.compiler.is_file():
            parser.error(f"compiler does not exist: {args.compiler}")
        COMPILER = args.compiler.expanduser().resolve()
    if args.stage0_compiler is not None:
        if not args.stage0_compiler.is_file():
            parser.error(f"stage0 compiler does not exist: {args.stage0_compiler}")
        STAGE0_COMPILER = args.stage0_compiler.expanduser().resolve()

    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
