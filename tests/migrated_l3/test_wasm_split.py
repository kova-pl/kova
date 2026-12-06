"""Black-box migration of tests/test_wasm_split.cpp.

Run with the build's public Stage-1 keelc:
    python3 tests/migrated_l3/test_wasm_split.py /path/to/keelc

Each case owns a fresh temporary project, cache, trace, symbol table and plan
directory. The analyzer and layered build are the existing public artifacts;
no production object or private header is linked into this test.

The original suite has three kinds of checks:

* Analyzer ownership and relationships. These are compared through
  keel.wasm-profile-report.v1 fields: function/package classifications, sizes,
  first-touch caller IDs, no-suspend paths, immutability and dependency flags.
* Plan validation and source application. Mutated plans are supplied to
  `build ... --wasm-chunks=layered --wasm-split-plan=...`; structured JSON
  diagnostics and dry-run/apply edit reports are read from stdout.
* JSON codec internals and the in-process application lock. The CLI has no
  command that constructs these objects directly. Those predicates are
  reported as UNCOVERED with the original predicate and missing observable.

The synthetic symbol table is deliberately small and deterministic. It is a
valid keel.wasm-trace-symbols.v1 artifact and drives the same analyzer used by
a live `--wasm-trace` build. A per-case project supplies the source bytes so
the public layered build can verify and apply the import rewrites.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


NO_CALLER = 0xFFFFFFFF
TARGET = "wasm32-unknown-unknown"

SOURCE = """package app

// Keep this comment with the route.
import route // The comment contains import route.
import charts as ch
import pdf.{
    Export, // Keep this item comment.
}
import guarded
lazy import already

@no_suspend
fn view() -> i64 {
    return 0
}
"""

MODULES = {
    "route.keel": """package route
pub fn open() -> i64 { return 1 }
""",
    "charts.keel": """package charts
pub fn draw() -> i64 { return 2 }
""",
    "pdf.keel": """package pdf
pub struct Export { value: i64 }
""",
    "guarded.keel": """package guarded
pub fn read() -> i64 { return 3 }
""",
    "already.keel": """package already
pub fn ready() -> i64 { return 4 }
""",
    "helper.keel": """package app
""",
}

# The fixture mirrors symbols_fixture() in the original C++ suite. The explicit
# is_pub/layer fields are needed by the public parser; no_suspend remains the
# ownership signal used by no_suspend_constraints().
SYMBOLS = {
    "schema": "keel.wasm-trace-symbols.v1",
    "build_id": "fixture-build",
    "entry": "app",
    "monolithic_app_bytes": 900,
    "eager_std_bytes": 100,
    "packages": [
        {"name": "app", "layer": "L2", "raw_bytes": 100},
        {"name": "keel_rt_core", "layer": "L0", "raw_bytes": 40},
        {"name": "std_core", "layer": "L0Std", "raw_bytes": 60},
        {"name": "std.json", "layer": "L0Std", "raw_bytes": 60},
        {"name": "route", "layer": "L1", "raw_bytes": 200},
        {"name": "charts", "layer": "L1", "raw_bytes": 150},
        {"name": "pdf", "layer": "L1", "raw_bytes": 250},
        {"name": "util", "layer": "L1", "raw_bytes": 100},
        {"name": "guarded", "layer": "L1", "raw_bytes": 100},
        {"name": "already", "layer": "L2", "raw_bytes": 50},
    ],
    "functions": [
        {"fn_id": 0, "name": "main", "package": "app", "file": "main.keel", "line": 20,
         "raw_bytes": 15, "no_suspend": False, "is_pub": False, "layer": "L1",
         "calls": [{"callee_fn_id": 1, "suspendable_boundary": False, "line": 21},
                   {"callee_fn_id": 2, "suspendable_boundary": False, "line": 22}]},
        {"fn_id": 1, "name": "open", "package": "route", "file": "route.keel", "line": 1,
         "raw_bytes": 20, "no_suspend": False, "is_pub": True, "layer": "L1",
         "calls": [{"callee_fn_id": 6, "suspendable_boundary": False, "line": 2},
                   {"callee_fn_id": 7, "suspendable_boundary": False, "line": 3}]},
        {"fn_id": 2, "name": "draw ✨", "package": "charts", "file": "charts.keel", "line": 1,
         "raw_bytes": 20, "no_suspend": False, "is_pub": True, "layer": "L1", "calls": []},
        {"fn_id": 3, "name": "view", "package": "app", "file": "main.keel", "line": 12,
         "raw_bytes": 5, "no_suspend": True, "is_pub": False, "layer": "L1",
         "calls": [{"callee_fn_id": 4, "suspendable_boundary": False, "line": 13}]},
        {"fn_id": 4, "name": "helper", "package": "app", "file": "helper.keel", "line": 5,
         "raw_bytes": 5, "no_suspend": False, "is_pub": False, "layer": "L1",
         "calls": [{"callee_fn_id": 5, "suspendable_boundary": False, "line": 7}]},
        {"fn_id": 5, "name": "read", "package": "guarded", "file": "guard.keel", "line": 1,
         "raw_bytes": 5, "no_suspend": False, "is_pub": True, "layer": "L1", "calls": []},
        {"fn_id": 6, "name": "util", "package": "util", "file": "util.keel", "line": 1,
         "raw_bytes": 5, "no_suspend": False, "is_pub": True, "layer": "L1", "calls": []},
        {"fn_id": 7, "name": "decode", "package": "std.json", "file": "", "line": 0,
         "raw_bytes": 10, "no_suspend": False, "is_pub": True, "layer": "L0Std", "calls": []},
        {"fn_id": 8, "name": "export", "package": "pdf", "file": "pdf.keel", "line": 1,
         "raw_bytes": 15, "no_suspend": False, "is_pub": True, "layer": "L1", "calls": []},
    ],
    "imports": [
        {"file": "main.keel", "source_package": "app", "target_package": "route", "is_lazy": False},
        {"file": "main.keel", "source_package": "app", "target_package": "charts", "is_lazy": False},
        {"file": "main.keel", "source_package": "app", "target_package": "pdf", "is_lazy": False},
        {"file": "main.keel", "source_package": "app", "target_package": "guarded", "is_lazy": False},
        {"file": "main.keel", "source_package": "app", "target_package": "already", "is_lazy": True},
        {"file": "route.keel", "source_package": "route", "target_package": "std.json", "is_lazy": False},
        {"file": "route.keel", "source_package": "route", "target_package": "util", "is_lazy": False},
    ],
    "source_hashes": {},
    "target": TARGET,
}

TRACE = {
    "schema": "keel.wasm-trace.v1",
    "build_id": "fixture-build",
    "phases": [
        {"name": "boot", "start_ms": 0, "end_ms": 4.5},
        {"name": "open_editor", "start_ms": 4.5, "end_ms": 30},
        {"name": "export_pdf", "start_ms": 30, "end_ms": 40},
    ],
    "hits": [
        {"fn_id": 0, "first_call_order": 0, "first_call_ms": 1.25, "phase": "boot",
         "caller_fn_id": NO_CALLER, "hit_count": 1, "phase_index": 0},
        {"fn_id": 1, "first_call_order": 1, "first_call_ms": 6.5, "phase": "open_editor",
         "caller_fn_id": 0, "hit_count": 1, "phase_index": 1},
        {"fn_id": 2, "first_call_order": 2, "first_call_ms": 7, "phase": "open_editor",
         "caller_fn_id": 0, "hit_count": 2, "phase_index": 1},
    ],
    "total_unique_functions": 3,
}


def clone(value):
    return json.loads(json.dumps(value))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


class CompilerTestCase(unittest.TestCase):
    """Give every test an isolated project, cache and artifact directory."""

    compiler = None
    maxDiff = None

    def setUp(self):
        if self.compiler is None:
            self.fail("a public keelc path is required")
        self._temporary = tempfile.TemporaryDirectory(prefix="keel-migrated-wasm-split-")
        self.work = Path(self._temporary.name).resolve()
        self.project = self.work / "project"
        self.project.mkdir()
        self.artifacts = self.work / "artifacts"
        self.artifacts.mkdir()
        self.cache = self.work / "cache"
        self.cache.mkdir()
        self.env = {
            **os.environ,
            "TMPDIR": str(self.work),
            "TMP": str(self.work),
            "TEMP": str(self.work),
            "KEEL_GLOBAL_CACHE_DIR": str(self.cache / "global"),
            "KEEL_LOCAL_CACHE_DIR": str(self.cache / "local"),
            "KEEL_CACHE_DIR": str(self.cache / "local"),
        }
        (self.project / "keel.mod").write_text('{name: "app", version: "0.1.0"}\n', encoding="utf-8")
        (self.project / "main.keel").write_text(SOURCE, encoding="utf-8", newline="\n")
        for name, text in MODULES.items():
            (self.project / name).write_text(text, encoding="utf-8")

    def tearDown(self):
        self._temporary.cleanup()

    def command(self, *args, expected=0):
        result = subprocess.run(
            [str(self.compiler), *map(str, args)],
            cwd=self.project,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(
            result.returncode, expected,
            f"{args!r} exited {result.returncode}, expected {expected}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result

    def json_output(self, *args, expected=0):
        output = self.command(*args, expected=expected).stdout.strip()
        self.assertTrue(output, f"{args!r} produced no JSON output")
        try:
            value = json.loads(output)
        except json.JSONDecodeError as error:
            self.fail(f"{args!r} emitted invalid JSON: {error}\nstdout:\n{output}")
        return value

    def json_stream(self, *args, expected=0):
        """Read the build's JSON stream: edit report, then final size report."""
        output = self.command(*args, expected=expected).stdout.strip()
        self.assertTrue(output, f"{args!r} produced no JSON output")
        decoder = json.JSONDecoder()
        values, offset = [], 0
        while offset < len(output):
            while offset < len(output) and output[offset].isspace():
                offset += 1
            if offset >= len(output):
                break
            try:
                value, offset = decoder.raw_decode(output, offset)
            except json.JSONDecodeError as error:
                self.fail(f"{args!r} emitted invalid JSON at offset {offset}: {error}\nstdout:\n{output}")
            values.append(value)
        self.assertTrue(values, f"{args!r} produced no JSON values")
        return values

    def install_inputs(self, symbols=None, trace=None):
        symbols_path = self.artifacts / "symbols.json"
        trace_path = self.artifacts / "trace.json"
        write_json(symbols_path, symbols or clone(SYMBOLS))
        write_json(trace_path, trace or clone(TRACE))
        return symbols_path, trace_path

    def analyze(self, symbols=None, trace=None, expected=0):
        symbols_path, trace_path = self.install_inputs(symbols, trace)
        report_path = self.artifacts / "report.json"
        plan_path = self.artifacts / "plan.json"
        result = self.command(
            "wasm", "analyze-trace", trace_path,
            "--symbols", symbols_path,
            "--out", report_path,
            "--plan-out", plan_path,
            expected=expected,
        )
        if expected != 0:
            return result, None
        report = json.loads(report_path.read_text(encoding="utf-8"))
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan, report["recommended_plan"])
        return report, plan

    def write_plan(self, plan, *, bundled_symbols=True, name="plan.json"):
        path = self.artifacts / name
        write_json(path, plan)
        if bundled_symbols:
            write_json(Path(str(path) + ".symbols.json"), SYMBOLS)
        return path

    def layered(self, plan_path, *flags, expected=0):
        values = self.json_stream(
            "build", "main.keel", f"--target={TARGET}", "-Oz",
            "--wasm-chunks=layered",
            f"--wasm-split-plan={plan_path}",
            *flags,
            expected=expected,
        )
        # Invalid plans emit one validation object. Dry runs emit one edit
        # report. A successful apply emits the edit report followed by the
        # post-build size report. The ownership checks below only need the
        # first object; apply tests verify the second is present.
        return values[0] if len(values) == 1 else values

    def package_map(self, report):
        return {package["symbol"]["name"]: package for package in report["packages"]}

    def function_map(self, report):
        return {function["symbol"]["fn_id"]: function for function in report["functions"]}

    def diagnostic(self, result, code):
        self.assertFalse(result["ok"], result)
        matches = [error for error in result["errors"] if error["code"] == code]
        self.assertTrue(matches, f"missing {code}: {result}")
        for error in matches:
            self.assertTrue(error["message"] and error["hint"],
                            f"{code} diagnostic lacks actionable text: {error}")
        return matches


class AnalyzerOwnershipTests(CompilerTestCase):
    def test_analysis_owns_partitions_sizes_and_functions(self):
        report, _ = self.analyze()
        self.assertEqual(report["total_function_bytes"], 100, "function byte denominator")
        self.assertEqual(report["boot_hot"]["raw_bytes"], 15, "boot partition bytes")
        self.assertEqual(report["boot_hot"]["pct"], 15, "boot partition percentage")
        self.assertEqual(report["deferred_by_phase"]["open_editor"]["raw_bytes"], 40,
                         "interaction partition bytes")
        self.assertEqual(report["cold_never_called"]["raw_bytes"], 45, "cold partition bytes")
        self.assertEqual(report["cold_never_called"]["pct"], 45, "cold partition percentage")

        functions = self.function_map(report)
        self.assertEqual(functions[0]["classification"], "boot_hot")
        self.assertEqual(functions[1]["classification"], "deferred_by_phase")
        self.assertEqual(functions[2]["classification"], "deferred_by_phase")
        self.assertEqual(functions[8]["classification"], "cold_never_called")
        self.assertEqual(functions[8]["first_touch"]["hit_count"], 0)

    def test_dynamic_first_touch_edge_uses_caller_owner(self):
        report, _ = self.analyze()
        functions = self.function_map(report)
        open_function = functions[1]
        self.assertEqual(open_function["first_touch"]["caller_fn_id"], 0)
        self.assertEqual(functions[open_function["first_touch"]["caller_fn_id"]]["symbol"]["package"], "app",
                         "caller endpoint must resolve to app")
        self.assertEqual(open_function["symbol"]["package"], "route",
                         "callee endpoint must resolve to route")

    def test_package_partitions_and_layer_ownership(self):
        report, _ = self.analyze()
        packages = self.package_map(report)
        self.assertEqual(report["boot_hot_packages"]["raw_bytes"], 100, "boot package bytes")
        self.assertEqual(report["deferred_packages_by_phase"]["open_editor"]["raw_bytes"], 350,
                         "deferred package bytes")
        self.assertEqual(report["cold_never_called_packages"]["raw_bytes"], 660, "cold package bytes")

        expected = {
            "keel_rt_core": ("L0", True),
            "std_core": ("L0Std", True),
            "std.json": ("L0Std", True),
            "util": ("L1", False),
        }
        for name, (layer, immutable) in expected.items():
            package = packages[name]
            self.assertEqual(package["symbol"]["layer"], layer, f"{name} layer")
            self.assertEqual(package["immutable_static"], immutable, f"{name} immutability")

        self.assertTrue(packages["std.json"]["deferred_dependency"],
                        "std.json follows route as a deferred dependency")
        self.assertTrue(packages["util"]["deferred_dependency"],
                        "util follows route as a deferred dependency")
        self.assertFalse(packages["guarded"]["deferred_dependency"],
                         "guarded is directly owned by the boot entry")

    def test_no_suspend_constraint_preserves_exact_call_path(self):
        report, _ = self.analyze()
        self.assertEqual(len(report["no_suspend_constraints"]), 1,
                         "expected exactly one protected edge")
        constraint = report["no_suspend_constraints"][0]
        self.assertEqual(
            (constraint["caller_fn"], constraint["caller_file"], constraint["caller_line"],
             constraint["callee_package"], constraint["cut_file"], constraint["cut_line"]),
            ("view", "main.keel", 12, "guarded", "helper.keel", 7),
            "wrong E0920 call path",
        )

    def test_recommended_plan_and_first_load_savings_agree(self):
        report, plan = self.analyze()
        self.assertEqual(plan["lazy_packages"], ["already", "charts", "pdf", "route"])
        self.assertEqual(report["recommended_plan"]["lazy_packages"], plan["lazy_packages"])
        validation = report["validation"]
        self.assertTrue(validation["ok"], validation)
        self.assertEqual(validation["before_first_load_bytes"], 1000)
        self.assertEqual(validation["after_first_load_bytes"], 300)
        self.assertEqual(validation["saved_bytes"], 700)
        self.assertEqual(validation["saved_pct"], 70)

    def test_hit_order_is_not_ownership_order(self):
        ordered_report, _ = self.analyze()
        reversed_trace = clone(TRACE)
        reversed_trace["hits"] = list(reversed(reversed_trace["hits"]))
        # The analyzer sorts by first_call_order; a reversed array must not
        # change ownership or relationships.
        reordered_report, _ = self.analyze(trace=reversed_trace)
        self.assertEqual(ordered_report, reordered_report,
                         "hit array order changed the complete profile artifact")

    def test_analyzer_rejects_stale_build_and_unknown_function_ids(self):
        _, _ = self.analyze()
        stale = clone(TRACE)
        stale["build_id"] = "stale"
        result, _ = self.analyze(trace=stale, expected=1)
        self.assertIn("trace and symbols build_id mismatch",
                      (result.stdout + result.stderr).lower())

        unknown = clone(TRACE)
        unknown["hits"][0]["fn_id"] = 1000
        result, _ = self.analyze(trace=unknown, expected=1)
        self.assertIn("invalid first-touch event",
                      (result.stdout + result.stderr).lower())

    def test_phase_index_disambiguates_repeated_phase_names(self):
        symbols_path, _ = self.install_inputs()
        trace = {
            "schema": "keel.wasm-trace.v1",
            "build_id": SYMBOLS["build_id"],
            "phases": [
                {"name": "boot", "start_ms": 0, "end_ms": 1},
                {"name": "interaction", "start_ms": 1, "end_ms": 1},
                {"name": "boot", "start_ms": 1, "end_ms": 2},
            ],
            "hits": [
                {"fn_id": 0, "first_call_order": 0, "first_call_ms": 1, "phase": "boot",
                 "caller_fn_id": NO_CALLER, "hit_count": 1, "phase_index": 0},
                {"fn_id": 1, "first_call_order": 1, "first_call_ms": 1, "phase": "boot",
                 "caller_fn_id": 0, "hit_count": 1, "phase_index": 2},
            ],
            "total_unique_functions": 2,
        }
        report, _ = self.analyze(symbols=clone(SYMBOLS), trace=trace)
        functions = self.function_map(report)
        self.assertEqual(report["boot_hot"]["raw_bytes"], 15)
        self.assertEqual(report["deferred_by_phase"]["boot"]["raw_bytes"], 20)
        self.assertEqual(functions[1]["first_touch"]["phase_index"], 2)
        self.assertEqual(functions[1]["classification"], "deferred_by_phase")
        self.assertEqual(report["deferred_packages_by_phase"]["boot"]["raw_bytes"], 200)
        self.assertEqual(functions[1]["first_touch"]["caller_fn_id"], 0)
        self.assertEqual(functions[1]["symbol"]["package"], "route")

    def test_direct_no_suspend_cut_and_boundary_ownership(self):
        symbols = clone(SYMBOLS)
        symbols["functions"][3]["calls"] = [{"callee_fn_id": 5, "suspendable_boundary": False, "line": 13}]
        trace = clone(TRACE)
        trace["build_id"] = symbols["build_id"]
        report, plan = self.analyze(symbols=symbols, trace=trace)
        self.assertEqual(len(report["no_suspend_constraints"]), 1)
        constraint = report["no_suspend_constraints"][0]
        self.assertEqual((constraint["caller_fn"], constraint["callee_package"],
                          constraint["cut_file"], constraint["cut_line"]),
                         ("view", "guarded", "main.keel", 13))
        separated = clone(symbols)
        separated["functions"][3]["calls"][0]["suspendable_boundary"] = True
        separated_report, separated_plan = self.analyze(symbols=separated, trace=trace)
        self.assertEqual(separated_report["no_suspend_constraints"], [],
                         "boundary must stop protected-edge propagation")
        cut = clone(plan)
        cut["lazy_packages"].append("guarded")
        cut["rewrite_imports"].append({"file": "main.keel", "target_package": "guarded", "make_lazy": True})
        # Use the original unseparated symbols for the plan so the diagnostic
        # is driven by the public plan validator.
        plan_path = self.write_plan(cut, bundled_symbols=False, name="direct-cut.json")
        write_json(Path(str(plan_path) + ".symbols.json"), symbols)
        result = self.layered(plan_path, "--apply-plan", expected=1)
        error = self.diagnostic(result, "E0920")[0]
        self.assertEqual((error["package"], error["file"], error["line"]),
                         ("guarded", "main.keel", 13), "direct E0920 source")

    def test_net_savings_guidance_matches_first_load_economics(self):
        self.command("check", "main.keel", f"--target={TARGET}")

        def analyze_net(name, *, cold_raw=180, cold_gzip=90, app_bytes=1140, monolith_gzip=570,
                        add_already=False):
            symbols = {
                "schema": "keel.wasm-trace-symbols.v1",
                "build_id": f"net-savings-{name}",
                "entry": "app",
                "monolithic_app_bytes": app_bytes,
                "eager_std_bytes": 0,
                "packages": [
                    {"name": "app", "layer": "L2", "raw_bytes": 1000, "gzip_bytes": 500},
                    {"name": "cold", "layer": "L1", "raw_bytes": cold_raw, "gzip_bytes": cold_gzip},
                ],
                "functions": [],
                "imports": [{"file": "main.keel", "source_package": "app",
                             "target_package": "cold", "is_lazy": False}],
                "source_hashes": {},
                "target": TARGET,
                "monolithic_wasm_gzip_bytes": monolith_gzip,
                "layered_loader_gzip_bytes": 2850,
            }
            if add_already:
                symbols["packages"].append(
                    {"name": "already", "layer": "L2", "raw_bytes": 1000, "gzip_bytes": 500})
                symbols["imports"].append({"file": "main.keel", "source_package": "app",
                                          "target_package": "already", "is_lazy": True})
            trace = {
                "schema": "keel.wasm-trace.v1",
                "build_id": symbols["build_id"],
                "phases": [{"name": "boot", "start_ms": 0, "end_ms": 1}],
                "hits": [],
                "total_unique_functions": 0,
            }
            report, plan = self.analyze(symbols=symbols, trace=trace)
            return report, plan

        tiny, tiny_plan = analyze_net("tiny")
        self.assertEqual(tiny_plan["lazy_packages"], ["cold"])
        self.assertTrue(tiny["validation"]["ok"])
        self.assertEqual(tiny["validation"]["errors"], [])
        self.assertEqual(tiny["validation"]["after_first_load_bytes"], 1000)
        self.assertEqual(tiny["estimated_monolith_wasm_gzip_bytes"], 570)
        self.assertEqual(tiny["estimated_layered_overhead_gzip_bytes"], 3126)
        self.assertEqual(tiny["estimated_cold_deferred_bytes"], 90)
        self.assertEqual(tiny["estimated_first_load_delta_bytes"], 3036)
        self.assertFalse(tiny["net_savings_positive"])
        self.assertEqual(tiny["recommendation"], "keep_standalone")
        self.assertTrue(tiny["warnings"])

        substantial, substantial_plan = analyze_net(
            "substantial", cold_raw=8000, cold_gzip=4000, app_bytes=8960, monolith_gzip=4480)
        self.assertTrue(substantial["validation"]["ok"])
        self.assertTrue(substantial["net_savings_positive"])
        self.assertEqual(substantial["estimated_first_load_delta_bytes"], -874)
        self.assertEqual(substantial["recommendation"], "split")
        self.assertEqual(substantial["warnings"], [])
        # The analyzer's validation is the existing public plan-validation
        # artifact; the source project does not contain the synthetic `cold`
        # package, so no CLI apply is expected here.
        self.assertTrue(substantial["validation"]["ok"])
        self.assertTrue(substantial["validation"]["net_savings_positive"])

        even, _ = analyze_net("even", cold_raw=8000, cold_gzip=3126,
                              app_bytes=8960, monolith_gzip=3606)
        self.assertTrue(even["validation"]["ok"])
        self.assertEqual(even["estimated_first_load_delta_bytes"], 0)
        self.assertFalse(even["net_savings_positive"])

        layered, _ = analyze_net("layered", cold_raw=8000, cold_gzip=3126,
                                 app_bytes=8960, monolith_gzip=3606, add_already=True)
        self.assertTrue(layered["validation"]["ok"])
        self.assertEqual(layered["estimated_layered_overhead_gzip_bytes"], 256)
        self.assertEqual(layered["estimated_cold_deferred_bytes"], 3126)
        self.assertTrue(layered["net_savings_positive"])

    def test_phase_index_rejections_report_the_trace_artifact(self):
        trace = {
            "schema": "keel.wasm-trace.v1",
            "build_id": SYMBOLS["build_id"],
            "phases": [
                {"name": "boot", "start_ms": 0, "end_ms": 1},
                {"name": "interaction", "start_ms": 1, "end_ms": 1},
                {"name": "boot", "start_ms": 1, "end_ms": 2},
            ],
            "hits": [
                {"fn_id": 0, "first_call_order": 0, "first_call_ms": 1, "phase": "boot",
                 "caller_fn_id": NO_CALLER, "hit_count": 1, "phase_index": 0},
                {"fn_id": 1, "first_call_order": 1, "first_call_ms": 1, "phase": "boot",
                 "caller_fn_id": 0, "hit_count": 1, "phase_index": 1},
            ],
            "total_unique_functions": 2,
        }
        symbols_path, _ = self.install_inputs()
        cases = [
            ("missing-index", lambda value: value["hits"][1].pop("phase_index")),
            ("wrong-interval", lambda value: value["hits"][1].__setitem__("phase_index", 1)),
            ("out-of-range", lambda value: value["hits"][1].__setitem__("phase_index", 3)),
            ("non-monotonic", lambda value: (
                value["hits"][0].__setitem__("phase_index", 2),
                value["hits"][0].__setitem__("first_call_ms", 0),
                value["hits"][1].__setitem__("phase_index", 2),
            )),
            ("index-before-legacy", lambda value: (
                value["hits"][0].__setitem__("phase_index", 2),
                value["hits"][0].__setitem__("first_call_ms", 1),
                value["hits"][1].__setitem__("phase_index", 0),
            )),
        ]
        for name, mutate in cases:
            with self.subTest(name=name):
                candidate = clone(trace)
                mutate(candidate)
                trace_path = self.artifacts / f"bad-trace-{name}.json"
                write_json(trace_path, candidate)
                result = self.command(
                    "wasm", "analyze-trace", trace_path, "--symbols", symbols_path,
                    expected=1,
                )
                diagnostic = (result.stdout + result.stderr).lower()
                self.assertTrue(
                    "invalid first-touch phase" in diagnostic or
                    "ambiguous legacy first-touch phase" in diagnostic or
                    "first-touch phase indices are out of order" in diagnostic,
                    diagnostic,
                )

    def _write_symbols(self):
        path = self.artifacts / "symbols.json"
        write_json(path, SYMBOLS)
        return path


class ValidationTests(CompilerTestCase):
    def test_baseline_plan_is_valid_and_reports_raw_savings(self):
        _, plan = self.analyze()
        result = self.layered(self.write_plan(plan), "--apply-plan", "--dry-run")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["edits"][0]["before"], "import route")
        self.assertEqual(result["edits"][0]["after"], "lazy import route")
        self.assertEqual(result["edits"][0]["line"], 4)
        self.assertEqual(result["edits"][1]["after"], "lazy import charts as ch")
        self.assertEqual(result["edits"][1]["line"], 5)
        self.assertEqual(
            result["edits"][2]["after"],
            "lazy import pdf.{\n    Export, // Keep this item comment.\n}",
        )
        self.assertEqual(result["edits"][2]["line"], 6)
        self.assertTrue(all(not edit["applied"] for edit in result["edits"]))

    def test_validation_rejects_immutable_and_unknown_packages_with_owner(self):
        _, valid = self.analyze()
        cases = [
            ("keel_rt_core", "E_SPLIT_IMMUTABLE"),
            ("std_core", "E_SPLIT_IMMUTABLE"),
            ("std.json", "E_SPLIT_IMMUTABLE"),
            ("does_not_exist", "E_SPLIT_UNKNOWN_PKG"),
            ("app", "E_SPLIT_ENTRY"),
        ]
        for package, code in cases:
            invalid = clone(valid)
            invalid["lazy_packages"].append(package)
            result = self.layered(self.write_plan(invalid, name=f"{package}-invalid.json"),
                                  "--apply-plan", expected=1)
            match = self.diagnostic(result, code)
            self.assertEqual(match[0]["package"], package, f"{code} package owner")

    def test_groups_prefetch_and_entry_co_fetch_are_exact(self):
        _, plan = self.analyze()
        scoped = clone(plan)
        scoped["prefetch_hints"] = {"entry settings": ["route", "charts"]}
        prefetch_path = self.write_plan(scoped, name="prefetch.json")
        result = self.json_output(
            "build", "main.keel", f"--target={TARGET}", "-Oz",
            "--wasm-chunks=layered",
            f"--wasm-split-plan={prefetch_path}",
            "-o", "prefetch-out",
        )
        self.assertTrue(result["ok"], result)

        importmap = json.loads(
            (self.project / "prefetch-out/importmap.json").read_text(encoding="utf-8"))
        route = next(key for key in importmap["imports"] if key.startswith("keel:route@"))
        charts = next(key for key in importmap["imports"] if key.startswith("keel:charts@"))
        startup = importmap["prefetch"]["entry settings"]
        self.assertEqual(set(startup), {
            route, charts,
            next(key for key in importmap["imports"] if key.startswith("keel:keel_rt_core@")),
            next(key for key in importmap["imports"] if key.startswith("keel:std_core@")),
        }, "entry-scoped prefetch must close over route, charts and runtime chunks")

        grouped = clone(plan)
        grouped["package_groups"] = {"graph": ["route", "charts"]}
        result = self.layered(self.write_plan(grouped, name="grouped.json"), "--apply-plan", "--dry-run")
        self.assertTrue(result["ok"], result)
        # The group must be represented in the edit report's plan-independent
        # JSON fields and in the generated layout. The source remains untouched
        # during a dry run.
        self.command(
            "build", "main.keel", f"--target={TARGET}", "-Oz",
            "--wasm-chunks=layered",
            f"--wasm-split-plan={self.write_plan(grouped, name='grouped-build.json')}",
            "-o", "grouped-out",
        )
        map_path = self.project / "grouped-out/importmap.json"
        self.assertTrue(map_path.is_file(), f"layered build did not emit {map_path}")
        importmap = json.loads(map_path.read_text(encoding="utf-8"))
        route = next(key for key in importmap["imports"] if key.startswith("keel:route@"))
        charts = next(key for key in importmap["imports"] if key.startswith("keel:charts@"))
        self.assertIn(charts, importmap["prefetch"][route],
                      "graph group must prefetch charts when route is requested")
        self.assertIn(route, importmap["prefetch"][charts],
                      "graph group must prefetch route when charts is requested")

    def test_build_id_unknown_entry_and_cycle_are_rejected(self):
        _, plan = self.analyze()
        stale = clone(plan)
        stale["build_id"] = "stale"
        result = self.layered(self.write_plan(stale, name="stale.json"), "--apply-plan", expected=1)
        self.diagnostic(result, "E_SPLIT_BUILD_ID")

        invalid = clone(plan)
        invalid["entry"] = "does_not_exist"
        result = self.layered(self.write_plan(invalid, name="entry.json"), "--apply-plan", expected=1)
        self.diagnostic(result, "E_SPLIT_ENTRY")

        cycle_symbols = clone(SYMBOLS)
        cycle_symbols["imports"] += [
            {"file": "guard.keel", "source_package": "guarded", "target_package": "util", "is_lazy": False},
            {"file": "util.keel", "source_package": "util", "target_package": "guarded", "is_lazy": False},
        ]
        cycle_plan_path = self.write_plan(plan, bundled_symbols=False, name="cycle.json")
        write_json(Path(str(cycle_plan_path) + ".symbols.json"), cycle_symbols)
        result = self.layered(cycle_plan_path, "--apply-plan", expected=1)
        self.diagnostic(result, "E_SPLIT_CYCLE")

    def test_startup_prefetch_drops_deferred_savings(self):
        _, plan = self.analyze()
        startup = clone(plan)
        startup["prefetch_hints"] = {"app": ["already", "charts", "pdf", "route"]}
        result = self.layered(self.write_plan(startup, name="startup.json"),
                              "--apply-plan", "--dry-run")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["estimated_cold_deferred_bytes"], 0,
                         "startup prefetch leaves no cold deferred bytes")
        self.assertFalse(result["net_savings_positive"], result)
        self.assertEqual(result["recommendation"], "keep_monolith")


class ApplyTests(CompilerTestCase):
    def source(self):
        return (self.project / "main.keel").read_text(encoding="utf-8")

    def expected_source(self, edits):
        source = SOURCE
        for edit in edits:
            target = edit["before"]
            offset = source.find(target, source.find("\nimport route") + 1)
            self.assertNotEqual(offset, -1, f"reported edit target missing: {edit}")
            source = source[:offset] + edit["after"] + source[offset + len(target):]
        return source

    def test_dry_run_keeps_source_and_reports_size_warning(self):
        _, plan = self.analyze()
        before = self.source()
        result = self.layered(self.write_plan(plan), "--apply-plan", "--dry-run")
        self.assertTrue(result["ok"] and result["dry_run"])
        self.assertFalse(result["net_savings_positive"])
        self.assertEqual(result["recommendation"], "keep_monolith")
        self.assertTrue(result["warnings"])
        self.assertEqual(len(result["edits"]), 3)
        self.assertTrue(all(not edit["applied"] for edit in result["edits"]))
        self.assertEqual(self.source(), before, "dry run changed source bytes")

    def test_apply_reports_exact_edits_and_is_idempotent(self):
        _, plan = self.analyze()
        plan_path = self.write_plan(plan, name="apply.json")
        stream = self.layered(plan_path, "--apply-plan")
        self.assertIsInstance(stream, list, "successful apply must emit edit and size reports")
        self.assertEqual(len(stream), 2, stream)
        first, final = stream
        self.assertTrue(first["ok"] and not first["dry_run"])
        self.assertEqual(len(first["edits"]), 3)
        self.assertTrue(all(edit["applied"] for edit in first["edits"]))
        expected = self.expected_source(first["edits"])
        self.assertEqual(self.source(), expected,
                         "reported import diffs did not match file changes")

        second_stream = self.layered(plan_path, "--apply-plan")
        self.assertIsInstance(second_stream, list, second_stream)
        second = second_stream[0]
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["edits"], [], "rewrite is not idempotent")
        self.assertEqual(self.source(), expected,
                         "idempotent pass changed source bytes")

    def test_lock_failure_and_invalid_plan_leave_source_untouched(self):
        _, plan = self.analyze()
        plan_path = self.write_plan(plan, name="apply.json")
        before = self.source()
        (self.project / ".keel-cache").write_text("unavailable lock directory", encoding="utf-8")
        result = self.layered(plan_path, "--apply-plan", expected=1)
        self.assertFalse(result["ok"], result)
        self.assertTrue(all(not edit["applied"] for edit in result["edits"]), result)
        self.assertEqual(self.source(), before, "lock failure allowed a source write")
        (self.project / ".keel-cache").unlink()

        invalid = clone(plan)
        invalid["lazy_packages"].append("guarded")
        invalid["rewrite_imports"].append(
            {"file": "main.keel", "target_package": "guarded", "make_lazy": True})
        result = self.layered(self.write_plan(invalid, name="invalid.json"),
                              "--apply-plan", expected=1)
        self.assertFalse(result["ok"], result)
        errors = result["errors"]
        guarded = [error for error in errors if error["package"] == "guarded"]
        self.assertTrue(guarded, result)
        self.assertEqual(guarded[0]["code"], "E0920", guarded[0])
        self.assertEqual(self.source(), before, "invalid plan touched source")

    def test_apply_does_not_rewrite_malformed_source(self):
        _, plan = self.analyze()
        malformed = self.source() + "\nfn missing_close() {\n"
        (self.project / "main.keel").write_text(malformed, encoding="utf-8")
        result = self.layered(self.write_plan(plan, bundled_symbols=False, name="malformed.json"),
                              "--apply-plan", expected=1)
        self.assertFalse(result["ok"], result)
        self.assertTrue(all(not edit["applied"] for edit in result["edits"]))
        self.assertEqual(self.source(), malformed, "invalid source was rewritten")

    def test_apply_does_not_rewrite_with_a_stale_fingerprint(self):
        # A live profiling build supplies the real BLAKE3 source hashes. The
        # synthetic fixture omits hashes because the test cannot recreate them.
        trace = self.work / "stale-trace.wasm"
        self.command(
            "build", "main.keel", f"--target={TARGET}", "-Oz",
            "--wasm-trace", "-o", trace,
        )
        symbols_path = Path(str(trace) + ".symbols.json")
        symbols = json.loads(symbols_path.read_text(encoding="utf-8"))
        self.assertTrue(symbols["source_hashes"], "live trace did not publish source hashes")
        # Turn the live symbols into a one-package serialization independent of
        # the exact package set: keep the entry package and source hashes, then
        # use the original fixture's plan/symbol contract for the edit.
        live_symbols = clone(SYMBOLS)
        live_symbols["build_id"] = symbols["build_id"]
        live_symbols["source_hashes"] = symbols["source_hashes"]
        plan = {
            "schema": "keel.wasm-split-plan.v1",
            "build_id": symbols["build_id"],
            "entry": "app",
            "lazy_packages": ["charts", "pdf", "route"],
            "eager_packages": [],
            "package_groups": {},
            "prefetch_hints": {},
            "rewrite_imports": [
                {"file": "main.keel", "target_package": "charts", "make_lazy": True},
                {"file": "main.keel", "target_package": "pdf", "make_lazy": True},
                {"file": "main.keel", "target_package": "route", "make_lazy": True},
            ],
            "rationale": "",
        }
        plan_path = self.write_plan(plan, bundled_symbols=False, name="stale.json")
        write_json(Path(str(plan_path) + ".symbols.json"), live_symbols)
        stale_source = self.source() + "\n// Changed after profiling.\n"
        (self.project / "main.keel").write_text(stale_source, encoding="utf-8")
        result = self.layered(plan_path, "--apply-plan", expected=1)
        first = result[0] if isinstance(result, list) else result
        self.assertFalse(first["ok"], first)
        self.assertEqual(self.source(), stale_source)

    def test_unbalanced_source_is_blocked_before_write(self):
        _, plan = self.analyze()
        symbols = clone(SYMBOLS)
        symbols["source_hashes"] = {}
        plan_path = self.write_plan(plan, bundled_symbols=False, name="unchecked.json")
        write_json(Path(str(plan_path) + ".symbols.json"), symbols)
        malformed = self.source() + "\nfn missing_close() {\n"
        (self.project / "main.keel").write_text(malformed, encoding="utf-8")
        result = self.layered(plan_path, "--apply-plan", expected=1)
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.source(), malformed)
        self.assertTrue(any("invalid Keel" in edit["blocked_reason"] for edit in result["edits"]),
                        result)

    def test_apply_can_undo_a_lazy_route_in_one_edit(self):
        _, plan = self.analyze()
        plan_path = self.write_plan(plan, name="apply.json")
        first = self.layered(plan_path, "--apply-plan")[0]
        self.assertTrue(first["ok"], first)

        eager_symbols = clone(SYMBOLS)
        eager_symbols["source_hashes"] = {}
        eager_symbols["imports"][0]["is_lazy"] = True
        undo = clone(plan)
        undo["lazy_packages"].remove("route")
        undo["rewrite_imports"][2]["make_lazy"] = False
        undo_path = self.write_plan(undo, bundled_symbols=False, name="undo.json")
        write_json(Path(str(undo_path) + ".symbols.json"), eager_symbols)

        stream = self.layered(undo_path, "--apply-plan")
        self.assertIsInstance(stream, list, stream)
        result = stream[0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["edits"]), 1, result)
        edit = result["edits"][0]
        self.assertEqual((edit["before"], edit["after"], edit["applied"]),
                         ("lazy import route", "import route", True))
        expected = SOURCE.replace("import charts as ch", "lazy import charts as ch")
        expected = expected.replace("import pdf.{", "lazy import pdf.{")
        self.assertEqual(self.source(), expected,
                         "undo did not restore the original source bytes")


class CodecAndLockGaps(unittest.TestCase):
    """Record original predicates that the public CLI cannot observe."""

    def test_json_codec_constructor_round_trips(self):
        self.skipTest("UNCOVERED: JSON codec constructor/parse round trips, Unicode escaping, "
                      "schema rejection, and legacy field defaults: `WasmTraceSymbols`, "
                      "`WasmRuntimeTrace`, `WasmSplitPlan`, `WasmSplitValidation`, and "
                      "`WasmApplyPlanResult` have no public constructor command; only files "
                      "emitted by the CLI are readable black-box artifacts.")

    def test_source_application_lock_is_unobservable(self):
        self.skipTest("UNCOVERED: the in-process `.keel-cache` lock, concurrent second-applier "
                      "waiting, loser edit suppression, and atomic staged-source failure paths "
                      "require `apply_wasm_split_plan` in-process; the CLI does not expose a "
                      "lock hook or concurrent apply command.")

    def test_parse_rejection_observable_only_through_cli(self):
        self.skipTest("UNCOVERED: direct malformed-plan and malformed-trace parse rejection "
                      "is not a separate black-box artifact. The CLI exit status and `error:` "
                      "line are observable, but the exact `invalid_argument` exception and "
                      "constructor-level duplicate-schema behavior are not.")

    def test_synthetic_prefetch_savings_numbers_are_not_exported(self):
        self.skipTest("UNCOVERED: original `validate_wasm_split_plan` predicates "
                      "`after_first_load_bytes == 300` after `prefetch_hints['entry settings'] "
                      "= {'route', 'charts'}`, and `after_first_load_bytes == 810` plus "
                      "`saved_pct == 19` after adding `prefetch_hints['app'] = {'route', 'util'}` "
                      "and `package_groups['graph'] = {'route', 'charts'}`; the only CLI emitter "
                      "replaces the synthetic raw-byte validation object with physical chunk "
                      "sizes during `finish_wasm_split`, and no command emits the standalone raw "
                      "validation artifact.")

    def test_blocked_edit_report_for_an_invalid_plan_is_not_exported(self):
        self.skipTest("UNCOVERED: original `apply_wasm_split_plan` predicates that a guarded "
                      "invalid plan emits a `WasmApplyPlanResult` edit with `blocked_reason` "
                      "starting `E0920:` and `applied == false`; the CLI short-circuits invalid "
                      "plans to `WasmSplitValidation` before applying, so the structured E0920 "
                      "error is observable but the blocked edit report is not.")


def compiler_from_environment():
    for value in (os.environ.get("KEELC"), os.environ.get("KEELC_BIN")):
        if value:
            return value
    root = Path(__file__).resolve().parents[2]
    candidates = [
        root / "build/macos-arm64-release/keelc",
        root / "build/macos-arm64-debug/keelc",
        root / "build/linux-x64-release/keelc",
        root / "build/linux-x64-debug/keelc",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("keelc")
    return found


def load_compiler(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path, nargs="?")
    args = parser.parse_args(argv)
    compiler = args.compiler or compiler_from_environment()
    if compiler is None:
        parser.error("pass the build's public keelc path or set KEELC")
    compiler = Path(compiler).resolve()
    if not compiler.is_file() or not os.access(compiler, os.X_OK):
        parser.error(f"keelc is not executable: {compiler}")
    return compiler


if __name__ == "__main__":
    CompilerTestCase.compiler = load_compiler(sys.argv[1:])
    unittest.main(argv=[sys.argv[0]], verbosity=2)
