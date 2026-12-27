"""KOV-1893 fixed-width numeric trap cross-backend differential matrix."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[3]
BASE = Path(__file__).resolve().parent
RUNNER = ROOT / "tools/baselines/fixed-width-numeric-trap-matrix/run_matrix.py"
ORACLE = BASE / "oracle-v1.json"
SCHEMA = BASE / "schema-v1.json"
EXPECTED_LITERAL_CASE = {
    "uv": BASE / "fixtures/u8_max_add_one_trap.kova",
    "iv": BASE / "fixtures/i8_max_add_one_trap.kova",
    "u32": BASE / "fixtures/u32_max_add_one_trap.kova",
    "i32": BASE / "fixtures/i32_max_add_one_trap.kova",
    "u64": BASE / "fixtures/u64_max_add_one_trap.kova",
    "i64": BASE / "fixtures/i64_max_add_one_trap.kova",
    "i128": BASE / "fixtures/i128_max_add_one_trap.kova",
}


def load_runner():
    spec = importlib.util.spec_from_file_location("fixed_width_numeric_matrix_runner", RUNNER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {RUNNER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class FixedWidthNumericMatrixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = load_runner()
        cls.oracle = load_json(ORACLE)
        cls.schema = load_json(SCHEMA)
        cls.cases = cls.oracle["cases"]
        cls.by_id = {case["id"]: case for case in cls.cases}

    def test_oracle_matches_kov1794_and_kov1925_boundaries(self) -> None:
        self.assertEqual(self.oracle["artifact_id"], "fixed-width-numeric-trap-matrix")
        self.assertEqual(
            self.oracle["upstream"],
            {
                "kov_1794": "tests/stage1_conformance/kov_1794_i128_f64_literals_test.kova",
                "kov_1925": "tests/cli/fixed-int-semantics/oracle-v1.json",
                "kov_1692": "tests/test_kov1692_e1_four_way_parity.py",
            },
        )
        self.assertEqual(len(self.cases), 48)
        self.assertEqual(len(self.cases), len(self.by_id))
        self.assertEqual(
            {case["width"] for case in self.cases},
            {"u8", "i8", "u32", "i32", "u64", "i64", "i128", "u128", "f32", "f64", "f64_rounding"},
        )
        for width, bits in (("i8", 8), ("i32", 32), ("i64", 64), ("i128", 128)):
            case = self.by_id[f"{width}_min_neg_trap"]
            self.assertEqual(case["operation"], "neg")
            self.assertEqual(case["expect"]["trap"], "arithmetic_overflow")
            self.assertEqual(int(case["inputs"]["lhs"]), -(1 << (bits - 1)))
        for width, bits in (("i8", 8), ("i32", 32), ("i64", 64), ("i128", 128)):
            case = self.by_id[f"{width}_min_div_minus_one_trap"]
            self.assertEqual(case["expect"]["trap"], "signed_div_overflow")
            self.assertEqual(int(case["inputs"]["lhs"]), -(1 << (bits - 1)))
        self.assertEqual(self.by_id["u128_max_add_one_trap"]["expect"]["trap"], "arithmetic_overflow")
        for case in self.cases:
            if case["kind"] == "trap":
                self.assertIn(case["expect"]["trap"], {
                    "arithmetic_overflow", "signed_div_overflow", "div_by_zero",
                    "rem_by_zero", "invalid_shift",
                })
            if case["id"].startswith(("u8_shl", "i32_shl", "f64_", "f32_")):
                self.assertIn(case["id"], self.by_id)

    def test_fixture_and_schema_integrity(self) -> None:
        for case in self.cases:
            path = BASE / case["source"]
            self.assertTrue(path.is_file(), f"missing {path}")
            if "wasm32" in case["backends"]:
                wasm_path = BASE / self.runner.wasm_source_for(case)
                self.assertTrue(wasm_path.is_file(), f"missing {wasm_path}")
                self.assertNotIn("println", wasm_path.read_text(encoding="utf-8"))
            text = path.read_text(encoding="utf-8")
            self.assertIn("fn main()", text)
            if case["kind"] == "value":
                self.assertIn('@export("numeric_value")', text)
                self.assertIn("status=", text)
        f32_fma = (BASE / self.by_id["f32_explicit_fma_rounding"]["source"]).read_text(encoding="utf-8")
        self.assertIn("builtin.bitcast[u32]", f32_fma)
        self.assertNotIn("builtin.to[u64](compute(", f32_fma)
        for pair in ("f32", "f64"):
            separate = self.by_id[f"{pair}_mul_add_separate_rounding_probe"]
            fused = self.by_id[f"{pair}_explicit_fma_rounding"]
            self.assertNotEqual(separate["expect"]["value"], fused["expect"]["value"])
            combined = self.runner._mul_add_separate_bits(
                float(separate["inputs"]["lhs"]),
                float(separate["inputs"]["rhs"]),
                -1.0,
                32 if pair == "f32" else 64,
            )
            self.assertEqual(combined, int(separate["expect"]["value"]))
        self.assertEqual(self.schema["$id"],
                         "https://kova.dev/schemas/fixed-width-numeric-trap-matrix.v1.json")
        self.assertEqual(self.schema["properties"]["mode"]["const"], "differential-runtime")
        self.assertEqual(self.schema["properties"]["targets"]["minItems"], 6)
        self.assertEqual(self.schema["$defs"]["record"]["properties"]["verdict"]["enum"],
                         ["PASS", "KNOWN_DISCREPANCY", "MISMATCH", "SKIPPED"])

    def test_reference_and_report_helpers(self) -> None:
        widths = self.oracle["widths"]
        ref = self.runner.oracle_outcome(self.by_id["i32_shl_width_minus_one_value"], widths)
        self.assertEqual(ref["value"], "-2147483648")
        ref = self.runner.oracle_outcome(self.by_id["i8_narrow_truncate_value"], widths)
        self.assertEqual(ref["value"], "255")
        ref = self.runner.oracle_outcome(self.by_id["f64_negative_zero_bits"], widths)
        self.assertEqual(ref["value"], "9223372036854775808")
        ref = self.runner.oracle_outcome(self.by_id["f32_min_subnormal_bits"], widths)
        self.assertEqual(ref["value"], "1")
        self.assertEqual(self.runner.oracle_outcome(self.by_id["f32_positive_zero_bits"], widths)["value"], "0")
        self.assertEqual(self.runner.oracle_outcome(self.by_id["f32_mul_add_separate_rounding_probe"], widths)["value"], "0")
        self.assertEqual(self.runner.oracle_outcome(self.by_id["f32_explicit_fma_rounding"], widths)["value"], "2826960896")
        self.assertEqual(self.runner.oracle_outcome(self.by_id["f64_mul_add_separate_rounding_probe"], widths)["value"], "0")
        self.assertEqual(self.runner.oracle_outcome(self.by_id["f64_explicit_fma_rounding"], widths)["value"], "13362180094408261632")
        self.assertEqual(self.runner._float_bits(-0.0, 64), 0x8000000000000000)
        self.assertEqual(self.runner._float_bits(1.0, 32), 0x3F800000)

    def test_compiler_gated_matrix_report(self) -> None:
        kova = self.runner.find_kova(ROOT)
        if kova is None:
            self.skipTest("set KOVA_BIN or build build/win-rel/kova.exe to execute the matrix")
        if not os.environ.get("KOV1893_RUN_MATRIX"):
            self.skipTest("set KOV1893_RUN_MATRIX=1 to execute the full cross-backend matrix")
        import tempfile

        with tempfile.TemporaryDirectory(prefix="kov1893-test-") as tmp:
            report = self.runner.build_report(ROOT, ORACLE, SCHEMA, Path(tmp))
            record_ids = {row["case_id"] for row in report["records"]}
            self.assertEqual(record_ids, set(self.by_id))
            self.assertEqual(report["summary"]["records"], len(self.cases) * len(self.runner.TARGET_SPECS))
            report_path = Path(tmp) / "fixed-width-numeric-trap-matrix.v1.json"
            self.assertTrue(report_path.is_file())
        self.assertEqual(report["summary"]["records"],
                         report["summary"]["passes"] + report["summary"]["mismatches"] +
                         report["summary"]["known_discrepancies"] + report["summary"]["skipped"])
        targets = {row["id"]: row for row in report["targets"]}
        self.assertEqual(set(targets), set(self.runner.TARGETS))
        for target in report["targets"]:
            self.assertIn(target["status"], {"executed", "partial", "unavailable"})
            self.assertIn(target["mode"], {"debug", "release", "static", "oracle"})
        self.assertTrue(report["commit"])
        # Traps are the main KOV-1893 risk.  At least one native backend must
        # agree for every trap case unless the backend is explicitly unavailable.
        for case in self.cases:
            if case["kind"] != "trap":
                continue
            rows = [row for row in report["records"] if row["case_id"] == case["id"]]
            for row in rows:
                if row["backend"] in {"llvm", "llvm-rel", "direct"} and row["backend"] in case["backends"]:
                    if row["observed"]["kind"] == "unavailable" and (
                        targets[row["backend"]]["status"] == "unavailable" or
                        row["backend"] == "direct"
                    ):
                        self.assertEqual(row["verdict"], "SKIPPED", row)
                    else:
                        self.assertEqual(row["verdict"], "PASS", row)


if __name__ == "__main__":
    unittest.main()
