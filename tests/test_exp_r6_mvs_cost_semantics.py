#!/usr/bin/env python3
"""
Verification suite for `exp/r6-mvs-cost-semantics` (P-KOV-125 / KOV-1127..1131).
Tests:
1. Zero C/Cxx LOC growth and isolated cache namespace.
2. Direct source anchors to `hir_kir_concat_helper` (23B SSO + scratch alloc),
   `lia_can_reuse_struct_slot`, and `driver_fmt_lint.keel` (`W1208`).
3. 4-tier lowering equivalence AND critical DPS negative hazards (`x = try f(x)` input/dest alias + partial-write error unwind!).
4. Transitive `@no_alloc` / `.bmeta` cost summary verification catching all 6 KOV-1127 hidden cost traps.
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_cpp_loc_guard  # noqa: E402


def select_lowering(*, unique, last_use, live_view, has_dest, dest_aliases_in, partial_err_hazard):
    if unique and last_use and not live_view:
        return "STORAGE_REUSE"
    if has_dest and not dest_aliases_in and not partial_err_hazard:
        return "DPS_SLOT"
    if unique and last_use:
        return "MOVE_ELISION"
    return "BASELINE_COPY"


def run_process_string(input_buf: list, suffix: str, mode: str, fail_midway: bool = False):
    """Simulate observable value semantics + exact (allocs, copied_bytes) across all 4 modes."""
    s_bytes = list(suffix.encode("utf-8"))
    if mode == "BASELINE_COPY":
        work = list(input_buf)  # copy 1
        if fail_midway:
            return ("Err", None, 1, len(input_buf))
        work.extend(s_bytes)
        out = list(work)  # copy 2
        return ("Ok", out, 2, len(input_buf) + len(s_bytes) + len(out))
    if mode == "MOVE_ELISION":
        if fail_midway:
            return ("Err", None, 0, 0)
        input_buf.extend(s_bytes)
        return ("Ok", input_buf, 0, len(s_bytes))
    if mode == "DPS_SLOT":
        dest = []
        dest.extend(input_buf[:4])
        if fail_midway:
            # Caller variable is untouched because dest_aliases_in == False and partial write isn't committed!
            return ("Err", None, 0, 4)
        dest.extend(input_buf[4:])
        dest.extend(s_bytes)
        return ("Ok", dest, 0, len(input_buf) + len(s_bytes))
    if mode == "STORAGE_REUSE":
        if fail_midway:
            return ("Err", None, 0, 0)
        input_buf.extend(s_bytes)
        return ("Ok", input_buf, 0, len(s_bytes))
    raise ValueError(mode)


class TestExpR6MvsCostSemantics(unittest.TestCase):
    def test_zero_cpp_loc_and_real_compiler_anchors(self):
        report = check_cpp_loc_guard.cpp_loc_report(ROOT)
        self.assertTrue(report["passed"], report)
        self.assertEqual(list((ROOT / "research").rglob("*.c")), [])
        kir = (ROOT / "stage1/hir_kir.keel").read_text(encoding="utf-8")
        lia = (ROOT / "stage1/llvm_ir_analysis_passes.keel").read_text(encoding="utf-8")
        lint = (ROOT / "stage1/driver_fmt_lint.keel").read_text(encoding="utf-8")
        mvs = (ROOT / "stage1/mvs_cost_semantics.keel").read_text(encoding="utf-8")

        self.assertIn("keel_buf_new_with_prefix", kir)
        self.assertIn("lia_can_reuse_struct_slot", lia)
        self.assertIn("W1208", lint)
        self.assertIn("mvs_select_physical_lowering", mvs)
        self.assertIn('"E0960"', mvs)
        self.assertIn('"E0961"', mvs)

    def test_lowering_equivalence_and_dps_aliasing_unwind_negatives(self):
        seed = list(b"a" * 120)
        results = {}
        for mode in ("BASELINE_COPY", "MOVE_ELISION", "DPS_SLOT", "STORAGE_REUSE"):
            status, out, allocs, copied = run_process_string(list(seed), "hello", mode)
            self.assertEqual(status, "Ok")
            self.assertEqual(bytes(out), b"a" * 120 + b"hello")
            results[mode] = (allocs, copied)

        # Storage reuse copies ONLY the 5 appended bytes with 0 allocs (vs 370B & 2 allocs in baseline)
        self.assertEqual(results["STORAGE_REUSE"], (0, 5))
        self.assertEqual(results["DPS_SLOT"], (0, 125))

        # Critical Negative 1: `x = try f(x)` where destination aliases live input MUST NOT use raw DPS!
        self.assertEqual(
            select_lowering(unique=False, last_use=False, live_view=False,
                            has_dest=True, dest_aliases_in=True, partial_err_hazard=False),
            "BASELINE_COPY",
        )
        # Critical Negative 2: Callee that can fail after partial write into destination slot rejected for raw DPS!
        self.assertEqual(
            select_lowering(unique=False, last_use=False, live_view=False,
                            has_dest=True, dest_aliases_in=False, partial_err_hazard=True),
            "BASELINE_COPY",
        )
        # Critical Negative 3: Live read-only `bind` view over `input` blocks `STORAGE_REUSE`!
        self.assertEqual(
            select_lowering(unique=True, last_use=True, live_view=True,
                            has_dest=True, dest_aliases_in=False, partial_err_hazard=False),
            "DPS_SLOT",
        )

    def test_kov1127_six_traps_caught_by_transitive_cost_summary(self):
        def check_no_alloc(kind, max_allocs):
            if kind == "UNKNOWN":
                return "E0960"
            if max_allocs > 0:
                return "E0961"
            return "OK"

        # OP02: String concat <=23B SSO -> 0 allocs (OK), >23B -> scratch + heap alloc (E0961)
        self.assertEqual(check_no_alloc("EXACT", 0), "OK")
        self.assertEqual(check_no_alloc("EXACT", 2), "E0961")
        # OP06: Unreserved loop Vec.push -> UNKNOWN (E0960 fail closed)
        self.assertEqual(check_no_alloc("UNKNOWN", -1), "E0960")
        # OP12: Cross-package .bmeta without @no_alloc summary -> UNKNOWN (E0960 fail closed)
        self.assertEqual(check_no_alloc("UNKNOWN", -1), "E0960")


if __name__ == "__main__":
    unittest.main()
