"""Exercise kova depfiles through a standalone CMake+Ninja build."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
COMPILER = os.environ.get("KEELC_BIN", ROOT / "build" / f"kova{EXE_SUFFIX}")


class CMakeDepfileIncrementalTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kova depfile ")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.build_dir = self.work / "build"
        self.output = self.build_dir / f"app{EXE_SUFFIX}"
        self.depfile = self.build_dir / f"{self.output.name}.d"
        self.invocations = self.build_dir / "invocations.txt"
        self.compiler = Path(shutil.which(COMPILER) or COMPILER).resolve()
        self.assertTrue(self.compiler.is_file(), f"Set KEELC_BIN to kova: {self.compiler}")
        self.cmake = shutil.which("cmake")
        self.ninja = shutil.which("ninja")
        self.assertTrue(self.cmake and self.ninja, "CMake and Ninja are required")
        std = Path(os.environ.get("KOVA_STD_DIR") or os.environ.get("KEEL_STD_DIR") or ROOT / "std")
        opaque = Path("internal/opaque/opaque.keel")
        (self.work / "std" / opaque.parent).mkdir(parents=True)
        shutil.copyfile(std / opaque, self.work / "std" / opaque)
        self.env = {
            **os.environ,
            "KOVA_STD_DIR": str(self.work / "std"),
            "KEEL_STD_DIR": str(self.work / "std"),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_NO_CACHE": "1",
        }

    def write(self, relative, source):
        path = self.work / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def edit(self, path, source):
        previous = path.stat().st_mtime_ns
        path.write_text(source, encoding="utf-8")
        stamp = max(time.time_ns(), previous + 1_000_000, self.output.stat().st_mtime_ns + 1_000_000)
        os.utime(path, ns=(stamp, stamp))
        self.assertGreater(path.stat().st_mtime_ns, previous)

    def run_command(self, *args, status=0):
        result = subprocess.run(
            args, cwd=self.work, env=self.env, capture_output=True, text=True, timeout=120,
        )
        log = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, f"{args}\n{log}")
        return log

    def build(self, count):
        log = self.run_command(self.cmake, "--build", self.build_dir)
        self.assertEqual(self.invocations.read_text(encoding="utf-8").splitlines(), ["build"] * count, log)
        return log

    def assert_no_rebuild(self, count):
        before = self.output.stat().st_mtime_ns
        self.assertIn("ninja: no work to do", self.build(count))
        self.assertEqual(self.output.stat().st_mtime_ns, before)

    def test_ninja_rebuilds_only_the_current_import_closure(self):
        self.write("main.keel", "import dep_a.{answer}\nimport std.internal.opaque\n"
                                "fn main() -> i64 { return answer() }\n")
        dep_a = self.write("dep_a.keel", "package dep_a\nimport dep_b.{value}\n"
                                         "pub fn answer() -> i64 { return value() }\n")
        dep_b = self.write("dep_b.keel", "package dep_b\npub fn value() -> i64 { return 11 }\n")
        unused = [self.write(f"std/{module}/unused.keel", f"package std.{module}\n")
                  for module in ("http", "sql")]
        self.write("record.cmake", 'file(APPEND "${LOG}" "build\\n")\n')
        self.write("CMakeLists.txt", """\
cmake_minimum_required(VERSION 3.20)
project(kova_depfile NONE)
set(entry "${CMAKE_CURRENT_SOURCE_DIR}/main.keel")
set(output "${CMAKE_CURRENT_BINARY_DIR}/app${host_exe_suffix}")
add_custom_command(
    OUTPUT "${output}"
    COMMAND "${compiler}" build "${entry}" -o "${output}" --emit-depfile "${output}.d"
    COMMAND "${CMAKE_COMMAND}" "-DLOG=${CMAKE_CURRENT_BINARY_DIR}/invocations.txt"
        -P "${CMAKE_CURRENT_SOURCE_DIR}/record.cmake"
    DEPFILE "${output}.d"
    DEPENDS "${entry}"
    VERBATIM)
add_custom_target(program ALL DEPENDS "${output}")
""")
        self.run_command(self.cmake, "-S", self.work, "-B", self.build_dir, "-G", "Ninja",
                         f"-DCMAKE_MAKE_PROGRAM={Path(self.ninja).as_posix()}",
                         f"-Dcompiler={self.compiler.as_posix()}", f"-Dhost_exe_suffix={EXE_SUFFIX}")

        self.build(1)
        self.assertTrue(self.output.is_file())
        self.assertTrue(self.depfile.is_file())
        self.run_command(self.output, status=11)
        rule = self.depfile.read_text(encoding="utf-8")
        for expected in ("dep_a.keel", "dep_b.keel", "std/internal/opaque/opaque.keel"):
            self.assertIn(expected, rule)
        for path in unused:
            self.assertNotIn(path.relative_to(self.work).as_posix(), rule)

        self.assert_no_rebuild(1)
        for path in unused:
            self.edit(path, path.read_text(encoding="utf-8") + "// unimported edit\n")
        self.assert_no_rebuild(1)

        self.edit(dep_b, "package dep_b\npub fn value() -> i64 { return 22 }\n")
        self.build(2)
        self.run_command(self.output, status=22)

        self.edit(dep_a, "package dep_a\npub fn answer() -> i64 { return 33 }\n")
        self.build(3)
        self.run_command(self.output, status=33)
        self.assertNotIn(dep_b.name, self.depfile.read_text(encoding="utf-8"))

        self.edit(dep_b, "package dep_b\npub fn value() -> i64 { return 44 }\n")
        self.assert_no_rebuild(3)


class KovaDepfileConfigurationTest(unittest.TestCase):
    def test_opt_in_keeps_bootstrap_and_default_globs(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        self.assertRegex(cmake, r'option\(KOVA_USE_EXACT_DEPFILE "[^"]+" OFF\)')
        self.assertIn('message(FATAL_ERROR "KOVA_USE_EXACT_DEPFILE requires a Ninja generator")', cmake)
        self.assertIn('set(depfile_arg --emit-depfile "${depfile}" PARENT_SCOPE)', cmake)
        self.assertIn('set(depfile_keyword DEPFILE "${depfile}" PARENT_SCOPE)', cmake)

        bootstrap = cmake.split('OUTPUT "${_keel_stage1_exe}"', 1)[1].split("endif()", 1)[0]
        self.assertIn("${_keel_bootstrap_source_deps}", bootstrap)
        self.assertNotIn("${depfile_arg}", bootstrap)
        self.assertIn("if(KOVA_USE_EXACT_DEPFILE AND compiler STREQUAL _keel_public_exe)", cmake)

        runtime = cmake.split("foreach(piece IN ITEMS", 1)[1].split("endforeach()", 1)[0]
        self.assertIn('set(source_deps ${_kova_rt_sources} "${_kova_rt_source_manifest}")', runtime)
        self.assertIn('if(KOVA_USE_EXACT_DEPFILE)\n            set(source_deps "${piece}")', runtime)
        self.assertIn('DEPENDS "${_keel_stage1_exe}" ${source_deps}', runtime)
        self.assertIn("${depfile_arg}", runtime)
        self.assertIn("${depfile_keyword}", runtime)

        settings = cmake.split("set(_keel_stage1_test_source_deps", 1)[1].split(
            "if(KEEL_CACHE_STAGE1_OBJECTS)", 1)[0]
        default, exact = settings.split("if(KOVA_USE_EXACT_DEPFILE)")
        self.assertIn("${_keel_bootstrap_source_deps} ${_keel_stage1_test_bundled_sources}", default)
        self.assertIn("set(_keel_stage2_source_deps ${_keel_bootstrap_source_deps})", default)
        self.assertNotIn("${_keel_bootstrap_source_deps}", exact)
        self.assertNotIn("${_keel_stage1_test_bundled_sources}", exact)
        self.assertIn('set(_keel_self_hosted_compiler_deps "${_keel_public_exe}")', exact)
        for output, sources in (("_keel_stage1_test_exe", "_keel_stage1_test_source_deps"),
                                ("_keel_scalar_stage2", "_keel_stage2_source_deps")):
            with self.subTest(output=output):
                edge = cmake.split(f'OUTPUT "${{{output}}}"', 1)[1].split("\n)", 1)[0]
                self.assertIn(f"${{{sources}}}", edge)
                self.assertIn("${depfile_arg}", edge)
                self.assertIn("${depfile_keyword}", edge)
                self.assertNotIn("${_keel_bootstrap_source_deps}", edge)
                self.assertNotIn("${_keel_stage1_test_bundled_sources}", edge)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        COMPILER = sys.argv.pop(1)
    unittest.main()
