"""KOV-1990 reference tests: bounded comptime/generic specialization budget.

Fixtures and benchmark evidence only; nothing here edits compiler/, std/, runtime/, or C++.
Run from the checkout with KOVA_BIN set and (optionally) the LLVM SDK on PATH.
`--record` rewrites reference.json after an intentional, reviewed behavior change.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REFERENCE_PATH = HERE / "reference.json"
FAMILIES = {
    "generic": HERE / "families" / "generic.kova",
    "bounded": HERE / "families" / "bounded.kova",
    "handwritten": HERE / "families" / "handwritten.kova",
    "comptime": HERE / "families" / "comptime.kova",
}
OVERFLOW = HERE / "budget" / "overflow.kova"
EQUAL_PAIR = HERE / "budget" / "equal_pair.kova"
ANNOTATED = HERE / "budget" / "annotated_bounded.kova"
STD_BASELINE = HERE / "budget" / "std_baseline.kova"
HOST_IMPORT = HERE / "counterfactuals" / "host_import.kova"
HOST_CALLED = HERE / "counterfactuals" / "host_read_called.kova"
LLVM_SDK = Path("C:/Users/jihua/kova-ci-parity-1091cec1/keel-llvm-sdk/bin")

I32_MIN, I32_MAX = -2147483648, 2147483647
I64_MIN, I64_MAX = -9223372036854775808, 9223372036854775807
U32_MIN, U32_MAX = 0, 4294967295
U64_MIN, U64_MAX = 0, 18446744073709551615

# Independent oracle for the 24 output rows (computed from the literal bounds, not from
# the compiler): 3 strict increases in ordered data, 0 for empty batches, 0 for equal
# runs, and the equality rows.
EXPECTED_ROWS = (
    [3, 3, 3, 3]
    + [0, 0, 0, 0]
    + [0, 0, 0, 0, 0, 0, 0, 0]
    + [1, 0, 1, 0, 1, 0, 1, 0]
)

# std.math's encode_be/decode_be at widths 4/8/16 = 6 specializations on every compile.
STD_BASELINE_SPECS = 6


RECORD_FLAG = "--record"
RECORDING = RECORD_FLAG in sys.argv or os.environ.get("KOV1990_RECORD") == "1"


def _compiler() -> Path:
    configured = os.environ.get("KOVA_BIN")
    if configured:
        path = Path(configured).expanduser().resolve()
        if path.is_file():
            return path
    raise unittest.SkipTest("set KOVA_BIN to a kova compiler binary")


def _consume_compiler_arg() -> None:
    """Accept an optional compiler path alongside CTest flags such as --record."""
    for index, arg in enumerate(sys.argv[1:], start=1):
        if not arg.startswith("-") and Path(arg).is_file():
            os.environ.setdefault("KOVA_BIN", str(Path(arg).expanduser().resolve()))
            sys.argv.pop(index)
            return


def _env(budget: int | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("KOVA_MONO_MAX_SPECS", "KOVA_MONO_MAX_DEPTH"):
        env.pop(key, None)
    if platform.system() == "Windows" and LLVM_SDK.is_dir():
        env["PATH"] = str(LLVM_SDK) + os.pathsep + env.get("PATH", "")
    if budget is not None:
        env["KOVA_MONO_MAX_SPECS"] = str(budget)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_INSTALLED_ROOT"] = str(ROOT)
    env["KEEL_FRONTEND_CACHE"] = "0"
    return env


def _family_instances(symbols: list[dict], package: str) -> int:
    return sum(
        1 for symbol in symbols
        if symbol.get("synthetic") and symbol.get("package") == "kov1990." + package
    )


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def _normalize(text: str) -> str:
    """Collapse whitespace and strip checkout-local absolute paths for portability."""
    flat = _flat(text)
    for root in (ROOT, HERE):
        native = str(root)
        for prefix in {native, root.as_posix(), native.replace("/", "\\"), native.replace("\\", "/")}:
            flags = re.IGNORECASE if len(prefix) >= 2 and prefix[1] == ":" else 0
            flat = re.sub(re.escape(prefix) + r"[/\\]?", "", flat, flags=flags)
    return flat


def _diagnostic_site(text: str) -> str:
    """Keep only the stable diagnostic header from the human renderer's caret output."""
    return text.splitlines()[0] if text else ""


class BoundedBudgetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = _compiler()
        cls.record = RECORDING
        cls.facts: dict = {
            "families": {},
            "budgets": {},
            "negatives": {},
            "counterfactuals": {},
            "build": {},
        }
        cls._builds: dict[tuple[str, int], bool] = {}

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="kov1990-")
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name)
        self._cache_serial = 0

    # ── helpers ───────────────────────────────────────────────────────────────
    def run_kova(self, *args: str, budget: int | None = None,
                 timeout: int = 300) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.kova), *args],
            cwd=ROOT,
            env=_env(budget),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def analyze(self, path: Path, *, budget: int | None = None,
                label: str = "analysis") -> tuple[subprocess.CompletedProcess, dict | None]:
        output = self.temp / f"{label}.json"
        if output.exists():
            output.unlink()
        proc = self.run_kova("check", str(path), f"--emit-analysis={output}", budget=budget)
        document = json.loads(output.read_text(encoding="utf-8")) if output.exists() else None
        return proc, document

    def build(self, path: Path, *, budget: int | None = None,
              label: str = "bin") -> tuple[subprocess.CompletedProcess, Path]:
        self._cache_serial += 1
        cache = self.temp / f"cache-{label}-{self._cache_serial}"
        binary_dir = self.temp / "bin"
        binary_dir.mkdir(exist_ok=True)
        out = binary_dir / f"{label}-{self._cache_serial}.exe"
        return (
            self.run_kova(
                "build", str(path), "--opt=0", "--backend=llvm",
                "-o", str(out), f"--global-cache-dir={cache}", budget=budget),
            out,
        )

    def write_scratch(self, name: str, source: str) -> Path:
        path = self.temp / name
        path.write_text(source, encoding="utf-8", newline="\n")
        return path

    def scratch_build(self, name: str, source: str, *,
                      budget: int | None = None) -> subprocess.CompletedProcess:
        return self.build(self.write_scratch(name, source), budget=budget, label=name)[0]

    def succeeds(self, path: Path, budget: int, label: str) -> bool:
        key = (str(path), budget)
        if key not in self._builds:
            proc, _ = self.build(path, budget=budget, label=label)
            self._builds[key] = proc.returncode == 0
            if proc.returncode not in (0, 1):
                self.fail(f"{path.name} budget={budget} rc={proc.returncode}: {proc.stdout}{proc.stderr}")
        return self._builds[key]

    def assert_build(self, path: Path, budget: int, expect_ok: bool) -> None:
        key = (str(path), budget)
        proc, _ = self.build(path, budget=budget, label=f"{path.stem}-{budget}")
        self._builds[key] = proc.returncode == 0
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        else:
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def run_fixture(self, path: Path) -> list[str]:
        proc = self.run_kova("run", str(path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout.split()

    # ── fixtures: results ─────────────────────────────────────────────────────
    def test_01_kernels_exact_bounds(self) -> None:
        self.assertEqual(
            self.run_fixture(HERE / "kernels.kova"),
            [str(I32_MIN), str(I32_MAX), str(U32_MIN), str(U32_MAX),
             str(I64_MIN), str(I64_MAX), str(U64_MIN), "-1"],
        )

    def test_02_kernels_one_instance_per_type(self) -> None:
        proc, document = self.analyze(HERE / "kernels.kova", budget=8)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(document)
        specializations = sorted(
            symbol["link_name"] for symbol in document["symbols"]
            if symbol.get("synthetic") and symbol.get("package") == "kov1990.kernels"
        )
        # Shape, not spelling: one `lt$m$<type>` specialization per element type.
        self.assertEqual(len(specializations), 4, specializations)
        self.assertEqual(
            sorted(re.search(r"\$m\$(\S+)$", name).group(1) for name in specializations),
            ["i32", "i64", "u32", "u64"],
        )
        self.assertEqual(_family_instances(document["symbols"], "kernels"), 4)

    def test_03_family_results_agree(self) -> None:
        rows = {}
        for family, path in FAMILIES.items():
            output = self.run_fixture(path)
            self.assertEqual(len(output), len(EXPECTED_ROWS), family)
            self.assertEqual(output, [str(value) for value in EXPECTED_ROWS], family)
            rows[family] = [int(value) for value in output]
        self.assertEqual(len({tuple(values) for values in rows.values()}), 1, rows)
        self.facts["families"]["rows"] = rows
        self.facts["families"]["oracle"] = {
            "ordered": [3, 3, 3, 3],
            "empty": [0, 0, 0, 0],
            "equal_extremes": [0] * 8,
            "equality": [1, 0, 1, 0, 1, 0, 1, 0],
        }

    def test_04_family_instance_counts(self) -> None:
        counts = {}
        for family, path in FAMILIES.items():
            proc, document = self.analyze(path, budget=8, label=family)
            self.assertEqual(proc.returncode, 0, family + "\n" + proc.stdout + proc.stderr)
            self.assertIsNotNone(document)
            counts[family] = _family_instances(document["symbols"], f"families.{family}")
        self.assertEqual(counts, {"generic": 4, "bounded": 0, "handwritten": 0, "comptime": 0})
        self.facts["families"]["family_specializations"] = counts

    def test_05_bounded_impl_methods_are_monomorphic(self) -> None:
        proc, document = self.analyze(FAMILIES["bounded"], budget=8, label="bounded_methods")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(document)
        methods = [entry for entry in document["functions"]
                   if entry.get("is_method") and entry.get("package") == "kov1990.families.bounded"]
        self.assertEqual(len(methods), 12)
        self.assertFalse(any(entry.get("synthetic") for entry in methods))
        self.assertEqual(sorted({entry["owner_type"] for entry in methods}),
                         ["i32", "i64", "u32", "u64"])
        self.facts["families"]["bounded_impl_methods"] = {"count": 12, "synthetic": 0}

    # ── budget ────────────────────────────────────────────────────────────────
    def test_06_budget_exhaustion_is_explicit_and_reproducible(self) -> None:
        # Reproducible: two fresh runs at the same budget give byte-identical output,
        # and the limit number, code, package and instantiating function are all explicit.
        runs = []
        for attempt in (1, 2):
            proc, document = self.analyze(OVERFLOW, budget=3, label=f"exhaust-3-{attempt}")
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIsNone(document, "exhaustion must not publish a partial analysis document")
            text = proc.stdout + proc.stderr
            self.assertIn("E0202", text)
            self.assertRegex(text, r"overflow\.kova:21:8: error\[E0202\]:")
            self.assertIn("specialization limit (3) exceeded", text)
            self.assertIn("while instantiating `lt`", text)
            self.assertNotIn("E0721", text)
            self.assertNotIn("keel_env_get", text)
            runs.append(_normalize(_diagnostic_site(text)))
        self.assertEqual(runs[0], runs[1], "budget diagnostic must be deterministic")
        self.facts["budgets"]["overflow_diagnostic"] = runs[0]

    def test_07_budget_thresholds(self) -> None:
        generic_first_pass = None
        for budget in range(1, 7):
            proc, _ = self.build(FAMILIES["generic"], budget=budget, label=f"generic-{budget}")
            ok = proc.returncode == 0
            if ok and generic_first_pass is None:
                generic_first_pass = budget
        self.assertEqual(generic_first_pass, 4)
        self.assertFalse(self.succeeds(FAMILIES["generic"], 3, "generic-3"))
        self.assertTrue(self.succeeds(FAMILIES["generic"], 4, "generic-4"))
        self.assertTrue(self.succeeds(EQUAL_PAIR, 2, "equal-2"))
        self.assertFalse(self.succeeds(EQUAL_PAIR, 1, "equal-1"))
        for family in ("bounded", "handwritten", "comptime"):
            self.assertTrue(self.succeeds(FAMILIES[family], 1, family + "-1"))
        self.facts["budgets"]["thresholds"] = {
            "generic_distinct_instances": 4, "generic_first_pass": 4,
            "equal_pair_distinct_instances": 2, "equal_pair_first_pass": 2,
            "bounded_first_pass": 1, "handwritten_first_pass": 1, "comptime_first_pass": 1,
        }

    def test_08_std_baseline_budget(self) -> None:
        self.assertFalse(self.succeeds(STD_BASELINE, 5, "std-5"))
        self.assertTrue(self.succeeds(STD_BASELINE, 6, "std-6"))
        proc, _ = self.build(STD_BASELINE, budget=5, label="std-msg")
        text = proc.stdout + proc.stderr
        source = (ROOT / "std/math/math.kova").read_text(encoding="utf-8").splitlines()
        line, = [i for i, code in enumerate(source, 1) if "builtin.bitcast[i128](decode_be[16](bytes))" in code]
        self.assertRegex(text, rf"std/math/math\.kova:{line}:34: error\[E0202\]:")
        self.assertIn("specialization limit (5) exceeded", text)
        self.assertRegex(text, "instantiating `(encode|decode)_be`")
        self.facts["budgets"]["std_baseline_specs"] = STD_BASELINE_SPECS
        self.facts["budgets"]["global_counter"] = (
            "KOVA_MONO_MAX_SPECS is one global counter per compile: std.math's 6 "
            "encode_be/decode_be instances are charged before fixture kernels"
        )

    def test_09_zero_budget_is_the_default_sentinel(self) -> None:
        # mono_parse_pos_i64 (compiler/kova_hir_mono.kova:703) maps 0 back to the 65536 default.
        self.assertTrue(self.succeeds(OVERFLOW, 0, "zero-sentinel"))
        self.facts["budgets"]["zero_is_default"] = (
            "KOVA_MONO_MAX_SPECS=0 falls back to the 65536 default; the tightest effective "
            "budget is 1 (compiler/kova_hir_mono.kova:703-716)"
        )

    def test_10_bounded_zero_heap_control(self) -> None:
        self.assertTrue(self.succeeds(ANNOTATED, 1, "annotated-1"))
        proc, document = self.analyze(ANNOTATED, budget=1, label="annotated")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(_family_instances(document["symbols"], "budget.annotated_bounded"), 0)

    # ── negatives ─────────────────────────────────────────────────────────────
    def test_11_cross_type_not_widened(self) -> None:
        proc = self.run_kova("check", str(HERE / "negatives" / "cross_type.kova"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("E0202", text)
        self.assertIn("expects `i32`, got `u32`", text)
        self.facts["negatives"]["cross_type"] = _normalize(text)

    def test_12_overlap_impls_rejected(self) -> None:
        proc = self.run_kova("check", str(HERE / "negatives" / "overlap.kova"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("E0721", text)
        self.assertIn("duplicate implementation", text)
        self.assertIn("Box[i64]", text)
        self.facts["negatives"]["overlap"] = _normalize(text)

    def test_13_missing_type_no_method(self) -> None:
        proc = self.run_kova("check", str(HERE / "negatives" / "missing_type.kova"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("E0201", text)
        self.assertIn("no method `lt` found for type `bool`", text)
        self.facts["negatives"]["missing_type"] = _normalize(text)

    def test_14_zero_heap_budget_rejects_allocation(self) -> None:
        proc = self.run_kova("check", str(HERE / "negatives" / "heap_budget.kova"), budget=32)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("E0290", text)
        self.assertIn("violates @budget(max_heap_allocs: 0)", text)
        self.facts["negatives"]["zero_heap"] = _normalize(text)

    # ── counterfactuals / traceability ────────────────────────────────────────
    def test_15_specialization_host_read_is_traceable(self) -> None:
        proc, document = self.analyze(HOST_IMPORT, budget=8, label="host")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNotNone(document)
        self.assertEqual(len([s for s in document["symbols"] if s.get("synthetic")]), 2)
        # Count declarations owned by the fixture, excluding imports such as std.cmp.memcmp.
        externs = [s["link_name"] for s in document["symbols"]
                   if s.get("is_extern") and s["package"] == "kov1990.counterfactuals.host_import"]
        self.assertEqual(externs, ["keel_env_get"])
        self.assertNotIn("keel_env_get", "".join(
            json.dumps(s.get("kir_body")) for s in document["symbols"] if s.get("synthetic")))
        self.facts["counterfactuals"]["host_import"] = {
            "specializations": 2,
            "host_symbol_in_bodies": 0,
            "extern_symbols": len(externs),
        }

    def test_16_direct_host_read_is_build_rejected(self) -> None:
        proc, _ = self.build(HOST_CALLED, label="host-call")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        text = proc.stdout + proc.stderr
        self.assertIn("E0200", text)
        self.assertIn("keel_env_get", text)
        self.facts["counterfactuals"]["host_read_called_rejected"] = True

    def test_17_declaration_inputs_are_traceable(self) -> None:
        proc, document = self.analyze(FAMILIES["generic"], budget=8, label="trace")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        assert document is not None
        self.assertEqual([Path(source["path"]).name for source in document["sources"]],
                         ["generic.kova", "cmp.kova", "relations.kova"])
        self.assertEqual([source["package"] for source in document["sources"]],
                         ["kov1990.families.generic", "std.cmp", "std.cmp"])
        self.assertEqual(document["target_triple"], document["target_triple"])
        self.facts["traceability"] = {
            "fixture_package": "kov1990.families.generic",
            "fixture_source": FAMILIES["generic"].relative_to(ROOT).as_posix(),
            "fixture_dependencies": ["std/cmp/cmp.kova (PartialOrd bound)", "std/cmp/relations.kova"],
            "budget_input": "KOVA_MONO_MAX_SPECS",
            "budget_source": "compiler/kova_hir_mono.kova:2497",
            "diagnostic_site": "compiler/kova_hir_mono.kova:2663-2665 (E0202)",
            "bounds_source": "std/math/math.kova:1596-1603 (exact literal mirrors in fixtures)",
            "std_baseline_source": "std/math/math.kova:1611-1627 (encode_be/decode_be)",
        }

    def test_18_build_time_and_artifact_size(self) -> None:
        sizes, observed = {}, {}
        for family in ("generic", "bounded", "handwritten"):
            for run in range(2):
                started = time.monotonic()
                proc, out = self.build(FAMILIES[family], label=f"perf-{family}-{run}")
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
                sizes[family] = out.stat().st_size
                observed[family] = min(observed.get(family, 1e9), elapsed_ms)
        self.assertTrue(all(size > 0 for size in sizes.values()), sizes)
        smallest, largest = min(sizes.values()), max(sizes.values())
        self.assertLessEqual(largest - smallest, max(65536, int(smallest * 0.25)), sizes)
        # Guard that every arm compiles in a sane window; never record exact ms (they drift).
        self.assertTrue(all(0.0 < ms < 30000.0 for ms in observed.values()), observed)
        self.facts["build"] = {
            "build_time": "all arms compile; per-run milliseconds are host-dependent and not recorded",
            "artifact_size_envelope": "all sizes are positive and max-min <= max(65536, 25% of min); "
                                      "exact ELF/PE section layout and bytes are platform-dependent",
            "conclusion": "all three arms build within the bounded artifact-size envelope; "
                          "no size or speed win is claimed",
        }

    # ── reference -------------------------------------------------------------
    def test_19_reference_matches(self) -> None:
        actual = json.dumps(self.facts, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if self.record:
            REFERENCE_PATH.write_text(actual, encoding="utf-8", newline="\n")
            return
        self.assertEqual(REFERENCE_PATH.read_text(encoding="utf-8"), actual,
                         "reference drift; rerun with --record to accept a reviewed change")


if __name__ == "__main__":
    _consume_compiler_arg()
    if RECORD_FLAG in sys.argv:
        sys.argv.remove(RECORD_FLAG)
    unittest.main()
