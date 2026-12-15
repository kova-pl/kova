"""Exercise Stage-1 depfile emission with KOVA_BIN pointing at kova."""

import os
from pathlib import Path
import shutil
import sys
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
OPAQUE_SOURCE = ROOT / "std/internal/opaque/opaque.kova"

TEXT_SOURCES = (
    *(ROOT / "std/text" / f"{name}.kova" for name in ("text", "scan", "ops", "lexer")),
    *(ROOT / "std/collections" / f"{name}.kova"
      for name in ("collections", "vec", "map", "deque_heap", "priority", "slotmap", "key", "resource", "slice")),
    *(ROOT / "std/contracts" / f"{name}.kova" for name in ("collections", "math", "sim_caps")),
    ROOT / "std/internal/rt/rt.kova",
    ROOT / "runtime/atomic.kova",
    ROOT / "std/bytes/bytesize/bytesize.kova",
    ROOT / "std/internal/allocation.kova",
    *(ROOT / "std/mem" / f"{name}.kova" for name in ("blocks", "buffer", "endian", "mem", "witness")),
    OPAQUE_SOURCE,
)


class DepfileEmissionTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.output = self.work / ("app" + EXE_SUFFIX)
        self.depfile = self.work / "side" / "app.d"
        self.env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_CACHE_DIR": str(self.work / "cache"),
            "KEEL_GLOBAL_CACHE_DIR": str(self.work / "cache"),
            "KEEL_CACHE_ACCEL": "1",
            "KEEL_FRONTEND_CACHE": "1",
            "KEEL_NOOP_FASTPATH": "1",
            "KEEL_NO_CACHE": "0",
            "KEEL_DEBUG_FRONTEND": "1",
            "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled",
        }

    def write(self, relative, text):
        path = self.work / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def invoke(self, *args, status=0, source=None):
        result = subprocess.run(
            [COMPILER, *args], cwd=self.work, env=self.env, input=source,
            capture_output=True, text=True, timeout=120,
        )
        if status is None:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def build(self, source, *args, equals=False, stdin=None, status=0):
        depfile_option = [f"--emit-depfile={self.depfile}"] if equals else ["--emit-depfile", self.depfile]
        return self.invoke("build", source, "-o", self.output, *depfile_option, *args,
                           source=stdin, status=status)

    def assert_rule(self, target, *sources):
        dependencies = sorted((path.as_posix().encode() for path in sources))
        expected = b" ".join([target.as_posix().encode() + b":", *dependencies]) + b"\n"
        self.assertEqual(self.depfile.read_bytes(), expected)

    def project(self):
        self.write("project/mod.kova", 'Mod {name: "depfile_test", version: "0.1.0", paths: ["src"]}\n')
        return self.work / "project"

    @staticmethod
    def make_supports_escaped_prerequisite_colons(make):
        version = subprocess.run(
            [make, "--version"], capture_output=True, text=True, timeout=30,
        ).stdout.split()
        if version[:2] != ["GNU", "Make"]:
            return False
        try:
            return int(version[2].split(".", 1)[0]) >= 4
        except (IndexError, ValueError):
            return False

    def test_executable_has_sorted_deduplicated_transitive_sources(self):
        entry = self.write("main.kova", "import layer.{answer}\nimport leaf.{base_value}\n"
                                       "fn main() -> i64 { return answer() - base_value() }\n")
        layer = self.write("layer.kova", "package layer\nimport leaf.{base_value}\n"
                                        "pub fn answer() -> i64 { return base_value() }\n")
        leaf = self.write("leaf.kova", "package leaf\npub fn base_value() -> i64 { return 42 }\n")
        self.write("unused.kova", "unused file must never be loaded\n")
        for equals in (False, True):
            with self.subTest(equals=equals):
                self.build(entry, equals=equals)
                self.assertTrue(self.output.is_file())
                self.assert_rule(self.output, entry, layer, leaf)
                self.depfile.unlink()

    def test_stdlib_closure_excludes_unimported_modules(self):
        entry = self.write("main.kova", "import std.text.{byte_len}\n"
                                       'fn main() -> i64 { return byte_len("x") - 1 }\n')
        self.build(entry)
        self.assert_rule(self.output, entry, *TEXT_SOURCES)

    def test_mounted_dependency_uses_its_physical_source_path(self):
        project = self.work / "project"
        self.write("project/mod.kova", 'Mod {name: "app", deps: {support: {path: "../support"}}}\n')
        self.write("support/mod.kova", 'Mod {name: "support"}\n')
        entry = self.write("project/src/main.kova", "import support.{value}\n"
                                                  "fn main() -> i64 { return value() }\n")
        support = self.write("support/src/lib.kova", "package support\npub fn value() -> i64 { return 0 }\n")
        self.invoke("fetch", project)
        self.build(project)
        self.assert_rule(self.output, entry, support)

    def test_warm_cache_tracks_added_and_removed_transitive_import(self):
        project = self.project()
        entry = self.write("project/src/main.kova", "import layer.{answer}\nimport std.text\n"
                                                  "fn main() -> i64 { return answer() }\n")
        layer_path = "project/src/layer.kova"
        layer = self.write(layer_path, "package layer\npub fn answer() -> i64 { return 1 }\n")
        extra = self.write("project/src/extra.kova", "package extra\npub fn extra_value() -> i64 { return 2 }\n")

        cold_build = self.build(project)
        self.assertNotIn("whole-program frontend cache hit", cold_build.stderr)
        self.assert_rule(self.output, entry, layer, *TEXT_SOURCES)
        cold = self.depfile.read_bytes()
        self.depfile.unlink()
        warm = self.build(project)
        self.assertTrue(
            "whole-program frontend cache hit" in warm.stderr or "closed link action hit" in warm.stderr,
            warm.stderr,
        )
        self.assertEqual(self.depfile.read_bytes(), cold)

        self.write(layer_path, "package layer\nimport extra.{extra_value}\n"
                               "pub fn answer() -> i64 { return extra_value() }\n")
        added = self.build(project)
        self.assertNotIn("package patch candidate", added.stderr)
        self.assert_rule(self.output, entry, layer, extra, *TEXT_SOURCES)

        self.write(layer_path, "package layer\npub fn answer() -> i64 { return 3 }\n")
        removed = self.build(project)
        self.assertNotIn("package patch candidate", removed.stderr)
        self.assertEqual(self.depfile.read_bytes(), cold)
        self.assertEqual(subprocess.run([self.output], timeout=30).returncode, 3)

    def test_object_uses_object_target_and_records_runtime_source(self):
        entry = self.write("main.kova", "import rt.arch.{align_stack_down_16}\n"
                                       "pub fn aligned() -> usize { return align_stack_down_16(32) }\n")
        self.output = self.work / "program.o"
        self.build(entry, "--emit-obj")
        self.assertTrue(self.output.is_file())
        self.assert_rule(self.output, entry, ROOT / "runtime/arch.kova")

    @unittest.skipUnless(sys.platform == "linux", "Linux flight watchdog runtime object")
    def test_uncached_release_object_keeps_import_paths_until_depfile_write(self):
        self.env.update(KEEL_NO_CACHE="1", KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0")
        entry = ROOT / "runtime/obs/flight_watchdog.kova"
        self.output = self.work / "watchdog.o"
        self.build(entry, "--emit-obj", "--export-only", "--release")
        self.assertTrue(self.output.is_file())
        self.assert_rule(self.output, entry, ROOT / "runtime/atomic.kova",
                         ROOT / "runtime/obs/host_sampler_linux.kova")

    def test_spaces_hash_and_dollar_are_escaped(self):
        entry = self.write("source #$ dir/main.kova", "import leaf.{value}\n"
                                                     "fn main() -> i64 { return value() }\n")
        leaf = self.write("source #$ dir/leaf.kova", "package leaf\npub fn value() -> i64 { return 0 }\n")
        self.output = self.work / ("output #$ file" + EXE_SUFFIX)
        self.build(entry)
        prefix = self.work.as_posix()
        expected = (
            f"{prefix}/output\\ \\#$$\\ file{EXE_SUFFIX}: "
            f"{prefix}/source\\ \\#$$\\ dir/{leaf.name} "
            f"{prefix}/source\\ \\#$$\\ dir/{entry.name}\n"
        )
        self.assertEqual(self.depfile.read_bytes(), expected.encode())

    @unittest.skipIf(os.name == "nt", "colon is reserved in Windows file names")
    def test_target_colon_is_escaped(self):
        entry = self.write("main.kova", "fn main() -> i64 { return 0 }\n")
        self.output = self.work / "app:debug"
        self.build(entry)
        self.assertEqual(self.depfile.read_bytes(),
                         f"{self.work.as_posix()}/app\\:debug: {entry.as_posix()}\n".encode())

    @unittest.skipIf(os.name == "nt", "colon is reserved in Windows file names")
    def test_prerequisite_colon_is_escaped(self):
        entry = self.write("source:part/main.kova", "fn main() -> i64 { return 0 }\n")
        self.build(entry)
        expected = f"{self.output.as_posix()}: {self.work.as_posix()}/source\\:part/main.kova\n"
        self.assertEqual(self.depfile.read_bytes(), expected.encode())

        make = shutil.which("make")
        # GNU Make <4 treats the backslash as part of the prerequisite name.
        if make and self.make_supports_escaped_prerequisite_colons(make):
            parsed = subprocess.run(
                [make, "-f", str(self.depfile)], cwd=self.work,
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(parsed.returncode, 0, parsed.stdout + parsed.stderr)

    @unittest.skipIf(os.name == "nt", "backslashes are Windows path separators")
    def test_backslash_before_a_space_is_doubled(self):
        entry = self.write("source\\ dir/main.kova", "fn main() -> i64 { return 0 }\n")
        self.build(entry)
        encoded = self.work.as_posix() + "/source" + "\\" * 3 + " dir/main.kova"
        self.assertEqual(self.depfile.read_bytes(), f"{self.output.as_posix()}: {encoded}\n".encode())

    @unittest.skipIf(os.name == "nt", "backslashes are Windows path separators")
    def test_target_trailing_backslash_is_doubled_before_colon(self):
        entry = self.write("main.kova", "fn main() -> i64 { return 0 }\n")
        self.output = self.work / "app\\"
        self.build(entry)
        target = self.output.as_posix() + "\\"
        self.assertEqual(self.depfile.read_bytes(), f"{target}: {entry.as_posix()}\n".encode())

    def test_stdin_is_omitted_but_its_imports_are_recorded(self):
        leaf = self.write("leaf.kova", "package leaf\npub fn value() -> i64 { return 0 }\n")
        self.build("-", stdin="import leaf.{value}\nfn main() -> i64 { return value() }\n")
        self.assert_rule(self.output, leaf)
        self.build("-", stdin="fn main() -> i64 { return 0 }\n")
        self.assert_rule(self.output)

    def test_compile_and_link_failures_leave_depfile_untouched(self):
        entry = self.write("main.kova", 'fn main() -> i64 { return "wrong type" }\n')
        self.build(entry, status=None)
        self.assertFalse(self.depfile.exists())

        self.depfile.parent.mkdir()
        self.depfile.write_bytes(b"sentinel\n")
        self.build(entry, status=None)
        self.assertEqual(self.depfile.read_bytes(), b"sentinel\n")

        self.write("main.kova", 'extern "C" fn depfile_missing_symbol() -> i64\n'
                                'fn main() -> i64 { return unsafe { depfile_missing_symbol() } }\n')
        failed = self.build(entry, status=None)
        self.assertIn("depfile_missing_symbol", failed.stderr)
        self.assertEqual(self.depfile.read_bytes(), b"sentinel\n")

    def test_depfile_write_failure_is_reported_after_output_succeeds(self):
        entry = self.write("main.kova", "fn main() -> i64 { return 0 }\n")
        self.depfile = self.write("blocked", "regular file") / "app.d"
        failed = self.build(entry, status=2)
        self.assertIn("cannot write depfile", failed.stderr)
        self.assertTrue(self.output.is_file())

    def test_timings_failure_does_not_publish_depfile(self):
        entry = self.write("main.kova", "fn main() -> i64 { return 0 }\n")
        blocked = self.write("blocked-timings", "regular file")
        trace = blocked / "trace.json"
        failed = self.build(entry, "--timings-chrome", trace, status=None)
        self.assertIn("cannot write build timings trace", failed.stderr)
        self.assertFalse(self.depfile.exists())
        self.assertTrue(self.output.is_file())

        self.depfile.parent.mkdir(parents=True)
        self.depfile.write_bytes(b"sentinel\n")
        failed = self.build(entry, "--timings-chrome", trace, status=None)
        self.assertIn("cannot write build timings trace", failed.stderr)
        self.assertEqual(self.depfile.read_bytes(), b"sentinel\n")

    def test_cli_requires_a_nonempty_path_and_one_build_input(self):
        entry = self.write("main.kova", "fn main() -> i64 { return 0 }\n")
        empty = self.invoke("build", entry, "--emit-depfile=", status=2)
        self.assertIn("invalid value for --emit-depfile", empty.stderr)
        missing = self.invoke("build", entry, "--emit-depfile", status=2)
        self.assertIn("missing value for --emit-depfile", missing.stderr)
        multiple = self.invoke("build", entry, entry, "--emit-depfile", self.depfile, status=2)
        self.assertIn("--emit-depfile requires one build input", multiple.stderr)
        check = self.invoke("check", entry, "--emit-depfile", self.depfile, status=2)
        self.assertIn("--emit-depfile is invalid for check", check.stderr)
        self.assertFalse(self.depfile.exists())

    def test_invalid_cgu_count_fails_before_loading_the_input(self):
        for count in ("0", "-1", "01", "65", "999", "9223372036854775808", "Auto"):
            with self.subTest(count=count):
                self.env["KEEL_CGU_COUNT"] = count
                failed = self.build(self.work / "missing.kova", status=2)
                self.assertIn("KEEL_CGU_COUNT must be an integer from 1 to 64 or auto", failed.stderr)
                self.assertFalse(self.depfile.exists())


if __name__ == "__main__":
    unittest.main()
