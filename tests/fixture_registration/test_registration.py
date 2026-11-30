"""Exercise stdlib fixture registration through a real CMake/CTest project."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
MODULE = Path(__file__).with_name("register.cmake")
FIXTURES = (
    "std_core_backend_demo",
    "std_ergonomics_demo",
    "std_net_demo",
    "std_services_demo",
)


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="fixture registration ")
        self.addCleanup(self.temporary.cleanup)
        self.source = Path(self.temporary.name) / "source with spaces"
        self.build = Path(self.temporary.name) / "build with spaces"
        self.source.mkdir()
        self.compiler = self.source / "fake keelc"
        self.compiler.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import sys\n"
            "source = Path(sys.argv[2])\n"
            "sys.stdout.write(source.stem + ' PASS\\n')\n",
            encoding="utf-8",
        )
        self.compiler.chmod(0o755)
        self.fixture_dir = self.source / "tests/fixtures"
        self.fixture_dir.mkdir(parents=True)
        for fixture in FIXTURES:
            (self.fixture_dir / f"{fixture}.keel").write_text("fixture\n", encoding="utf-8")
            (self.fixture_dir / f"{fixture}.stdout").write_text(
                f"{fixture} PASS\n", encoding="utf-8")

    def run_command(self, *command, ok=True):
        result = subprocess.run(
            [str(arg) for arg in command],
            text=True,
            capture_output=True,
        )
        output = result.stdout + result.stderr
        if ok:
            self.assertEqual(result.returncode, 0, output)
        else:
            self.assertNotEqual(result.returncode, 0, output)
        return output

    def configure(self, registrations=None, compiler="explicit", ok=True):
        if registrations is None:
            registrations = f'include("{MODULE.as_posix()}")'
        if compiler == "explicit":
            compiler_setup = (
                f'set(FIXTURE_REGISTRATION_COMPILER "{self.compiler.as_posix()}")\n'
            )
        elif compiler == "fallback":
            compiler_setup = f'set(_keel_public_exe "{self.compiler.as_posix()}")\n'
        else:
            compiler_setup = ""
        (self.source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.20)\n"
            "project(fixture_registration NONE)\n"
            "enable_testing()\n"
            f'set(FIXTURE_REGISTRATION_SOURCE_DIR "{self.source.as_posix()}")\n'
            f"{compiler_setup}{registrations}\n",
            encoding="utf-8",
        )
        return self.run_command("cmake", "-S", self.source, "-B", self.build, ok=ok)

    def ctest(self, *arguments, ok=True):
        return self.run_command("ctest", "--test-dir", self.build,
                                "--output-on-failure", *arguments, ok=ok)

    def test_all_four_demos_are_registered_and_pass(self):
        self.configure()
        listing = self.run_command("ctest", "--test-dir", self.build, "-N")
        self.assertIn("Total Tests: 4", listing)
        for fixture in FIXTURES:
            self.assertEqual(listing.count(f": keel_fixture_{fixture}\n"), 1, listing)
        output = self.ctest("-V", "--no-tests=error")
        self.assertIn("100% tests passed", output)
        for fixture in FIXTURES:
            self.assertIn(
                f"fixture registration {fixture}: stdout matches {fixture}.stdout", output)

    def test_subdirectory_entry_point(self):
        self.configure(f'add_subdirectory("{MODULE.parent.as_posix()}" fixture-registration)')
        listing = self.run_command("ctest", "--test-dir", self.build, "-N")
        self.assertIn("Total Tests: 4", listing)

    def test_duplicate_inclusion_is_idempotent(self):
        self.configure(
            f'include("{MODULE.as_posix()}")\n'
            f'include("{MODULE.as_posix()}")\n'
            f'add_subdirectory("{MODULE.parent.as_posix()}" fixture-registration)')
        listing = self.run_command("ctest", "--test-dir", self.build, "-N")
        self.assertIn("Total Tests: 4", listing)

    def test_root_compiler_variable_fallback(self):
        self.configure(compiler="fallback")
        output = self.ctest("-V", "--no-tests=error")
        self.assertIn("100% tests passed", output)

    def test_standalone_project_entry_point(self):
        expected_compiler = self.source / "expected compiler"
        expected_compiler.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import sys\n"
            "source = Path(sys.argv[2])\n"
            "sys.stdout.buffer.write(source.with_suffix('.stdout').read_bytes())\n",
            encoding="utf-8",
        )
        expected_compiler.chmod(0o755)
        build = Path(self.temporary.name) / "standalone build"
        self.run_command(
            "cmake", "-S", MODULE.parent, "-B", build,
            f"-DKEELC_BIN={expected_compiler.as_posix()}")
        listing = self.run_command("ctest", "--test-dir", build, "-N")
        self.assertIn("Total Tests: 4", listing)
        output = self.run_command("ctest", "--test-dir", build,
                                  "--output-on-failure", "--no-tests=error")
        self.assertIn("100% tests passed", output)

    def test_fixture_filter_runs_one_case(self):
        self.configure()
        output = self.ctest("-V", "-R", "^keel_fixture_std_net_demo$")
        self.assertIn("100% tests passed", output)
        self.assertIn("std_net_demo PASS", output)

    def test_compiler_failure_fails_the_case(self):
        self.configure()
        self.compiler.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "print('broken fixture')\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        output = self.ctest("-V", "-R", "^keel_fixture_std_services_demo$", ok=False)
        self.assertIn("compiler exited 7", output)
        self.assertIn("broken fixture", output)
        self.assertIn("0% tests passed", output)

    def test_stdout_mismatch_fails_the_case(self):
        self.configure()
        (self.fixture_dir / "std_ergonomics_demo.stdout").write_text(
            "changed expected output\n", encoding="utf-8")
        output = self.ctest("-V", "-R", "^keel_fixture_std_ergonomics_demo$", ok=False)
        self.assertIn(
            "stdout does not match std_ergonomics_demo.stdout", output)
        self.assertIn("0% tests passed", output)

    def test_cases_isolate_cache_and_temp_files(self):
        self.compiler.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import os\n"
            "import sys\n"
            "source = Path(sys.argv[2])\n"
            "assert Path(os.environ['TMPDIR']) != Path(os.environ['KEEL_LOCAL_CACHE_DIR'])\n"
            "assert Path(os.environ['KEEL_GLOBAL_CACHE_DIR']).is_relative_to(os.environ['TMPDIR'])\n"
            "assert Path(os.environ['KEEL_CACHE_DIR']).is_relative_to(os.environ['TMPDIR'])\n"
            "assert Path(os.environ['KEEL_LOCAL_CACHE_DIR']).is_dir()\n"
            "(Path(os.environ['KEEL_LOCAL_CACHE_DIR']) / 'marker').write_text('private')\n"
            "sys.stdout.write(source.stem + ' PASS\\n')\n",
            encoding="utf-8",
        )
        self.configure()
        self.ctest("-V", "--no-tests=error")
        self.assertFalse((self.source / ".keel-cache").exists())
        self.assertFalse((self.source / "tests/fixtures/.keel-cache").exists())

    def test_missing_compiler_executable_fails_the_case(self):
        self.configure()
        self.compiler.unlink()
        output = self.ctest("-V", "-R", "^keel_fixture_std_core_backend_demo$", ok=False)
        self.assertIn("could not execute compiler", output)
        self.assertIn("0% tests passed", output)

    def test_missing_compiler_variable_is_configuration_error(self):
        output = self.configure(compiler="missing", ok=False)
        self.assertIn("FIXTURE_REGISTRATION_COMPILER", output)

    def test_each_fixture_has_source_and_expected_output(self):
        for fixture in FIXTURES:
            self.assertTrue((ROOT / f"tests/fixtures/{fixture}.keel").is_file())
            self.assertTrue((ROOT / f"tests/fixtures/{fixture}.stdout").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
