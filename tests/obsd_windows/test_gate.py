"""Registration regressions use real CTest inventories and JUnit reports."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import gate


class GateTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="obsd-registration-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.build = self.root / "build"

    def command(self, *args):
        result = subprocess.run([str(arg) for arg in args], capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def configure(self, body):
        (self.root / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 3.23)\n'
            'project(gate_regression NONE)\nenable_testing()\n' + body, encoding="utf-8")
        self.command("cmake", "-S", self.root, "-B", self.build)

    def test_real_standalone_registration(self):
        self.command("cmake", "-S", Path(__file__).parent, "-B", self.build,
                     f"-DKOVA_EXECUTABLE={sys.executable}",
                     f"-DKEEL_OBSD_EXECUTABLE={sys.executable}")
        listing = self.command("ctest", "--test-dir", self.build, "-C", "Release", "--show-only=json-v1")
        tests = json.loads(listing)["tests"]
        gate.check_inventory(tests, require_windows=sys.platform == "win32")
        self.assertEqual([test["name"] for test in tests], [gate.NAME])

        # Regress missing, duplicate, disabled, unrelated/no-op, and non-native
        # registrations using the command CMake actually generated.
        variants = [([], "exactly one"), (tests + tests, "exactly one")]
        disabled = copy.deepcopy(tests)
        disabled[0]["properties"].append({"name": "DISABLED", "value": True})
        variants.append((disabled, "disabled"))
        noop = copy.deepcopy(tests)
        noop[0]["command"] = ["cmake", "-E", "true"]
        variants.append((noop, "suite runner"))
        for inventory, diagnostic in variants:
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(ValueError, diagnostic):
                    gate.check_inventory(inventory)
        nonnative = copy.deepcopy(tests)
        nonnative[0]["command"] = [arg for arg in nonnative[0]["command"]
                                  if arg != "--require-windows"]
        with self.assertRaisesRegex(ValueError, "native Windows requirement"):
            gate.check_inventory(nonnative, require_windows=True)

    def test_shared_build_include(self):
        module = Path(__file__).with_name("register.cmake").resolve().as_posix()
        (self.root / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 3.23)\n'
            'project(parent LANGUAGES C CXX)\nenable_testing()\n'
            f'include("{module}")\n', encoding="utf-8")
        self.command("cmake", "-S", self.root, "-B", self.build,
                     f"-DKOVA_EXECUTABLE={sys.executable}",
                     f"-DKEEL_OBSD_EXECUTABLE={sys.executable}")
        listing = self.command("ctest", "--test-dir", self.build, "-C", "Release", "--show-only=json-v1")
        gate.check_inventory(json.loads(listing)["tests"])

    def test_real_ctest_execution_reports(self):
        python = Path(sys.executable).as_posix()
        for name, code, properties, diagnostic in (
                (gate.NAME, f"print({gate.COMPLETION!r})", "", None),
                (gate.NAME, "pass", "", "did not report completed"),
                (gate.NAME, f"print({gate.COMPLETION!r}); raise SystemExit(1)", "", "failed"),
                (gate.NAME, "raise SystemExit(77)", "SKIP_RETURN_CODE 77", "skipped"),
                (gate.NAME, "pass", "DISABLED TRUE", "skipped"),
                ("unrelated", "pass", "", "exactly one")):
            with self.subTest(properties=properties, code=code, name=name):
                self.configure(f'add_test(NAME {name} COMMAND "{python}" -c "{code}")\n'
                               f'set_tests_properties({name} PROPERTIES TIMEOUT 10 {properties})\n')
                report = self.root / "report.xml"
                subprocess.run(["ctest", "--test-dir", str(self.build), "--output-junit", str(report)],
                               capture_output=True, text=True, timeout=30)
                if diagnostic:
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        gate.check_report(report)
                else:
                    gate.check_report(report)
                    with self.assertRaisesRegex(ValueError, "did not report completed"):
                        gate.check_report(report, require_windows=True)

    def test_empty_inventory_fails_gate(self):
        self.configure("")
        result = subprocess.run([sys.executable, "-B", str(Path(gate.__file__)),
                                 "--build-dir", str(self.build)],
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)

    def test_windows_acceptance_cannot_run_on_posix(self):
        if sys.platform == "win32":
            return
        for script, args in (("gate.py", ["--build-dir", str(self.build)]),
                             ("run_tests.py", ["missing-probe", "missing-openssl"])):
            with self.subTest(script=script):
                result = subprocess.run([sys.executable, "-B",
                                         str(Path(__file__).with_name(script)),
                                         *args, "--require-windows"],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2)
                self.assertIn("requires native Windows execution", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
