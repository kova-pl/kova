#!/usr/bin/env python3
"""Arch-Perf Tier A1 (CguAnalysisV1) contract, wiring, and C++ LOC reduction tests."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[3]


class ArchA1CguAnalysisTests(unittest.TestCase):
    def test_cpp_loc_report_runs_without_ci_ceiling(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/check_cpp_loc_guard.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertIsInstance(report["cpp_loc"], int)
        self.assertGreater(report["cpp_loc"], 0)

    def test_cgu_analysis_v1_abi_parity_c_and_kova(self) -> None:
        c_hdr = (ROOT / "compiler/backend/llvm/bridge/llvm_bridge.h").read_text(encoding="utf-8")
        kova_src = (ROOT / "compiler/llvm_cgu_analysis.kova").read_text(encoding="utf-8")

        expected_fields = [
            "version", "fn_count", "edge_count", "sym_count",
            "blob_addr", "blob_len",
            "flags", "symbol_fn", "sl_parent",
            "edge_offsets", "edge_targets", "edge_kinds",
        ]
        m_c = re.search(r"typedef struct CguAnalysisV1 \{(.*?)\} CguAnalysisV1;", c_hdr, re.DOTALL)
        self.assertIsNotNone(m_c, "CguAnalysisV1 missing in llvm_bridge.h")
        for field in expected_fields:
            self.assertIn(field, m_c.group(1), f"field {field} missing in C CguAnalysisV1")

        m_k = re.search(r"@repr\(\.c\)\s+pub struct CguAnalysisV1 \{(.*?)\}", kova_src, re.DOTALL)
        self.assertIsNotNone(m_k, "@repr(.c) CguAnalysisV1 missing in llvm_cgu_analysis.kova")
        k_fields = re.findall(r"pub\s+(\w+)\s*:", m_k.group(1))
        self.assertEqual(k_fields, expected_fields)

        # Verify flag bits 0..5 and edge kinds 0..4 match identically.
        expected_flags = {
            "ADDRESS_TAKEN": 1,
            "MONO_SPEC": 2,
            "PRUNABLE_LOCAL": 4,
            "HAS_SL_CHILD": 8,
            "REQUIRES_RAW_SSA": 16,
            "VTABLE_TARGET": 32,
        }
        for name, val in expected_flags.items():
            self.assertIn(f"CGU_AN_FLAG_{name}: u32 = {val}", kova_src)
            self.assertRegex(c_hdr, rf"KOVA_CGU_AN_FLAG_{name}\s*=\s*1u\s*<<\s*{val.bit_length() - 1}")

        expected_edges = {
            "DIRECT_CALL": 0,
            "INDIRECT_ADDR": 1,
            "SL_CHILD": 2,
            "SPAWN_INIT": 3,
            "TLS_DTOR": 4,
        }
        for name, val in expected_edges.items():
            self.assertIn(f"CGU_AN_EDGE_{name}: u8 = {val}", kova_src)
            self.assertRegex(c_hdr, rf"KOVA_CGU_AN_EDGE_{name}\s*=\s*{val}u")

    def test_six_stackless_suffixes_preserved(self) -> None:
        fmt_src = (ROOT / "compiler/pir/cbpir_format.kova").read_text(encoding="utf-8")
        wire_src = (ROOT / "compiler/backend/llvm/bridge/cbpir_wire.h").read_text(encoding="utf-8")
        kova_src = (ROOT / "compiler/llvm_cgu_analysis.kova").read_text(encoding="utf-8")
        cpp_src = (ROOT / "compiler/backend/llvm/bridge/pir_lower.cpp").read_text(encoding="utf-8")
        for suf in (
            "$sl_init_in_place", "$sl_raw_init", "$sl_sync_thunk",
            "$sl_destroy", "$sl_resume", "$sl_vinit", "$sl_init",
        ):
            self.assertIn(f'"{suf}"', fmt_src)
            self.assertIn(f'"{suf}"', wire_src)
        self.assertIn("cbpir_strip_sl_parent_name(", kova_src)
        self.assertNotIn("build_cgu_analysis(", cpp_src)

    def test_shared_once_per_module_lifecycle_in_llvm_lower_cgu(self) -> None:
        src = (ROOT / "compiler/llvm_lower_cgu.kova").read_text(encoding="utf-8")
        self.assertIn("kova_llvm_bridge_cgu_lower_pir_analyzed(", src)
        self.assertIn("analysis_addr: i64", src)

        dyn = re.search(r"fn lil_link_shards_dynamic\(.*?\n\}", src, re.DOTALL)
        self.assertIsNotNone(dyn)
        body = dyn.group(0)
        self.assertEqual(body.count("build_cgu_analysis("), 1)
        self.assertLess(body.index("missed.len() > 0"), body.index("build_cgu_analysis("))
        self.assertLess(body.index("build_cgu_analysis("), body.index("lil_compile_misses("))
        self.assertIn("an.drop()", body)
        self.assertIn("build_c_abi_plan", src)

    def test_legacy_entry_point_and_validation_present(self) -> None:
        c_hdr = (ROOT / "compiler/backend/llvm/bridge/llvm_bridge.h").read_text(encoding="utf-8")
        self.assertIn("kova_llvm_bridge_cgu_lower_pir(", c_hdr)
        self.assertIn("kova_llvm_bridge_cgu_lower_pir_analyzed(", c_hdr)

        cpp_src = (ROOT / "compiler/backend/llvm/bridge/pir_lower.cpp").read_text(encoding="utf-8")
        for check in (
            "bad version",
            "blob mismatch",
            "count mismatch",
            "null table pointer",
            "edge_offsets bounds mismatch",
            "reserved flag bit",
            "sl_parent out of bounds",
            "non-monotonic edge_offsets",
            "symbol_fn out of bounds",
            "edge entry out of bounds",
        ):
            self.assertIn(check, cpp_src)

    def test_query_fingerprints_untouched(self) -> None:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "HEAD", "--", "compiler/query_fingerprints.kova"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
