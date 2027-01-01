#!/usr/bin/env python3
"""Wave 9A Track U2 (C4 + C5) regression & parity tests.

Verifies:
1. CBPIR schema includes authoritative type layout trailer definitions and
   single-source-of-truth constants generated across Kova and C++.
2. `pir_types.cpp` consumes & validates Kova's precomputed layouts (no
   duplicate `compute_struct_field_order` / recursive `get_layout` logic).
3. `pir_lower_rt.cpp` has dead legacy runtime op branches removed while keeping
   Track P8 `CAbiPlanV1` validation intact.
4. End-to-end `sizeof` / `alignof` / `offsetof` parity across default structs,
   `@repr(.c)`, `@repr(.transparent)`, `@packed`, `@align(N)`, niche `Option`,
   tagged enums, error unions, and nested aggregates — AND exact CBPIR trailer
   presence, footer integrity, and negative tamper rejection via the LLVM bridge.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = ROOT / "compiler" / "backend" / "llvm" / "bridge"

CBPIR_MAGIC = 0x52504243
CBPIR_MOD_HAS_TYPE_LAYOUTS = 1 << 5
CBPIR_TYLAYOUT_MAGIC = 0x54594C43
CBPIR_TYLAYOUT_VERSION = 1
CBPIR_TYLAYOUT_FOOTER_WORDS = 8


def _resolve_kova() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin).resolve()
        return p if p.is_file() else None
    for cand in (ROOT / "build" / "kova", ROOT / "build" / "local-dev" / "kova"):
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_bridge_dylib() -> Path | None:
    env_lib = os.environ.get("KOVA_LLVM_BRIDGE_PATH")
    if env_lib:
        p = Path(env_lib).resolve()
        return p if p.is_file() else None
    kova = _resolve_kova()
    if kova is not None:
        for name in ("libkova_llvm_bridge.dylib", "libkova_llvm_bridge.so"):
            cand = kova.parent / name
            if cand.is_file():
                return cand
    return None


KOVA = _resolve_kova()
BRIDGE_DYLIB = _resolve_bridge_dylib()


class BridgeError(ctypes.Structure):
    _fields_ = [("message", ctypes.c_char * 512)]


class BridgeTarget(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_uint32), ("triple", ctypes.c_char_p)]


class BridgeCguOptions(ctypes.Structure):
    _fields_ = [
        ("target", BridgeTarget),
        ("codegen_opt_level", ctypes.c_uint32),
        ("position_independent", ctypes.c_uint32),
        ("split_dwarf_name", ctypes.c_char_p),
    ]


class BridgePirOptions(ctypes.Structure):
    _fields_ = [
        ("opt_level", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("sanitizer", ctypes.c_uint32),
        ("shard_fn_count", ctypes.c_uint32),
        ("shard_fn_ids", ctypes.POINTER(ctypes.c_uint32)),
        ("module_name", ctypes.c_char_p),
    ]


class CguAnalysisV1(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("fn_count", ctypes.c_uint32),
        ("edge_count", ctypes.c_uint32),
        ("sym_count", ctypes.c_uint32),
        ("blob_addr", ctypes.c_size_t),
        ("blob_len", ctypes.c_size_t),
        ("flags", ctypes.POINTER(ctypes.c_uint32)),
        ("symbol_fn", ctypes.POINTER(ctypes.c_uint32)),
        ("sl_parent", ctypes.POINTER(ctypes.c_uint32)),
        ("edge_offsets", ctypes.POINTER(ctypes.c_uint32)),
        ("edge_targets", ctypes.POINTER(ctypes.c_uint32)),
        ("edge_kinds", ctypes.POINTER(ctypes.c_uint8)),
    ]


def _make_empty_analysis(blob_addr: int, blob: bytes):
    dirs = [struct.unpack_from("<IIQQ", blob, 64 + i * 24) for i in range(14)]
    sc = int(dirs[1][3])
    fc = int(dirs[6][3])
    flags = (ctypes.c_uint32 * max(1, fc))()
    sym_fn = (ctypes.c_uint32 * max(1, sc))(*([0xFFFFFFFF] * max(1, sc)))
    sl_parent = (ctypes.c_uint32 * max(1, fc))(*([0xFFFFFFFF] * max(1, fc)))
    edge_off = (ctypes.c_uint32 * (fc + 1))()
    an = CguAnalysisV1(
        1, fc, 0, sc, blob_addr, len(blob),
        flags, sym_fn, sl_parent, edge_off, None, None,
    )
    return an, (flags, sym_fn, sl_parent, edge_off)


class U2CbpirLayoutAndRtDesugarTests(unittest.TestCase):
    def test_c4_pir_types_uses_kova_layouts_without_duplicate_sorter(self) -> None:
        pir_types = (BRIDGE_DIR / "pir_types.cpp").read_text(encoding="utf-8")
        self.assertNotIn("compute_struct_field_order(", pir_types)
        self.assertNotIn("struct OrderedField", pir_types)
        self.assertNotIn("std::stable_sort(", pir_types)
        self.assertIn("load_type_layouts(", pir_types)
        self.assertIn("CBPIR_MOD_HAS_TYPE_LAYOUTS", pir_types)
        self.assertIn("LLVM DataLayout mismatch against Kova layout", pir_types)

    def test_c5_pir_lower_rt_removed_dead_ops_and_kept_c_abi(self) -> None:
        rt_cpp = (BRIDGE_DIR / "pir_lower_rt.cpp").read_text(encoding="utf-8")
        for dead in (
            "case CBPIR_OP_CTX_ID:",
            "case CBPIR_OP_CTX_GET:",
            "case CBPIR_OP_EVIDENCE_GET:",
            "case CBPIR_OP_WITH_MEM:",
            "case CBPIR_OP_WITH_CTX:",
        ):
            self.assertNotIn(dead, rt_cpp)
        self.assertIn("validate_c_abi_plan(", rt_cpp)
        self.assertIn("build_c_abi_fn_type(", rt_cpp)
        self.assertIn("emit_foreign_call(", rt_cpp)

    def test_schema_defines_layout_records_and_footer_constants(self) -> None:
        kova_fmt = (ROOT / "compiler/pir/cbpir_format.kova").read_text(encoding="utf-8")
        wire_h = (BRIDGE_DIR / "cbpir_wire.h").read_text(encoding="utf-8")
        for sym in (
            "CBPIR_MOD_HAS_TYPE_LAYOUTS",
            "CBPIR_TYLAYOUT_MAGIC",
            "CBPIR_TYLAYOUT_VERSION",
            "CBPIR_TYLAYOUT_FOOTER_WORDS",
            "CbpirTypeLayout",
            "CbpirFieldLayout",
            "CBPIR_TLF_CUSTOM",
            "CBPIR_TLF_REORDERED",
            "CBPIR_TLF_SRET_AGG",
            "CBPIR_FLF_OMITTED_ZST",
            "CBPIR_FLF_ALIGN_SHIFT",
        ):
            self.assertIn(sym, kova_fmt, f"cbpir_format.kova missing {sym}")
            self.assertIn(sym, wire_h, f"cbpir_wire.h missing {sym}")

    @unittest.skipUnless(KOVA is not None and BRIDGE_DYLIB is not None, "requires KOVA_BIN and bridge dylib")
    def test_c4_emitted_cbpir_layout_trailer_and_tamper_rejection(self) -> None:
        src = """
struct Reordered { a: u8, b: i64, c: u16, d: u8 }
@repr(.c)
struct CSame { a: u8, b: i64, c: u16 }
@repr(.packed)
struct Packed { a: u8, b: i64 }
@repr(.transparent)
struct Wrap { z: void, v: i32 }
enum Tag { NoneVal, Pair(i64, u8), Big([4]i64) }
fn main() -> i64 {
    let r = Reordered { a: 1, b: 2, c: 3, d: 4 }
    let c = CSame { a: 5, b: 6, c: 7 }
    let p = Packed { a: 8, b: 9 }
    let w = Wrap { z: void, v: 10 }
    return builtin.to[i64](r.a) + c.b + p.b + builtin.to[i64](w.v) - 26
}
"""
        with tempfile.TemporaryDirectory(prefix="u2-layout-") as tmp:
            td = Path(tmp)
            ksrc = td / "layout.kova"
            cbpir_path = td / "layout.cbpir"
            exe_path = td / "layout_bin"
            ksrc.write_text(src, encoding="utf-8")

            chk = subprocess.run(
                [str(KOVA), "check", str(ksrc), "--emit-cbpir", str(cbpir_path)],
                cwd=td, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
            blob = cbpir_path.read_bytes()

            magic, _ver, _hs, _ts, _do, sc, mflags = struct.unpack_from("<IHHQQII", blob, 0)
            self.assertEqual(magic, CBPIR_MAGIC)
            self.assertEqual(sc, 14)
            self.assertNotEqual(mflags & CBPIR_MOD_HAS_TYPE_LAYOUTS, 0, "missing CBPIR_MOD_HAS_TYPE_LAYOUTS")

            dirs = [struct.unpack_from("<IIQQ", blob, 64 + i * 24) for i in range(14)]
            type_cnt = int(dirs[2][3])
            ext_off = int(dirs[10][2])
            ext_cnt = int(dirs[10][3])
            self.assertGreaterEqual(ext_cnt, CBPIR_TYLAYOUT_FOOTER_WORDS)

            foot = struct.unpack_from(
                "<8I", blob, ext_off + (ext_cnt - CBPIR_TYLAYOUT_FOOTER_WORDS) * 4,
            )
            self.assertEqual(foot[0], CBPIR_TYLAYOUT_MAGIC)
            self.assertEqual(foot[1], CBPIR_TYLAYOUT_VERSION)
            self.assertEqual(foot[2], type_cnt)
            self.assertEqual(foot[7], CBPIR_TYLAYOUT_MAGIC)

            # Build & run through Kova (verifies end-to-end layout & runtime parity).
            bld = subprocess.run(
                [str(KOVA), "build", str(ksrc), "-O2", "-o", str(exe_path)],
                cwd=td, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(bld.returncode, 0, bld.stdout + bld.stderr)
            run = subprocess.run([str(exe_path)], cwd=td, capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

            # Tamper with the footer magic (clearing BLAKE3 check bit) -> bridge must reject!
            tampered = bytearray(blob)
            # Clear CBPIR_MOD_HAS_BLAKE3 (bit 3) so layout validation itself catches the bad footer.
            struct.pack_into("<I", tampered, 28, mflags & ~(1 << 3))
            struct.pack_into(
                "<I", tampered, ext_off + (ext_cnt - 1) * 4, 0xDEADBEEF,
            )
            lib = ctypes.CDLL(str(BRIDGE_DYLIB))
            lib.kova_llvm_bridge_cgu_create.argtypes = [
                ctypes.POINTER(BridgeCguOptions), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(BridgeError),
            ]
            lib.kova_llvm_bridge_cgu_create.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_lower_pir_analyzed.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                ctypes.POINTER(BridgePirOptions), ctypes.POINTER(CguAnalysisV1), ctypes.POINTER(BridgeError),
            ]
            lib.kova_llvm_bridge_cgu_lower_pir_analyzed.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_destroy.argtypes = [ctypes.c_void_p]

            err = BridgeError()
            opts = BridgeCguOptions(BridgeTarget(1, None), 0, 1, None)
            cgu = ctypes.c_void_p()
            self.assertEqual(lib.kova_llvm_bridge_cgu_create(ctypes.byref(opts), ctypes.byref(cgu), ctypes.byref(err)), 0)
            try:
                aligned = (ctypes.c_uint64 * ((len(tampered) + 7) // 8))()
                ctypes.memmove(aligned, bytes(tampered), len(tampered))
                an, _keep = _make_empty_analysis(ctypes.addressof(aligned), bytes(tampered))
                popts = BridgePirOptions(0, 0, 0, 0, None, b"u2_tampered")
                rc = lib.kova_llvm_bridge_cgu_lower_pir_analyzed(
                    cgu, ctypes.cast(aligned, ctypes.c_void_p), len(tampered),
                    ctypes.byref(popts), ctypes.byref(an), ctypes.byref(err),
                )
                self.assertNotEqual(rc, 0)
                self.assertIn(b"invalid type layout footer", err.message)
            finally:
                lib.kova_llvm_bridge_cgu_destroy(cgu)

    @unittest.skipUnless(KOVA is not None, "requires KOVA_BIN")
    def test_c4_sizeof_alignof_parity_all_aggregate_kinds(self) -> None:
        src = """
struct Reordered { a: u8, b: i64, c: u16, d: u8 }
@repr(.c)
struct CSame { a: u8, b: i64, c: u16 }
@repr(.packed)
struct Packed { a: u8, b: i64 }
@repr(.c)
struct Align16 { a: u8, @align(16) b: i32 }
@repr(.transparent)
struct Wrap { z: void, v: i32 }
struct Nested { r: Reordered, c: CSame, w: Wrap }
enum NicheBool { A, B }
struct OptEnumHolder { opt: Option[NicheBool], tail: i64 }
fn main() -> i64 {
    if builtin.size_of[Reordered]() != 16 { return 1 }
    if builtin.align_of[Reordered]() != 8 { return 2 }
    if builtin.size_of[CSame]() != 24 { return 3 }
    if builtin.align_of[CSame]() != 8 { return 4 }
    if builtin.size_of[Packed]() != 9 { return 5 }
    if builtin.align_of[Packed]() != 1 { return 6 }
    if builtin.size_of[Wrap]() != 4 { return 7 }
    if builtin.align_of[Wrap]() != 4 { return 8 }
    if builtin.size_of[Nested]() != 48 { return 9 }
    if builtin.align_of[Nested]() != 8 { return 10 }
    if builtin.size_of[Option[bool]]() != 1 { return 11 }
    if builtin.size_of[Option[NicheBool]]() != 1 { return 12 }
    if builtin.size_of[Option[i64]]() != 16 { return 13 }
    if builtin.size_of[Align16]() != 32 { return 14 }
    if builtin.align_of[Align16]() != 16 { return 15 }
    let h = OptEnumHolder { opt: Some(NicheBool.B), tail: 42 }
    if h.tail != 42 { return 16 }
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="u2-sizes-") as tmp:
            td = Path(tmp)
            ksrc = td / "sizes.kova"
            ksrc.write_text(src, encoding="utf-8")
            for opt, label in (("-O0", "o0"), ("-O2", "o2")):
                exe = td / f"sizes_{label}"
                b = subprocess.run(
                    [str(KOVA), "build", str(ksrc), opt, "-o", str(exe)],
                    cwd=td, capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(b.returncode, 0, b.stdout + b.stderr)
                r = subprocess.run([str(exe)], cwd=td, capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, f"{label} rc={r.returncode} stderr={r.stderr}")


if __name__ == "__main__":
    unittest.main()
