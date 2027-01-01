#!/usr/bin/env python3
"""Parity and negative drift-detection tests for the declarative CBPIR v1 wire schema."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GEN_SCRIPT = ROOT / "scripts/gen_cbpir_schema.py"
SCHEMA_PATH = ROOT / "compiler/pir/cbpir_schema.json"
KOVA_PATH = ROOT / "compiler/pir/cbpir_format.kova"
CPP_PATH = ROOT / "compiler/backend/llvm/bridge/cbpir_wire.h"
DIRECT_PATH = ROOT / "compiler/direct_common/direct_cbpir.kova"

sys.path.insert(0, str(ROOT / "scripts"))
import gen_cbpir_schema as gen  # noqa: E402


class CbpirSchemaParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.kova = KOVA_PATH.read_text(encoding="utf-8")
        cls.cpp = CPP_PATH.read_text(encoding="utf-8")
        cls.direct = DIRECT_PATH.read_text(encoding="utf-8")
        cls.digest, cls.fp64 = gen.compute_fingerprint(cls.schema)

    def test_generator_check_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(GEN_SCRIPT), "--check"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("sections=14", proc.stdout)
        self.assertIn("opcodes=118", proc.stdout)
        self.assertIn("records=17", proc.stdout)

    def test_schema_counts_and_invariants(self) -> None:
        self.assertEqual(gen.validate_schema(self.schema), [])
        wf = self.schema["wire_format"]
        self.assertEqual(wf["magic"], 0x52504243)
        self.assertEqual(wf["version"], 1)
        self.assertEqual(wf["header_size"], 64)
        self.assertEqual(wf["dir_entry_size"], 24)
        self.assertEqual(wf["section_count"], 14)
        self.assertEqual(wf["payload_offset"], 400)

        sections = self.schema["sections"]
        self.assertEqual(len(sections), 14)
        self.assertEqual([s["id"] for s in sections], list(range(1, 15)))
        self.assertEqual(
            [s["stride"] for s in sections],
            [1, 16, 32, 16, 16, 32, 48, 48, 24, 32, 4, 16, 8, 8],
        )
        # Primitive sections declare explicit element_type matching stride.
        self.assertEqual(sections[0]["element_type"], "u8")
        self.assertEqual(sections[10]["element_type"], "u32")

        opcodes = self.schema["opcodes"]
        self.assertEqual(len(opcodes), 118)
        self.assertEqual(self.schema["opcode_count"], 118)
        self.assertEqual([o["id"] for o in opcodes], list(range(118)))
        for op in opcodes:
            self.assertTrue(op["ops"].strip(), f"empty operand shape for {op['name']}")

        self.assertEqual(len(self.schema["records"]), 17)

    def test_abi_fingerprint_parity(self) -> None:
        fp_hex_line = f'"{self.digest}"'
        fp_u64_hex = f"0x{self.fp64:016x}"
        self.assertIn(f"pub const CBPIR_SCHEMA_FINGERPRINT_HEX: String = {fp_hex_line}", self.kova)
        self.assertIn(f"pub const CBPIR_SCHEMA_FINGERPRINT_U64: u64 = {fp_u64_hex}", self.kova)
        self.assertIn(f"inline constexpr const char *CBPIR_SCHEMA_FINGERPRINT_HEX = {fp_hex_line};", self.cpp)
        self.assertIn(f"inline constexpr uint64_t CBPIR_SCHEMA_FINGERPRINT_U64 = UINT64_C({fp_u64_hex});", self.cpp)

    def test_opcode_and_section_parity_across_kova_and_cpp(self) -> None:
        for sec in self.schema["sections"]:
            self.assertIn(f'pub const {sec["name"]}: u32 = {sec["id"]}', self.kova)
            self.assertIn(f'    {sec["name"]} = {sec["id"]}u,', self.cpp)
        for op in self.schema["opcodes"]:
            self.assertIn(f'pub const {op["name"]}: u16 = {op["id"]}', self.kova)
            self.assertIn(f'    {op["name"]} = {op["id"]}u,', self.cpp)
        self.assertIn("pub const CBPIR_OP_COUNT: u16 = 118", self.kova)
        self.assertIn("    CBPIR_OP_COUNT = 118u,", self.cpp)

    def test_record_offsets_and_standalone_static_asserts_parity(self) -> None:
        for rec in self.schema["records"]:
            rname = rec["name"]
            pfx = rec["prefix"]
            self.assertIn(f"pub const CBPIR_{pfx}_SIZE: i64 = {rec['size']}", self.kova)
            self.assertIn(f"static_assert(sizeof({rname}) == {rec['size']});", self.cpp)
            for field in rec["fields"]:
                const_name = f"CBPIR_{pfx}_OFF_{field['name'].upper()}"
                self.assertIn(f"pub const {const_name}: i64 = {field['offset']}", self.kova)
                self.assertIn(
                    f"static_assert(offsetof({rname}, {field['name']}) == {field['offset']});",
                    self.cpp,
                )

    def test_generated_cpp_multiline_readability_and_helpers(self) -> None:
        b = self.cpp.index(gen.CPP_BEGIN)
        e = self.cpp.index(gen.CPP_END)
        block = self.cpp[b : e + len(gen.CPP_END)]
        for lineno, line in enumerate(block.splitlines(), 1):
            limit = 132 if "CBPIR_SCHEMA_FINGERPRINT_HEX" in line else 110
            self.assertLessEqual(len(line), limit, f"packed/long generated C++ line {lineno}: {line!r}")
            self.assertNotIn("&&", line, f"compound static_assert on line {lineno}: {line!r}")
        for suf in (
            "$sl_init_in_place", "$sl_raw_init", "$sl_sync_thunk",
            "$sl_destroy", "$sl_resume", "$sl_vinit", "$sl_init",
        ):
            self.assertIn(f'"{suf}"', self.kova)
            self.assertIn(f'"{suf}"', self.cpp)

    def test_direct_cbpir_consumes_schema_constants(self) -> None:
        self.assertIn(gen.DIRECT_BEGIN, self.direct)
        self.assertIn(gen.DIRECT_END, self.direct)
        required = (
            "CBPIR_HDR_OFF_MAGIC",
            "CBPIR_HDR_OFF_VERSION",
            "CBPIR_HDR_OFF_HEADER_SIZE",
            "CBPIR_HDR_OFF_TOTAL_SIZE",
            "CBPIR_HDR_OFF_DIR_OFFSET",
            "CBPIR_HDR_OFF_SECTION_COUNT",
            "CBPIR_DIR_SIZE",
            "CBPIR_DIR_OFF_KIND",
            "CBPIR_DIR_OFF_STRIDE",
            "CBPIR_DIR_OFF_OFFSET",
            "CBPIR_DIR_OFF_COUNT",
            "CBPIR_SYM_SIZE",
            "CBPIR_TYPE_SIZE",
            "CBPIR_FIELD_SIZE",
            "CBPIR_VARIANT_SIZE",
            "CBPIR_GLOBAL_SIZE",
            "CBPIR_FUNC_SIZE",
            "CBPIR_POD_SIZE",
            "CBPIR_BLOCK_SIZE",
            "CBPIR_INST_SIZE",
            "CBPIR_CONST_SIZE",
        )
        for name in required:
            self.assertIn(name, self.direct, f"direct_cbpir.kova missing {name}")
        self.assertNotIn("raw_u32(base, 0)", self.direct)
        self.assertNotIn("raw_u16(base, 4)", self.direct)
        self.assertNotIn("let at = 64 + i * 24", self.direct)

    def test_cross_language_flag_mask_mutation(self) -> None:
        mutated = copy.deepcopy(self.schema)
        for fentry in mutated["flags"]["func_effect_bits"]["fields"]:
            if fentry["name"] == "CBPIR_SL_ROLE_MASK":
                fentry["value"] = 0x3000000000000000
        for fentry in mutated["flags"]["inst_flags"]["fields"]:
            if fentry["name"] == "CBPIR_IF_ATOMIC_ORD_MASK":
                fentry["value"] = 0x0018
        for dentry in mutated["flags"]["func_flags"]["derived_masks"]:
            if dentry["name"] == "CBPIR_FN_MV_TARGET_MASK":
                dentry["value"] = 0x3F000000
        self.assertEqual(gen.validate_schema(mutated), [])
        digest, fp64 = gen.compute_fingerprint(mutated)
        kova_out = gen.render_kova(mutated, digest, fp64)
        cpp_out = gen.render_cpp(mutated, digest, fp64)
        self.assertIn("pub const CBPIR_SL_ROLE_MASK: u64 = 0x3000000000000000", kova_out)
        self.assertIn("inline constexpr uint64_t CBPIR_SL_ROLE_MASK = 0x3000000000000000ull;", cpp_out)
        self.assertIn("pub const CBPIR_IF_ATOMIC_ORD_MASK: u16 = 0x0018", kova_out)
        self.assertIn("inline constexpr uint16_t CBPIR_IF_ATOMIC_ORD_MASK = 0x0018u;", cpp_out)
        self.assertIn("pub const CBPIR_FN_MV_TARGET_MASK: u32 = 0x3f000000", kova_out)
        self.assertIn("inline constexpr uint32_t CBPIR_FN_MV_TARGET_MASK = 0x3f000000u;", cpp_out)

    def test_negative_drift_detection_kova(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            kova_copy = tmp / "cbpir_format.kova"
            cpp_copy = tmp / "cbpir_wire.h"
            direct_copy = tmp / "direct_cbpir.kova"
            mutated = self.kova.replace(
                "pub const CBPIR_OP_ADD: u16 = 7",
                "pub const CBPIR_OP_ADD: u16 = 99",
                1,
            )
            self.assertNotEqual(mutated, self.kova)
            kova_copy.write_text(mutated, encoding="utf-8")
            cpp_copy.write_text(self.cpp, encoding="utf-8")
            direct_copy.write_text(self.direct, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--check",
                 "--kova", str(kova_copy), "--cpp", str(cpp_copy), "--direct", str(direct_copy)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("FAILED", proc.stderr)

    def test_negative_drift_detection_cpp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            kova_copy = tmp / "cbpir_format.kova"
            cpp_copy = tmp / "cbpir_wire.h"
            direct_copy = tmp / "direct_cbpir.kova"
            mutated = self.cpp.replace(
                "static_assert(offsetof(CbpirInst, op2) == 20);",
                "static_assert(offsetof(CbpirInst, op2) == 24);",
                1,
            )
            self.assertNotEqual(mutated, self.cpp)
            kova_copy.write_text(self.kova, encoding="utf-8")
            cpp_copy.write_text(mutated, encoding="utf-8")
            direct_copy.write_text(self.direct, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--check",
                 "--kova", str(kova_copy), "--cpp", str(cpp_copy), "--direct", str(direct_copy)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("FAILED", proc.stderr)

    def test_negative_drift_detection_direct(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            kova_copy = tmp / "cbpir_format.kova"
            cpp_copy = tmp / "cbpir_wire.h"
            direct_copy = tmp / "direct_cbpir.kova"
            mutated = self.direct.replace(
                "op2: raw_u32(self.base, at + CBPIR_INST_OFF_OP2),",
                "op2: raw_u32(self.base, at + CBPIR_INST_OFF_OP1),",
                1,
            )
            self.assertNotEqual(mutated, self.direct)
            kova_copy.write_text(self.kova, encoding="utf-8")
            cpp_copy.write_text(self.cpp, encoding="utf-8")
            direct_copy.write_text(mutated, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--check",
                 "--kova", str(kova_copy), "--cpp", str(cpp_copy), "--direct", str(direct_copy)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("FAILED", proc.stderr)

    def test_negative_drift_detection_schema_validation_and_fingerprint(self) -> None:
        bad_stride = copy.deepcopy(self.schema)
        bad_stride["sections"][9]["stride"] = 36  # InstTab mismatch with CbpirInst (32)
        errs = gen.validate_schema(bad_stride)
        self.assertTrue(any("stride" in e for e in errs), errs)

        bad_prim_stride = copy.deepcopy(self.schema)
        bad_prim_stride["sections"][10]["stride"] = 1  # EXTRAU32TAB u32 mismatch
        errs = gen.validate_schema(bad_prim_stride)
        self.assertTrue(any("sizeof(u32)" in e for e in errs), errs)

        bad_blake3 = copy.deepcopy(self.schema)
        bad_blake3["wire_format"]["blake3_offset"] = 36  # overlaps entry_fn_id
        errs = gen.validate_schema(bad_blake3)
        self.assertTrue(any("blake3_offset" in e for e in errs), errs)

        bad_op = copy.deepcopy(self.schema)
        bad_op["opcodes"][10]["id"] = 9  # Duplicate opcode ID
        errs = gen.validate_schema(bad_op)
        self.assertTrue(errs)

        changed = copy.deepcopy(self.schema)
        changed["opcodes"][0]["ops"] = "changed_shape"
        self.assertEqual(gen.validate_schema(changed), [])
        new_digest, new_fp64 = gen.compute_fingerprint(changed)
        self.assertNotEqual(new_digest, self.digest)
        self.assertNotEqual(new_fp64, self.fp64)

    def test_atomic_regeneration_no_partial_writes(self) -> None:
        kova_stale = self.kova.replace(
            "pub const CBPIR_OP_ADD: u16 = 7",
            "pub const CBPIR_OP_ADD: u16 = 99",
            1,
        )
        cpp_stale = self.cpp.replace(
            "static_assert(offsetof(CbpirInst, op2) == 20);",
            "static_assert(offsetof(CbpirInst, op2) == 24);",
            1,
        )
        self.assertNotEqual(kova_stale, self.kova)
        self.assertNotEqual(cpp_stale, self.cpp)

        for label, direct_content in (
            ("missing", None),
            ("malformed_markers", self.direct.replace(gen.DIRECT_END, "// broken", 1)),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                kova_copy = tmp / "cbpir_format.kova"
                cpp_copy = tmp / "cbpir_wire.h"
                direct_copy = tmp / "direct_cbpir.kova"
                kova_copy.write_text(kova_stale, encoding="utf-8")
                cpp_copy.write_text(cpp_stale, encoding="utf-8")
                if direct_content is not None:
                    direct_copy.write_text(direct_content, encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, "-B", str(GEN_SCRIPT),
                     "--kova", str(kova_copy), "--cpp", str(cpp_copy), "--direct", str(direct_copy)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("ERROR:", proc.stderr)
                self.assertEqual(kova_copy.read_text(encoding="utf-8"), kova_stale)
                self.assertEqual(cpp_copy.read_text(encoding="utf-8"), cpp_stale)


if __name__ == "__main__":
    unittest.main()
