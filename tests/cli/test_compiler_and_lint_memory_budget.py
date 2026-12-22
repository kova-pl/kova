"""Peak-RSS regressions for the Stage-1 compiler and lint CLI."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()
TRACE_PREFIX = "kova stage memory"
TRACE_LINE = re.compile(
    r"^kova stage memory: (\S+) rss_bytes=(\d+) peak_rss_bytes=(\d+) "
    r"arena_used_bytes=(\d+) arena_chunk_bytes=(\d+) arena_allocations=(\d+)$",
    re.MULTILINE,
)
MB = 1_000_000
# macos-15 static LLVM recorded ~150 MB lint growth (77 MB warm) and a
# 266 MB directory peak. Darwin ru_maxrss includes retained MADV_FREE pages
# and libmalloc caches.
LINT_GROWTH = (180 if sys.platform == "darwin" else 80) * MB
LINT_WARM_GROWTH = (100 if sys.platform == "darwin" else 40) * MB
DIRECTORY_PEAK = (320 if sys.platform == "darwin" else 250) * MB
# macos-15 static LLVM measured 76.3 MB for one file and 256.1 MB for 24 files.
DIRECTORY_GROWTH = (220 if sys.platform == "darwin" else 60) * MB
# A concurrent macOS run observed 310 MB for hello build, versus under
# 150 MB when idle. Keep the check ceiling tight and allow build headroom.
HELLO_BUILD_RSS = (375 if sys.platform == "darwin" else 150) * MB


@unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"), "requires POSIX peak RSS")
class CompilerAndLintMemoryBudgetTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(COMPILER.is_file(), f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        directory = tempfile.TemporaryDirectory(prefix="kova-memory-budget-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.env = dict(os.environ, KEEL_INSTALLED_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                        KOVA_STD_DIR=str(ROOT / "std"), KEEL_FRONTEND_CACHE="0")
        for name in ("KOVA_STAGE_MEM_TRACE", "KOVA_ARENA_WARN_BYTES", "KEEL_ARENA_WARN_BYTES"):
            self.env.pop(name, None)

    def invoke(self, *args, trace=False, cwd=None, compiler=COMPILER):
        env = self.env.copy()
        if trace:
            env["KOVA_STAGE_MEM_TRACE"] = "1"
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            with subprocess.Popen(
                [str(compiler), *map(str, args)], cwd=cwd or self.directory, env=env,
                stdout=stdout, stderr=stderr, start_new_session=True,
            ) as process:
                deadline = time.monotonic() + 300
                while True:
                    pid, status, usage = os.wait4(process.pid, os.WNOHANG)
                    if pid:
                        process.returncode = os.waitstatus_to_exitcode(status)
                        break
                    members = subprocess.check_output(["ps", "-ax", "-o", "pgid=,rss="], text=True)
                    peak_kib = max((int(rss) for group, rss in map(str.split, members.splitlines())
                                    if int(group) == process.pid), default=0)
                    if peak_kib * 1024 > 12_000 * MB or time.monotonic() >= deadline:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                        stderr.seek(0)
                        tail = "\n".join(stderr.read().decode(errors="replace").splitlines()[-80:])
                        self.fail(f"{args[0]} exceeded the probe RSS limit or timeout\n{tail}")
                    time.sleep(0.1)
            stdout.seek(0)
            stderr.seek(0)
            peak = usage.ru_maxrss if sys.platform == "darwin" else usage.ru_maxrss * 1024
            return subprocess.CompletedProcess(args, process.returncode, stdout.read().decode(),
                                               stderr.read().decode()), peak

    def assert_exit(self, result, status):
        tail = "\n".join((result.stdout + "\n" + result.stderr).splitlines()[-80:])
        self.assertEqual(result.returncode, status, tail)

    def test_compiler_check_memory_and_phase_trace(self):
        result, peak = self.invoke("check", "compiler/kova_s1.kova", cwd=ROOT, trace=True)
        self.assert_exit(result, 0)
        phases = {match[0]: tuple(map(int, match[1:])) for match in TRACE_LINE.findall(result.stderr)}
        expected = {"frontend_start", "load_program", "parse_declarations", "prepare_declarations",
                    "emit_declaration", "validate_body_effects", "compile_program_to_kir",
                    "frontend_released", "kir_verify_borrow_parse_scratch", "stage1_verify_emitted_kir"}
        self.assertLessEqual(expected, phases.keys())
        self.assertTrue(all(rss > 0 and high_water > 0 and used <= chunks
                            for rss, high_water, used, chunks, _ in phases.values()), phases)
        # The static Linux musl build peaked at 1.87 GiB checking 393 Stage-1 modules.
        limit = 2 * 1024**3 if sys.platform.startswith("linux") else 2_000 * MB
        self.assertLess(peak, limit, f"compiler check peak RSS: {peak:,} bytes")

    def test_borrow_diagnostic_after_frontend_release(self):
        source = ROOT / "tests/conformance/coro_borrow_ifexpr.kova"
        plain, _ = self.invoke("check", source)
        traced, _ = self.invoke("check", source, trace=True)
        structured, _ = self.invoke("check", "--format=json", source)
        self.assert_exit(plain, 1)
        self.assert_exit(traced, 1)
        self.assert_exit(structured, 1)
        diagnostic, = json.loads(structured.stdout)["diagnostics"]
        self.assertEqual(diagnostic["code"], "E0912")
        expected = (f'{diagnostic["file"]}:{diagnostic["line"]}:{diagnostic["col"]}: '
                    f'error[E0912]: {diagnostic["message"]}\n')
        self.assertEqual(plain.stderr, expected)
        self.assertIn("kova stage memory: frontend_released ", traced.stderr)
        self.assertEqual(
            "".join(line for line in traced.stderr.splitlines(keepends=True) if not line.startswith(TRACE_PREFIX)),
            expected,
        )

    def test_trace_preserves_check_diagnostics(self):
        source = self.directory / "broken.kova"
        source.write_text("fn main() -> i64 { return missing_memory_budget_symbol }\n", encoding="utf-8")
        plain, _ = self.invoke("check", "--format=json", source)
        traced, _ = self.invoke("check", "--format=json", source, trace=True)
        self.assert_exit(plain, 1)
        self.assert_exit(traced, plain.returncode)
        self.assertIn("missing_memory_budget_symbol", plain.stdout)
        self.assertEqual(traced.stdout, plain.stdout)
        self.assertNotIn(TRACE_PREFIX, plain.stderr)
        self.assertTrue(TRACE_LINE.search(traced.stderr), traced.stderr)
        self.assertEqual(
            "".join(line for line in traced.stderr.splitlines(keepends=True) if not line.startswith(TRACE_PREFIX)),
            plain.stderr,
        )

    def test_hello_check_and_build_memory(self):
        source = ROOT / "examples/hello.kova"
        output = self.directory / "hello"
        for command, extra in (("check", ()), ("build", ("-o", output))):
            with self.subTest(command=command):
                result, peak = self.invoke(command, source, *extra)
                self.assert_exit(result, 0)
                self.assertLess(peak, HELLO_BUILD_RSS if command == "build" else 150 * MB,
                                f"hello {command} peak RSS: {peak:,} bytes")
        self.assertTrue(output.is_file())

    def test_materialized_kir_retains_shared_body_digest(self):
        # This fixture uses the bundled-only inlining annotation.
        sdk = self.directory / "sdk"
        for directory in ("bin", "std", "core"):
            (sdk / directory).mkdir(parents=True)
        compiler = sdk / "bin" / COMPILER.name
        shutil.copy2(COMPILER, compiler)
        source = sdk / "core" / "digest.kova"
        source.write_text("""package memory_lint.digest

fn b(n: i64) -> i64 { return n + 1 }
fn a(n: i64) -> i64 { return b(n) + 2 }

pub fn formula[T](n: T) -> T { return a(n) + b(n) }

pub fn main() -> i64 { return formula[i64](4) - 12 }
""", encoding="utf-8")
        self.env["KEEL_KIR_LOCS"] = "2"
        output = self.directory / "digest.kir"
        plain, _ = self.invoke("check", source, f"--emit-cbpir={output}", compiler=compiler)
        self.assert_exit(plain, 0)
        expected = output.read_bytes()
        self.assertIn(b'"memory_lint.digest" "f870a4a42f6022c0"', expected)
        traced, _ = self.invoke("check", source, f"--emit-cbpir={output}", trace=True, compiler=compiler)
        self.assert_exit(traced, 0)
        self.assertEqual(output.read_bytes(), expected)
        self.assertIn("kova stage memory: kir_deduplicate_locations_scratch ", traced.stderr)

    def test_lint_peak_rss_and_retained_import_diagnostic(self):
        (self.directory / "mod.kova").write_text('Mod {name: "memory_lint"}\n', encoding="utf-8")
        src = self.directory / "src"
        src.mkdir()
        shared_name = "unused_shared_payload_for_arena_lifetime"
        shared_source = f"""package memory_lint.shared

pub fn shared_value() -> i64 {{
    let {shared_name} = 7
    return 41
}}
"""
        # Each root loads the same substantial semantic snapshot.
        shared_source += "".join(
            f"pub fn payload_{i}(value: i64) -> i64 {{ return value + {i} }}\n" for i in range(1200)
        )
        shared = src / "shared.kova"
        shared.write_text(shared_source, encoding="utf-8")
        paths = []
        expected = []
        for i in range(24):
            name = f"root_{i:02}"
            unused_name = f"unused_local_payload_{i:02}"
            source = f"""package memory_lint.{name}

import shared

pub fn main() -> i64 {{
    let {unused_name} = 1
    return shared.shared_value() - 41
}}
"""
            path = src / f"{name}.kova"
            path.write_text(source, encoding="utf-8")
            paths.append(path)
            expected.append((str(path), "main", unused_name, 6, source.index(unused_name)))
        imported = (str(shared), "shared_value", shared_name, 4, shared_source.index(shared_name))

        peaks = []
        for count in (2, 8, 24):
            with self.subTest(files=count):
                result, peak = self.invoke("lint", "--format=json", "--no-baseline", *paths[:count])
                self.assert_exit(result, 0)
                report = json.loads(result.stdout)
                self.assertEqual(report["checked"], count)
                self.assertEqual(report["errors"], [])
                self.assertEqual(report["warning_count"], count + 1)
                actual = [(w["file"], w["symbol"], w["message"], w["line"], w["col"],
                           w["offset"], w["length"], w["code"]) for w in report["warnings"]]
                self.assertEqual(actual, [
                    (path, symbol, f"unused variable `{unused}`", line, 9, offset, len(unused), "W0102")
                    for path, symbol, unused, line, offset in [*expected[:count], imported]
                ])
                self.assertLess(peak, 500 * MB, f"lint({count}) peak RSS: {peak:,} bytes")
                peaks.append(peak)
        if len(peaks) == 3:
            self.assertLess(peaks[2] - peaks[0], LINT_GROWTH, f"lint peak RSS for 2, 8 and 24 files: {peaks}")
            self.assertLess(peaks[2] - peaks[1], LINT_WARM_GROWTH, f"lint peak RSS after warmup: {peaks}")

    def test_same_package_directory_lint_shares_source_checks_and_semantic_hints(self):
        (self.directory / "mod.kova").write_text('Mod {name: "package_batch"}\n', encoding="utf-8")
        src = self.directory / "src"
        src.mkdir()
        count = 24
        for i in range(count):
            source = ('package package_batch.unit\n@allow(W0102, reason: "fixture")\n'
                      f'pub fn value_{i}(n: i64) -> i64 {{ return n + 1 }}\n')
            source += "".join(
                f"@pure\n@no_alloc\npub fn payload_{i}_{j}(n: i64) -> i64 {{ return n + {j} }}\n"
                for j in range(32)
            )
            (src / f"part_{i:03}.kova").write_text(source, encoding="utf-8")

        reports = []
        peaks = []
        for checked, target in ((1, src / "part_000.kova"), (count, src)):
            result, peak = self.invoke("lint", "--format=json", "--no-baseline", "--ai-hints",
                                       target, trace=True)
            self.assert_exit(result, 0)
            report = json.loads(result.stdout)
            self.assertEqual(report["checked"], checked)
            self.assertEqual(report["errors"], [])
            # Count both passes. A per-file cache alone can hide N full
            # frontend analyses of the same package.
            phases = [match[1] for match in TRACE_LINE.finditer(result.stderr)]
            self.assertEqual(phases.count("lint_package_analysis"), 1)
            self.assertEqual(phases.count("lint_file_check"), count)
            self.assertLess(peak, DIRECTORY_PEAK, f"lint({checked}) peak RSS: {peak:,} bytes")
            peaks.append(peak)
            reports.append(report["warnings"])

        self.assertEqual(reports[0], reports[1])
        self.assertEqual([(Path(w["file"]).name, w["symbol"], w["code"]) for w in reports[1]], [
            (f"part_{i:03}.kova", f"value_{i}", code)
            for i in range(count) for code in ("W1204", "W1203")
        ])
        self.assertLess(peaks[1] - peaks[0], DIRECTORY_GROWTH, f"single-origin and directory lint peak RSS: {peaks}")

    def test_lint_distinguishes_packages_and_keeps_sibling_copy_warnings(self):
        (self.directory / "mod.kova").write_text('Mod {name: "separate"}\n', encoding="utf-8")
        src = self.directory / "src"
        src.mkdir()
        for package in ("one", "two"):
            (src / f"{package}_a.kova").write_text(
                f"package separate.{package}\n"
                f"pub struct Payload_{package} {{ words: [20]i64 }}\n", encoding="utf-8")
            (src / f"{package}_b.kova").write_text(
                f"package separate.{package}\n"
                "@hot\n"
                f"pub fn read_{package}(value: Payload_{package}) -> i64 {{ return value.words[0] }}\n",
                encoding="utf-8")
        for flags in ((), ("--perf-hints",)):
            with self.subTest(flags=flags):
                result, _ = self.invoke("lint", "--format=json", "--no-baseline", *flags, src, trace=True)
                self.assert_exit(result, 0)
                report = json.loads(result.stdout)
                self.assertEqual(report["checked"], 4)
                self.assertEqual(report["errors"], [])
                phases = [m[1] for m in TRACE_LINE.finditer(result.stderr)]
                self.assertEqual(phases.count("lint_package_analysis"), 2)
                self.assertEqual(phases.count("lint_file_check"), 4)
                self.assertEqual([(Path(w["file"]).name, w["symbol"]) for w in report["warnings"]
                                  if w["code"] == "W1207"],
                                 [("one_b.kova", "read_one"), ("two_b.kova", "read_two")])
                copies = [w for w in report["warnings"] if w["code"].startswith("KOV-PERF-")]
                expected = [(str(src / f"{pkg}_b.kova"), "KOV-PERF-001", 3, 17)
                            for pkg in ("one", "two")] if flags else []
                self.assertEqual([(w["file"], w["code"], w["line"], w["col"]) for w in copies], expected)
                for warning in copies:
                    self.assertIn("160 bytes", warning["message"])

    def test_lint_rechecks_siblings_after_package_analysis_fails(self):
        (self.directory / "mod.kova").write_text('Mod {name: "broken"}\n', encoding="utf-8")
        src = self.directory / "src"
        src.mkdir()
        invalid = src / "a.kova"
        valid = src / "b.kova"
        invalid.write_text("package broken\npub fn a() -> i64 { return missing_a }\n", encoding="utf-8")
        valid.write_text("package broken\npub fn b(cond: bool) {\n    if cond {}\n}\n", encoding="utf-8")
        result, _ = self.invoke("lint", "--format=json", "--no-baseline", "--ai-hints",
                                invalid, valid, trace=True)
        self.assert_exit(result, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["checked"], 2)
        self.assertEqual({error["file"] for error in report["errors"]}, {str(invalid)})
        self.assertEqual([(w["file"], w["code"], w["line"], w["col"]) for w in report["warnings"]
                          if w["code"] == "W1105"], [(str(valid), "W1105", 3, 5)])
        phases = [m[1] for m in TRACE_LINE.finditer(result.stderr)]
        self.assertEqual(phases.count("lint_package_analysis"), 2)

    def test_cross_file_lint_batches_preserve_order_with_bounded_rss(self):
        (self.directory / "mod.kova").write_text('Mod {name: "batch_lint"}\n', encoding="utf-8")
        src = self.directory / "src"
        src.mkdir()
        modules = [f"dep_{i:02}" for i in range(6)]
        expected = []
        for name in modules:
            path = src / f"{name}.kova"
            handle = f"Handle_{name}"
            method_prefix = f"    pub fn read_{name}(self) -> i64 {{ let "
            source = f"""package batch_lint.{name}
struct {handle} {{ id: i64 }}
impl {handle} {{
    fn close(move self) {{}}
{method_prefix}unused_method = 1; return self.id }}
}}
fn fallible_{name}() -> Result[i64, i64] {{ return Ok(1) }}
pub fn cleanup_{name}() -> Result[i64, i64] {{
    let first = {handle} {{ id: 1 }}
    let second = {handle} {{ id: 2 }}
    let result = fallible_{name}()?
    defer first.close()
    defer second.close()
    return Ok(result)
}}
pub fn value_{name}() -> i64 {{ return 1 }}
"""
            expected.append((str(path), 5, len(method_prefix) + 1, f"read_{name}", "W0102",
                             "unused variable `unused_method`"))
            for line, binding in ((9, "first"), (10, "second")):
                expected.append((str(path), line, 9, f"cleanup_{name}", "W0108",
                                 f"resource `{binding}` can leave scope without release"))
            for binding in ("first", "second"):
                expected.append((str(path), 11, 18, f"cleanup_{name}", "W1003",
                                 f"register cleanup for `{binding}` before this fallible step"))
            for i in range(128):
                binding = f"unused_{i:03}"
                symbol = f"warning_{name}_{i:03}"
                line = 17 + i
                prefix = f"pub fn {symbol}() -> i64 {{ let "
                source += f"{prefix}{binding} = 1; return 0 }}\n"
                expected.append((str(path), line, len(prefix) + 1, symbol, "W0102", f"unused variable `{binding}`"))
            # Processing a finding must not rebuild the file's unrelated tokens.
            source += "".join(
                f"pub fn payload_{name}_{i}(value: i64) -> i64 {{ return value + {i} }}\n" for i in range(320)
            )
            path.write_text(source, encoding="utf-8")

        roots = [src / f"root_{i}.kova" for i in range(2)]
        for path, order in zip(roots, (modules, reversed(modules))):
            imports = "".join(f"import {name}\n" for name in order)
            calls = " + ".join(f"{name}.value_{name}()" for name in modules)
            path.write_text(f"package batch_lint.{path.stem}\n{imports}"
                            f"pub fn main() -> i64 {{ return {calls} }}\n", encoding="utf-8")

        reports = []
        for paths in (roots, roots[::-1]):
            result, peak = self.invoke("lint", "--format=json", "--no-baseline", *paths)
            self.assert_exit(result, 0)
            self.assertLess(peak, 650 * MB, f"multi-file lint peak RSS: {peak:,} bytes")
            reports.append(result.stdout)
        self.assertEqual(reports[0], reports[1])
        report = json.loads(reports[0])
        self.assertEqual(report["checked"], len(roots))
        self.assertEqual(report["errors"], [])
        actual = [(w["file"], w["line"], w["col"], w["symbol"], w["code"], w["message"]) for w in report["warnings"]]
        self.assertEqual(len(actual), len(expected))
        for actual_item, expected_item in zip(actual, expected):
            self.assertEqual(actual_item, expected_item)
        self.assertEqual(report["warning_count"], len(expected))


if __name__ == "__main__":
    unittest.main()
