"""Exercise the DWU gate against real, isolated CMake/CTest projects."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "cmake/dwu_tests/register.cmake"
GATE = MODULE.with_name("gate.py")


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dwu 026 ")
        self.addCleanup(self.temporary.cleanup)
        self.source = Path(self.temporary.name) / "source with spaces"
        self.build = Path(self.temporary.name) / "build with spaces"
        self.source.mkdir()
        self.manifest = self.source / "suites.json"
        self.suites = {}
        for name in ("101", "102"):
            base = self.source / "tests/dwu" / name
            base.mkdir(parents=True)
            (base / "run.sh").write_text(
                'set -eu\ntest "$KEELC" = "$KOVAR_BIN"\n'
                'test -d "$TMPDIR"\nprintf "%s\\n" "$KEELC" "$PWD"\n', encoding="utf-8")
            self.suites[name] = {"kind": "shell", "files": ["run.sh"]}
        self.write_manifest()

    def write_manifest(self):
        self.manifest.write_text(json.dumps(self.suites), encoding="utf-8")

    def run_command(self, *command, ok=True):
        result = subprocess.run([str(arg) for arg in command], text=True, capture_output=True)
        output = result.stdout + result.stderr
        if ok:
            self.assertEqual(result.returncode, 0, output)
        else:
            self.assertNotEqual(result.returncode, 0, output)
        return output

    def configure(self, registrations=None, suffix="", ok=True):
        if registrations is None:
            registrations = f'include("{MODULE.as_posix()}")'
        (self.source / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 3.20)\nproject(dwu_gate NONE)\nenable_testing()\n'
            f'set(KEEL_DWU_MANIFEST "{self.manifest.as_posix()}")\n'
            f'set(_keel_public_exe "{self.source.as_posix()}/compiler with spaces")\n'
            f'{registrations}\n{suffix}\n', encoding="utf-8")
        return self.run_command("cmake", "-S", self.source, "-B", self.build, ok=ok)

    def audit(self, ok=True):
        return self.run_command(sys.executable, "-B", GATE, "--source-dir", self.source,
                                "--manifest", self.manifest, "--build-dir", self.build, ok=ok)

    def test_checked_in_manifest_covers_all_suite_directories(self):
        output = self.run_command(sys.executable, "-B", GATE, "--source-dir", ROOT, "--list")
        ids = output.strip().split(";")
        self.assertIn("026", ids)
        self.assertNotIn("027", ids)  # Explicitly owned by the sanitizer presets.
        self.assertEqual(len(ids), len(set(ids)))

    def test_inventory_and_execution(self):
        self.configure()
        listing = self.run_command("ctest", "--test-dir", self.build, "-N")
        self.assertIn("Total Tests: 3", listing)
        self.assertIn("keel_dwu_101", listing)
        self.assertIn("matches 3", self.audit())
        output = self.run_command("ctest", "--test-dir", self.build, "-V", "--no-tests=error")
        self.assertIn(str(self.source / "compiler with spaces"), output)
        self.assertIn("100% tests passed", output)

    def test_repository_manifest_in_real_ctest_listing(self):
        self.manifest = MODULE.with_name("suites.json")
        self.configure(f'set(KEEL_DWU_SOURCE_DIR "{ROOT.as_posix()}")\n'
                       f'include("{MODULE.as_posix()}")')
        listing = self.run_command("ctest", "--test-dir", self.build, "-N")
        manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
        for name, suite in manifest.items():
            if suite["kind"] != "external":
                self.assertEqual(listing.count(f": keel_dwu_{name}\n"), 1, listing)
        self.run_command("ctest", "--test-dir", self.build, "--output-on-failure",
                         "--no-tests=error", "-R", "^keel_dwu_manifest$")

    def test_subdirectory_entry_point(self):
        self.configure(f'add_subdirectory("{MODULE.parent.as_posix()}" dwu-tests)')
        self.assertIn("matches 3", self.audit())

    def test_missing_registration(self):
        self.configure('add_test(NAME keel_dwu_101 COMMAND "${CMAKE_COMMAND}" -E true)\n'
                       'add_test(NAME keel_dwu_manifest COMMAND "${CMAKE_COMMAND}" -E true)')
        self.assertIn("missing=['keel_dwu_102']", self.audit(ok=False))

    def test_duplicate_registration_across_directories(self):
        subdir = self.source / "duplicate"
        subdir.mkdir()
        (subdir / "CMakeLists.txt").write_text(
            'add_test(NAME keel_dwu_101 COMMAND "${CMAKE_COMMAND}" -E true)\n', encoding="utf-8")
        self.configure(suffix="add_subdirectory(duplicate)")
        self.assertIn("duplicates=['keel_dwu_101']", self.audit(ok=False))

    def test_duplicate_module_include_fails_configuration(self):
        output = self.configure(suffix=f'include("{MODULE.as_posix()}")', ok=False)
        self.assertIn("already exists", output)

    def test_zero_ctest_inventory(self):
        self.configure("")
        self.assertIn("zero tests", self.audit(ok=False))

    def test_disabled_and_unexpected_registration(self):
        self.configure(suffix='set_tests_properties(keel_dwu_102 PROPERTIES DISABLED TRUE)\n'
                       'add_test(NAME keel_dwu_999 COMMAND "${CMAKE_COMMAND}" -E true)')
        output = self.audit(ok=False)
        self.assertIn("disabled=['keel_dwu_102']", output)
        self.assertIn("unexpected=['keel_dwu_999']", output)

    def test_missing_manifest_suite(self):
        del self.suites["102"]
        self.write_manifest()
        self.assertIn("unlisted=['102']", self.configure(ok=False))

    def test_duplicate_manifest_key(self):
        self.manifest.write_text('{"101": {}, "101": {}}', encoding="utf-8")
        self.assertIn("duplicate manifest key: 101", self.configure(ok=False))

    def test_empty_manifest(self):
        self.suites.clear()
        self.write_manifest()
        self.assertIn("empty or invalid", self.configure(ok=False))

    def test_missing_runner(self):
        (self.source / "tests/dwu/102/run.sh").unlink()
        self.assertIn("missing or unsafe suite file", self.configure(ok=False))

    def test_runner_failure_and_zero_test_pass_fail_ctest(self):
        for script, diagnostic in (("exit 7\n", ""), ('echo "Ran 0 tests in 0.000s"\n', "zero-test pass")):
            with self.subTest(script=script):
                (self.source / "tests/dwu/101/run.sh").write_text(script, encoding="utf-8")
                self.configure()
                output = self.run_command("ctest", "--test-dir", self.build, "--output-on-failure",
                                          "-R", "^keel_dwu_101$", ok=False)
                self.assertIn("0% tests passed", output)
                self.assertIn(diagnostic, output)

    def test_empty_unittest_discovery_fails(self):
        base = self.source / "tests/dwu/101"
        (base / "test_empty.py").write_text("# No test cases.\n", encoding="utf-8")
        self.suites["101"] = {"kind": "unittest", "files": ["test_empty.py"]}
        self.write_manifest()
        self.configure()
        output = self.run_command("ctest", "--test-dir", self.build, "--output-on-failure",
                                  "-R", "^keel_dwu_101$", ok=False)
        self.assertIn("zero-test pass", output)

    def test_filter_selecting_no_tests_fails_with_explicit_policy(self):
        self.configure()
        self.run_command("ctest", "--test-dir", self.build, "-R", "no_such_suite",
                         "--no-tests=error", ok=False)

    def test_unconfigured_build_fails(self):
        self.assertIn("missing CTest inventory", self.audit(ok=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
