"""Exercise kova depfiles through a standalone CMake+Ninja build."""

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
COMPILER = os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE_SUFFIX}")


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
        self.assertTrue(self.compiler.is_file(), f"Set KOVA_BIN to kova: {self.compiler}")
        self.cmake = shutil.which("cmake")
        if not self.cmake:
            self.skipTest("cmake not available")
        ninja = os.environ.get("KOVA_TEST_NINJA")
        if ninja:
            candidate = Path(ninja)
            if not candidate.is_absolute():
                candidate = Path(shutil.which(ninja) or ninja)
        else:
            candidate = Path(shutil.which("ninja") or "")
        if not candidate.is_file():
            self.skipTest("ninja not available")
        self.ninja = candidate.resolve()
        fixture = Path("depfile/depfile.kova")
        (self.work / "std" / fixture.parent).mkdir(parents=True)
        (self.work / "std" / fixture).write_text(
            "package std.depfile\npub struct Marker { value: i64 }\n", encoding="utf-8",
        )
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
        output = self.output.stat().st_mtime_ns if self.output.exists() else 0
        newest = max(previous, output)
        path.write_text(source, encoding="utf-8")
        stamp = max(time.time_ns(), newest + 2_000_000_000)
        observed = -1
        for _ in range(8):
            os.utime(path, ns=(stamp, stamp))
            observed = path.stat().st_mtime_ns
            if observed > newest:
                break
            stamp += 1_000_000_000
            time.sleep(1.0)
        self.assertGreater(observed, newest)

    def write_exact_project(self):
        self.write("record.cmake", 'file(APPEND "${LOG}" "build\\n")\n')
        self.write("CMakeLists.txt", """\
cmake_minimum_required(VERSION 3.20)
project(kova_depfile NONE)
set(entry "${CMAKE_CURRENT_SOURCE_DIR}/main.kova")
set(output "${CMAKE_CURRENT_BINARY_DIR}/app${host_exe_suffix}")
file(GLOB_RECURSE sources CONFIGURE_DEPENDS RELATIVE "${CMAKE_CURRENT_SOURCE_DIR}"
    "${CMAKE_CURRENT_SOURCE_DIR}/*.kova")
list(SORT sources)
string(REPLACE ";" "\\n" membership "${sources}")
set(membership "${membership}\\n")
string(SHA256 membership_hash "${membership}")
add_custom_command(
    OUTPUT "${output}"
    COMMAND "${compiler}" build "${entry}" -o "${output}" --emit-depfile "${output}.d" ${build_args}
    COMMAND "${python_executable}" "${rewriter}" --membership-hash "${membership_hash}"
        "${output}.d" "${output}"
    COMMAND "${CMAKE_COMMAND}" "-DLOG=${CMAKE_CURRENT_BINARY_DIR}/invocations.txt"
        -P "${CMAKE_CURRENT_SOURCE_DIR}/record.cmake"
    DEPFILE "${output}.d"
    DEPENDS "${entry}" "${rewriter}"
    VERBATIM)
add_custom_target(program ALL DEPENDS "${output}")
""")

    def configure_exact_project(self, *options):
        self.run_command(self.cmake, "-S", self.work, "-B", self.build_dir, "-G", "Ninja",
                         f"-DCMAKE_MAKE_PROGRAM={self.ninja.as_posix()}",
                         f"-Dcompiler={self.compiler.as_posix()}", f"-Dhost_exe_suffix={EXE_SUFFIX}",
                         f"-Dpython_executable={Path(sys.executable).as_posix()}",
                         f"-Drewriter={(ROOT / 'cmake' / 'rewrite_kova_depfile.py').as_posix()}",
                         *options)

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
        if "ninja: no work to do" not in log:
            output_mtime = self.output.stat().st_mtime_ns
            for path in self.work.rglob("*.kova"):
                if path.stat().st_mtime_ns > output_mtime:
                    os.utime(path, ns=(output_mtime, output_mtime))
        return log

    def assert_no_rebuild(self, count):
        before = self.output.stat().st_mtime_ns
        self.assertIn("ninja: no work to do", self.build(count))
        self.assertEqual(self.output.stat().st_mtime_ns, before)

    def test_private_body_edit_reuses_other_cgus(self):
        self.env.update(KEEL_NO_CACHE="0", KEEL_CGU_COUNT="4", KEEL_CGU_CACHE="1",
                        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
                        KEEL_NOOP_FASTPATH="0", KEEL_GLOBAL_CACHE_DIR=str(self.work / "cache"))
        self.write("main.kova", "import alpha.{answer}\nimport beta.{extra}\n"
                                "fn main() -> i64 { return answer() + extra() }\n")
        alpha_source = ("package alpha\nfn private_value() -> i64 { return 11 }\n"
                        "pub fn answer() -> i64 { return private_value() }\n")
        alpha = self.write("alpha.kova", alpha_source)
        self.write("beta.kova", "package beta\npub fn extra() -> i64 { return 10 }\n")
        self.write_exact_project()
        self.configure_exact_project("-Dbuild_args=--opt=0;--timings;--format=json")

        def build_stats(invocations):
            log = self.build(invocations)
            records = [json.loads(line) for line in log.splitlines() if line.startswith("{")]
            stats, = [record for record in records if "cgu_misses" in record]
            return stats["cgu_hits"], stats["cgu_misses"]

        self.assertEqual(build_stats(1), (0, 4))
        self.run_command(self.output, status=21)
        self.edit(alpha, alpha_source.replace("return 11", "return 22"))
        self.assertEqual(build_stats(2), (3, 1))
        self.run_command(self.output, status=32)
        self.assert_no_rebuild(2)

    def test_ninja_rebuilds_only_the_current_import_closure(self):
        self.write("main.kova", "import dep_a.{answer}\nimport std.depfile\n"
                                "fn main() -> i64 { return answer() }\n")
        dep_a = self.write("dep_a.kova", "package dep_a\nimport dep_b.{value}\n"
                                         "pub fn answer() -> i64 { return value() }\n")
        dep_b = self.write("dep_b.kova", "package dep_b\npub fn value() -> i64 { return 11 }\n")
        unused = [self.write(f"std/{module}/unused.kova", f"package std.{module}\n")
                  for module in ("http", "sql")]
        self.write_exact_project()
        self.configure_exact_project()

        self.build(1)
        self.assertTrue(self.output.is_file())
        self.assertTrue(self.depfile.is_file())
        self.run_command(self.output, status=11)
        rule = self.depfile.read_text(encoding="utf-8")
        for expected in ("dep_a.kova", "dep_b.kova", "std/depfile/depfile.kova"):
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

    def test_membership_hash_tracks_shadowing_source_add_and_remove(self):
        self.write("main.kova", "import std.shadow.{answer}\nfn main() -> i64 { return answer() }\n")
        flat = self.write("std/shadow.kova", "package std.shadow\n"
                                             "pub fn answer() -> i64 { return 11 }\n")
        unused = self.write("std/unused.kova", "package std.unused\n")
        self.write_exact_project()
        self.configure_exact_project()

        self.build(1)
        self.run_command(self.output, status=11)
        self.assertIn(flat.relative_to(self.work).as_posix(),
                      self.depfile.read_text(encoding="utf-8"))

        self.edit(unused, "package std.unused\n// unimported edit\n")
        self.assert_no_rebuild(1)

        nested = self.write("std/shadow/shadow.kova", "package std.shadow\n"
                                                       "pub fn answer() -> i64 { return 22 }\n")
        self.build(2)
        self.run_command(self.output, status=22)
        rule = self.depfile.read_text(encoding="utf-8")
        self.assertIn(nested.relative_to(self.work).as_posix(), rule)
        self.assertNotIn(flat.relative_to(self.work).as_posix(), rule)

        nested.unlink()
        self.build(3)
        self.run_command(self.output, status=11)
        rule = self.depfile.read_text(encoding="utf-8")
        self.assertIn(flat.relative_to(self.work).as_posix(), rule)
        self.assertNotIn(nested.relative_to(self.work).as_posix(), rule)
        self.assert_no_rebuild(3)


class KovaDepfileConfigurationTest(unittest.TestCase):
    def configure_repo(self, generator, *options, cgu_count=None, invalid_count=False):
        cmake = shutil.which("cmake")
        if not cmake:
            self.skipTest("cmake not available")
        if generator.startswith("Ninja"):
            tool = shutil.which(os.environ.get("KOVA_TEST_NINJA") or "ninja")
        else:
            tool = shutil.which("nmake" if os.name == "nt" else "make")
        if not tool:
            self.skipTest(f"build tool for {generator} not available")
        with tempfile.TemporaryDirectory(prefix="kova configure ") as directory:
            work = Path(directory)
            rsp = work / "backend.rsp"
            # Only configure runs here. Supply the host shim index the probe reads.
            checker = runpy.run_path(str(ROOT / "cmake" / "check_bootstrap_host_shims.py"))
            symbols = sorted(checker["HOST_SHIMS"])
            index = len(symbols).to_bytes(4, "big") + bytes(4 * len(symbols))
            index += b"\0".join(symbols) + b"\0"
            member = f"{'/':<16}{0:<12}{0:<6}{0:<6}{644:<8}{len(index):<10}`\n".encode("ascii")
            archive = work / "backend.a"
            archive.write_bytes(b"!<arch>\n" + member + index + b"\n" * (len(index) % 2))
            rsp.write_text(f'"{archive.as_posix()}"\n', encoding="utf-8")
            env = os.environ.copy()
            env.pop("KEEL_CGU_COUNT", None)
            if cgu_count is not None:
                env["KEEL_CGU_COUNT"] = cgu_count
            result = subprocess.run(
                [cmake, "-S", ROOT, "-B", work / "build", "-G", generator,
                 f"-DCMAKE_MAKE_PROGRAM={tool}", "-DKEEL_BOOTSTRAP_FROM_SEED=OFF",
                 f"-DKOVA_BOOTSTRAP={sys.executable}", f"-DKEEL_BOOTSTRAP_BACKEND_RSP={rsp}",
                 *options],
                env=env, capture_output=True, text=True, timeout=120,
            )
            output = result.stdout + result.stderr
            if invalid_count:
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("KOVA_BOOTSTRAP_CGU_COUNT must be an integer from 1 to 64 or auto", output)
                return
            self.assertEqual(result.returncode, 0, output)
            return (work / "build" / "CMakeCache.txt").read_text(encoding="utf-8").splitlines()

    def test_ninja_defaults_to_exact_depfiles_and_four_cgus(self):
        for generator in ("Ninja", "Ninja Multi-Config"):
            with self.subTest(generator=generator):
                cache = self.configure_repo(generator)
                self.assertIn("KOVA_USE_EXACT_DEPFILE:BOOL=ON", cache)
                self.assertIn("KOVA_BOOTSTRAP_CGU_COUNT:STRING=4", cache)

    def test_ninja_allows_opt_out_and_reads_cgu_environment(self):
        cache = self.configure_repo("Ninja", "-DKOVA_USE_EXACT_DEPFILE=OFF", cgu_count="8")
        self.assertIn("KOVA_USE_EXACT_DEPFILE:BOOL=OFF", cache)
        self.assertIn("KOVA_BOOTSTRAP_CGU_COUNT:STRING=8", cache)

    def test_makefiles_default_off_and_explicit_cgu_count_takes_precedence(self):
        generator = "NMake Makefiles" if os.name == "nt" else "Unix Makefiles"
        cache = self.configure_repo(generator, "-DKOVA_BOOTSTRAP_CGU_COUNT=8", cgu_count="4")
        self.assertIn("KOVA_USE_EXACT_DEPFILE:BOOL=OFF", cache)
        self.assertIn("KOVA_BOOTSTRAP_CGU_COUNT:STRING=8", cache)

    def test_bootstrap_cgu_count_rejects_invalid_values(self):
        for count in ("0", "-1", "01", "65", "999", "9223372036854775808", "Auto"):
            with self.subTest(count=count):
                self.configure_repo("Ninja", cgu_count=count, invalid_count=True)

    def test_bootstrap_cgu_count_accepts_endpoints_and_auto(self):
        for count in ("1", "64", "auto"):
            with self.subTest(count=count):
                cache = self.configure_repo("Ninja", cgu_count=count)
                self.assertIn(f"KOVA_BOOTSTRAP_CGU_COUNT:STRING={count}", cache)

    def test_exact_edges_keep_legacy_fallbacks(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        self.assertIn('message(FATAL_ERROR "KOVA_USE_EXACT_DEPFILE requires a Ninja generator")', cmake)
        self.assertIn('set(depfile_arg --emit-depfile "${depfile}" PARENT_SCOPE)', cmake)
        self.assertIn('set(depfile_keyword DEPFILE "${depfile}" PARENT_SCOPE)', cmake)

        helper = cmake.split("function(keel_source_membership_hash result)", 1)[1].split(
            "endfunction()", 1)[0]
        self.assertIn("list(SORT paths)", helper)
        self.assertIn('string(REPLACE ";" "\\n" contents "${paths}")', helper)
        self.assertIn('string(SHA256 hash "${contents}")', helper)
        self.assertNotIn("file(WRITE", helper)

        membership = cmake.split("set(_kova_rt_source_membership_args)\n", 1)[1].split(
            "\nendif()", 1)[0]
        self.assertIn(
            "set(_kova_rt_exact_depfile ${KOVA_USE_EXACT_DEPFILE}) "
            "if(_keel_seed_fs_cache_inputs AND NOT KEEL_PREBUILT_STAGE1_COMPILER) "
            "set(_kova_rt_exact_depfile OFF) endif()",
            " ".join(cmake.split()),
        )
        self.assertIn("if(_kova_rt_exact_depfile)", membership)
        self.assertIn("keel_source_membership_hash(_kova_rt_source_membership_hash", membership)
        self.assertIn("keel_source_membership_hash(_keel_stage_source_membership_hash", cmake)
        self.assertNotIn("file(WRITE", membership)
        self.assertNotIn(".source-membership", cmake)

        bootstrap = cmake.split('OUTPUT "${_keel_stage1_exe}"', 1)[1].split("endif()", 1)[0]
        self.assertIn("${_keel_stage1_source_deps}", bootstrap)
        self.assertIn('"KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"', bootstrap)
        self.assertIn("${_keel_bootstrap_depfile_arg}", bootstrap)
        self.assertIn("${_keel_bootstrap_depfile_keyword}", bootstrap)
        self.assertIn(
            "set(_keel_stage1_source_deps ${_keel_bootstrap_source_deps} ${_kova_rt_sources})",
            cmake,
        )

        runtime = cmake.split("foreach(piece IN ITEMS", 1)[1].split("endforeach()", 1)[0]
        fallback, exact_runtime = runtime.split("if(_kova_rt_exact_depfile)")
        self.assertIn(
            'set(source_deps ${_kova_rt_sources} "${_kova_rt_source_manifest}" "${_keel_runtime-core_cache_manifest}")',
            fallback,
        )
        self.assertIn(
            'set(source_deps "${piece}" "${_keel_rewrite_depfile}" "${_keel_runtime-core_cache_manifest}")',
            exact_runtime,
        )
        self.assertIn("${_kova_rt_source_membership_args}", runtime)
        self.assertIn("${rewrite}", runtime)
        runtime_depends = " ".join(runtime.split())
        self.assertIn(
            'DEPENDS "${_keel_runtime_compiler}" "${_keel_backend_rsp}" '
            '${_keel_prebuilt_backend_inputs} ${_keel_stage1_dll} ${source_deps}',
            runtime_depends,
        )
        self.assertIn("${depfile_arg}", runtime)
        self.assertIn("${depfile_keyword}", runtime)

        settings = cmake.split("set(_keel_stage1_test_source_deps", 1)[1].split(
            "if(KEEL_CACHE_STAGE1_OBJECTS)", 1)[0]
        default, exact = settings.split("if(KOVA_USE_EXACT_DEPFILE)")
        default_stage1, _, _ = default.partition(")")
        self.assertEqual(default_stage1.split(), [
            "${_keel_bootstrap_source_deps}", "${_keel_std_sources}",
            "${_kova_rt_sources}", "${_keel_extension_sources}",
        ])
        self.assertIn("set(_keel_stage2_source_deps ${_keel_bootstrap_source_deps})", default)
        self.assertNotIn("${_keel_bootstrap_source_deps}", exact)
        self.assertNotIn("${_kova_rt_sources}", exact)
        self.assertIn('set(_keel_self_hosted_compiler_deps "${_keel_public_exe}")', exact)
        self.assertIn('${_keel_stage_source_membership_args}', exact)
        self.assertNotIn("${_keel_stage_source_membership_dep}", cmake)

        link_stage1 = cmake.split("function(keel_link_stage1", 1)[1].split(
            "\n    endfunction()", 1)[0]
        self.assertIn("${_keel_stage_source_membership_args}", link_stage1)

        stage1_rewrite = cmake.split("set(_keel_stage1_test_rewrite COMMAND", 1)[1].split(
            "--staged", 1)[0]
        self.assertIn("${_keel_harness_source_membership_args}", stage1_rewrite)
        stage2_rewrite = cmake.split("set(_keel_stage2_rewrite COMMAND", 1)[1].split(
            "set(_keel_stage1_test_std_override", 1)[0]
        self.assertIn("${_keel_stage_source_membership_args}", stage2_rewrite)
        for output, sources in (("_keel_stage1_test_exe", "_keel_stage1_test_source_deps"),
                                ("_keel_scalar_stage2", "_keel_stage2_source_deps")):
            with self.subTest(output=output):
                edge = cmake.split(f'OUTPUT "${{{output}}}"', 1)[1].split("\n)", 1)[0]
                self.assertIn(f"${{{sources}}}", edge)
                self.assertIn("${depfile_arg}", edge)
                self.assertIn("${depfile_keyword}", edge)
                self.assertNotIn("${_keel_bootstrap_source_deps}", edge)
                self.assertNotIn("${_kova_rt_sources}", edge)
                rewrite = "_keel_stage1_test_rewrite" if output == "_keel_stage1_test_exe" else "_keel_stage2_rewrite"
                self.assertIn(f"${{{rewrite}}}", edge)

        self.assertIn('if(CMAKE_GENERATOR MATCHES "^Ninja")', cmake)
        self.assertIn("find_program(_keel_test_ninja_exe NAMES ninja)", cmake)
        self.assertIn("KOVA_TEST_NINJA=${_keel_test_ninja_exe}", cmake)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        COMPILER = sys.argv.pop(1)
    unittest.main()
