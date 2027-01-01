#!/usr/bin/env python3
"""Dynamic LLVM bridge parity & negative validation test for CguAnalysisV1 (Tier A1)."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import struct
import tempfile
import unittest

# CBPIR v1 wire constants (must match compiler/backend/llvm/bridge/cbpir_wire.h)
CBPIR_MAGIC = 0x52504243
CBPIR_VERSION = 1
CBPIR_HEADER_SIZE = 64
CBPIR_SECTION_COUNT = 14
CBPIR_PAYLOAD_OFFSET = 400
CBPIR_NONE = 0xFFFFFFFF

STRIDES = [1, 16, 32, 16, 16, 32, 48, 48, 24, 32, 4, 16, 8, 8]

TY_VOID = 1
TY_I64 = 6
FN_WEAK_ODR = 1 << 10
FN_ALWAYSINLINE = 1 << 13
FN_IS_PUB = 1 << 17
FN_SL_ENTRY = 1 << 21

OP_RETURN = 20
OP_CALL = 13
OP_FN_ADDR = 92
OP_CONST = 3
CONST_INT = 2
XTAG_VALUE = 1

FLAG_ADDRESS_TAKEN = 1 << 0
FLAG_MONO_SPEC = 1 << 1
FLAG_PRUNABLE_LOCAL = 1 << 2
FLAG_HAS_SL_CHILD = 1 << 3

EDGE_DIRECT_CALL = 0
EDGE_INDIRECT_ADDR = 1
EDGE_SL_CHILD = 2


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


class BridgeError(ctypes.Structure):
    _fields_ = [("message", ctypes.c_char * 512)]


def align8(data: bytearray) -> None:
    while len(data) & 7:
        data.append(0)


def build_test_cbpir() -> tuple[bytes, dict]:
    """Build a valid multi-function CBPIR v1 blob exercising A1 analysis rules."""
    strtab = bytearray(b"\x00")
    syms: list[tuple[int, int]] = []
    sym_map: dict[str, int] = {}

    def intern(s: str) -> int:
        if s in sym_map:
            return sym_map[s]
        b = s.encode("utf-8")
        off = len(strtab)
        strtab.extend(b + b"\x00")
        sid = len(syms)
        syms.append((off, len(b)))
        sym_map[s] = sid
        return sid

    pkg_sym = intern("a1pkg")
    names = [
        "main",           # 0: root
        "helper",         # 1: direct callee of main
        "foo$m$i64",      # 2: prunable local mono spec, called by shard 0 (main)
        "dead$m$i64",     # 3: prunable local mono spec, unreachable -> pruned
        "cb",             # 4: address-taken via OP_FN_ADDR
        "inl_fn",         # 5: @inline(always) owned by shard 0, called by shard 1
        "coro",           # 6: parent of coro$sl_init
        "coro$sl_init",   # 7: SL_ENTRY child of coro
    ]
    name_syms = [intern(n) for n in names]

    # Types: 0 = void, 1 = i64
    types = [
        struct.pack("<BBHIIIIIII", TY_VOID, 0, 0, 1, CBPIR_NONE, CBPIR_NONE, CBPIR_NONE, CBPIR_NONE, 0, 0),
        struct.pack("<BBHIIIIIII", TY_I64, 0, 0, 8, CBPIR_NONE, CBPIR_NONE, CBPIR_NONE, CBPIR_NONE, 0, 0),
    ]
    # Const 0 = integer 0 (i64)
    consts = [struct.pack("<IIQ", CONST_INT, 1, 0)]

    extra: list[int] = []
    insts: list[bytes] = []
    blocks: list[bytes] = []
    pods: list[bytes] = []

    def add_pod(fn_id: int, pod_insts: list[tuple[int, int, int, int, int, int, int]]) -> int:
        # Each tuple: (opcode, flags, result_id, type_id, op0, op1, op2)
        istart = len(insts)
        b_inst_start = len(extra)
        for idx, (op, fl, res, ty, o0, o1, o2) in enumerate(pod_insts):
            insts.append(struct.pack("<HHIIIIIII", op, fl, res, ty, o0, o1, o2, CBPIR_NONE, CBPIR_NONE))
            extra.append(idx)
        bstart = len(blocks)
        tail = len(pod_insts) - 1 if pod_insts else CBPIR_NONE
        blocks.append(struct.pack("<IIIIII", b_inst_start, len(pod_insts), tail, 0, 0, 1))
        pid = len(pods)
        pods.append(struct.pack("<IIIIIIIIIIII", fn_id, bstart, 1, istart, len(pod_insts), 0, 0, 0, 0, CBPIR_NONE, 0, 0))
        return pid

    # Helper to emit call with 0 args returning i64
    def call_inst(res: int, callee: int) -> tuple:
        return (OP_CALL, 0, res, 1, 0, 0, callee)

    # Pod 0 (main): calls helper (1), calls foo$m$i64 (2), takes fn_addr of cb (4), returns 0
    zero_arg = len(extra)
    p0 = add_pod(0, [
        call_inst(0, 1),
        call_inst(1, 2),
        (OP_FN_ADDR, 0, 2, 1, 4, CBPIR_NONE, CBPIR_NONE),
        (OP_CONST, 0, 3, 1, 0, 0, 0),
        (OP_RETURN, 0, CBPIR_NONE, 1, 3, 0, 0),
    ])
    # Pod 1 (helper): calls inl_fn (5), returns res
    p1 = add_pod(1, [
        call_inst(0, 5),
        (OP_RETURN, 0, CBPIR_NONE, 1, 0, 0, 0),
    ])
    # Pods 2..7: simple return 0
    ret0_insts = [(OP_CONST, 0, 0, 1, 0, 0, 0), (OP_RETURN, 0, CBPIR_NONE, 1, 0, 0, 0)]
    p2 = add_pod(2, ret0_insts)
    p3 = add_pod(3, ret0_insts)
    p4 = add_pod(4, ret0_insts)
    p5 = add_pod(5, ret0_insts)
    p6 = add_pod(6, ret0_insts)
    p7 = add_pod(7, ret0_insts)
    pod_ids = [p0, p1, p2, p3, p4, p5, p6, p7]

    fn_flags = [
        FN_IS_PUB,                # 0: main
        FN_IS_PUB,                # 1: helper
        FN_WEAK_ODR,              # 2: foo$m$i64 (prunable local)
        FN_WEAK_ODR,              # 3: dead$m$i64 (prunable local, unreachable)
        FN_IS_PUB,                # 4: cb (address-taken)
        FN_IS_PUB | FN_ALWAYSINLINE,  # 5: inl_fn
        FN_IS_PUB,                # 6: coro
        FN_SL_ENTRY,              # 7: coro$sl_init
    ]
    funcs = [
        struct.pack("<IIIIIIIIIIQ", name_syms[i], name_syms[i], CBPIR_NONE, 1, 0, 0,
                    CBPIR_NONE, CBPIR_NONE, fn_flags[i], pod_ids[i], 0)
        for i in range(8)
    ]

    sec_bytes = [
        bytes(strtab),
        b"".join(struct.pack("<IIQ", o, l, 0) for o, l in syms),
        b"".join(types),
        b"",  # fields
        b"",  # variants
        b"",  # globals
        b"".join(funcs),
        b"".join(pods),
        b"".join(blocks),
        b"".join(insts),
        b"".join(struct.pack("<I", x) for x in extra),
        b"".join(consts),
        b"",  # spans/scopes
        b"",  # files
    ]
    sec_counts = [
        len(strtab), len(syms), len(types), 0, 0, 0, len(funcs),
        len(pods), len(blocks), len(insts), len(extra), len(consts), 0, 0,
    ]

    payload = bytearray()
    dir_entries = bytearray()
    off = CBPIR_PAYLOAD_OFFSET
    for i in range(CBPIR_SECTION_COUNT):
        dir_entries.extend(struct.pack("<IIQQ", i + 1, STRIDES[i], off, sec_counts[i]))
        payload.extend(sec_bytes[i])
        align8(payload)
        off = CBPIR_PAYLOAD_OFFSET + len(payload)

    total_size = CBPIR_PAYLOAD_OFFSET + len(payload)
    header = struct.pack("<IHHQQIIII24s", CBPIR_MAGIC, CBPIR_VERSION, CBPIR_HEADER_SIZE,
                         total_size, 64, CBPIR_SECTION_COUNT, 0, pkg_sym, 0, b"\x00" * 24)
    blob = header + bytes(dir_entries) + bytes(payload)
    assert len(blob) == total_size and (len(blob) & 7) == 0

    meta = {
        "fn_count": len(funcs),
        "sym_count": len(syms),
        "names": names,
        "name_syms": name_syms,
    }
    return blob, meta


def build_matching_analysis(buf_addr: int, blob_len: int, meta: dict):
    fc = meta["fn_count"]
    sc = meta["sym_count"]
    flags = (ctypes.c_uint32 * fc)(
        0,                            # 0: main
        0,                            # 1: helper
        FLAG_MONO_SPEC | FLAG_PRUNABLE_LOCAL,  # 2: foo$m$i64
        FLAG_MONO_SPEC | FLAG_PRUNABLE_LOCAL,  # 3: dead$m$i64
        FLAG_ADDRESS_TAKEN,           # 4: cb
        0,                            # 5: inl_fn
        FLAG_HAS_SL_CHILD,            # 6: coro
        0,                            # 7: coro$sl_init
    )
    symbol_fn = (ctypes.c_uint32 * sc)(*([CBPIR_NONE] * sc))
    for fid, sid in enumerate(meta["name_syms"]):
        symbol_fn[sid] = fid
    sl_parent = (ctypes.c_uint32 * fc)(*([CBPIR_NONE] * fc))
    sl_parent[7] = 6

    adj = [
        [(1, EDGE_DIRECT_CALL), (2, EDGE_DIRECT_CALL), (4, EDGE_INDIRECT_ADDR)],
        [(5, EDGE_DIRECT_CALL)],
        [], [], [], [],
        [(7, EDGE_SL_CHILD)],
        [],
    ]
    edge_offsets_list = []
    edge_targets_list = []
    edge_kinds_list = []
    for edges in adj:
        edge_offsets_list.append(len(edge_targets_list))
        for t, k in edges:
            edge_targets_list.append(t)
            edge_kinds_list.append(k)
    edge_offsets_list.append(len(edge_targets_list))

    eo = (ctypes.c_uint32 * (fc + 1))(*edge_offsets_list)
    et = (ctypes.c_uint32 * len(edge_targets_list))(*edge_targets_list)
    ek = (ctypes.c_uint8 * len(edge_kinds_list))(*edge_kinds_list)
    an = CguAnalysisV1(
        version=1,
        fn_count=fc,
        edge_count=len(edge_targets_list),
        sym_count=sc,
        blob_addr=buf_addr,
        blob_len=blob_len,
        flags=flags,
        symbol_fn=symbol_fn,
        sl_parent=sl_parent,
        edge_offsets=eo,
        edge_targets=et,
        edge_kinds=ek,
    )
    return an, (flags, symbol_fn, sl_parent, eo, et, ek)


def load_bridge():
    dylib = os.environ.get("KOVA_A1_BRIDGE_DYLIB", "/tmp/a1_bridge/libkova_llvm_bridge.dylib")
    if not Path(dylib).is_file():
        return None
    lib = ctypes.CDLL(dylib)
    lib.kova_llvm_bridge_cgu_create.argtypes = [
        ctypes.POINTER(BridgeCguOptions), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(BridgeError)
    ]
    lib.kova_llvm_bridge_cgu_create.restype = ctypes.c_int32
    lib.kova_llvm_bridge_cgu_lower_pir.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t,
        ctypes.POINTER(BridgePirOptions), ctypes.POINTER(BridgeError)
    ]
    lib.kova_llvm_bridge_cgu_lower_pir.restype = ctypes.c_int32
    lib.kova_llvm_bridge_cgu_lower_pir_analyzed.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t,
        ctypes.POINTER(BridgePirOptions), ctypes.POINTER(CguAnalysisV1), ctypes.POINTER(BridgeError)
    ]
    lib.kova_llvm_bridge_cgu_lower_pir_analyzed.restype = ctypes.c_int32
    lib.kova_llvm_bridge_cgu_emit_ir.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(BridgeError)
    ]
    lib.kova_llvm_bridge_cgu_emit_ir.restype = ctypes.c_int32
    lib.kova_llvm_bridge_cgu_destroy.argtypes = [ctypes.c_void_p]
    return lib


class ArchA1BridgeParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lib = load_bridge()
        if self.lib is None:
            self.skipTest("test bridge dylib not built (set KOVA_A1_BRIDGE_DYLIB)")
        self.blob, self.meta = build_test_cbpir()
        self.blob_buf = ctypes.create_string_buffer(self.blob, len(self.blob))
        self.blob_addr = ctypes.addressof(self.blob_buf)

    def _lower_to_ir(self, opt: int, shard: list[int] | None, an: CguAnalysisV1 | None) -> tuple[int, str, str]:
        cgu_opts = BridgeCguOptions(BridgeTarget(1, None), opt, 1, None)
        cgu = ctypes.c_void_p()
        err = BridgeError()
        self.assertEqual(self.lib.kova_llvm_bridge_cgu_create(ctypes.byref(cgu_opts), ctypes.byref(cgu), ctypes.byref(err)), 0, err.message.decode())
        try:
            shard_arr = None
            shard_cnt = 0
            if shard is not None:
                shard_cnt = len(shard)
                shard_arr = (ctypes.c_uint32 * shard_cnt)(*shard)
            pir_opts = BridgePirOptions(opt, 1, 0, shard_cnt, shard_arr, b"a1_test")
            if an is None:
                rc = self.lib.kova_llvm_bridge_cgu_lower_pir(cgu, self.blob_buf, len(self.blob), ctypes.byref(pir_opts), ctypes.byref(err))
            else:
                rc = self.lib.kova_llvm_bridge_cgu_lower_pir_analyzed(cgu, self.blob_buf, len(self.blob), ctypes.byref(pir_opts), ctypes.byref(an), ctypes.byref(err))
            if rc != 0:
                return rc, "", err.message.decode()
            with tempfile.NamedTemporaryFile(suffix=".ll", delete=False) as tf:
                ll_path = tf.name
            try:
                rc2 = self.lib.kova_llvm_bridge_cgu_emit_ir(cgu, ll_path.encode("utf-8"), ctypes.byref(err))
                self.assertEqual(rc2, 0, err.message.decode())
                return 0, Path(ll_path).read_text(encoding="utf-8"), ""
            finally:
                Path(ll_path).unlink(missing_ok=True)
        finally:
            self.lib.kova_llvm_bridge_cgu_destroy(cgu)

    def test_ir_parity_single_and_4_cgu_shards(self) -> None:
        an, _keep = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        shards = [
            None,        # single CGU
            [0, 5],      # shard 0: main + inl_fn
            [1, 2],      # shard 1: helper (calls out-of-shard inl_fn) + foo$m$i64
            [3, 4],      # shard 2: dead$m$i64 + cb (address-taken)
            [6],         # shard 3: coro (must pull coro$sl_init)
        ]
        # A01a: null analysis is rejected cleanly (duplicate C++ fallback deleted).
        rc_null, _, err_null = self._lower_to_ir(0, None, None)
        self.assertEqual(rc_null, 1, f"expected INVALID_ARGUMENT for null analysis, got {rc_null}: {err_null}")
        self.assertIn("missing required Kova CguAnalysisV1", err_null)

        for opt in (0, 2):
            for shard in shards:
                rc_new, ir_new, err_new = self._lower_to_ir(opt, shard, an)
                self.assertEqual(rc_new, 0, f"analyzed failed opt={opt} shard={shard}: {err_new}")
                self.assertTrue(len(ir_new) > 0, f"empty IR for opt={opt} shard={shard}")

        # Spot-check semantic invariants on emitted IR:
        _, ir_all, _ = self._lower_to_ir(0, None, an)
        self.assertNotIn('@"dead$m$i64"', ir_all)
        self.assertIn('define internal noundef i64 @"foo$m$i64"()', ir_all)
        self.assertIn("define noundef i64 @cb() #", ir_all)
        self.assertIn("define noundef i64 @helper() local_unnamed_addr #", ir_all)
        _, ir_s1_opt, _ = self._lower_to_ir(2, [1], an)
        self.assertIn("available_externally", ir_s1_opt)
        self.assertIn("@inl_fn", ir_s1_opt)
        _, ir_s3, _ = self._lower_to_ir(0, [6], an)
        self.assertIn('@"coro$sl_init"', ir_s3)

    def test_invalid_cgu_analysis_rejected(self) -> None:
        base, keep = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        cases = [
            ("bad_version", lambda a: setattr(a, "version", 2), "bad version"),
            ("bad_blob_addr", lambda a: setattr(a, "blob_addr", a.blob_addr + 8), "blob mismatch"),
            ("bad_blob_len", lambda a: setattr(a, "blob_len", a.blob_len + 8), "blob mismatch"),
            ("bad_fn_count", lambda a: setattr(a, "fn_count", a.fn_count + 1), "count mismatch"),
            ("bad_sym_count", lambda a: setattr(a, "sym_count", a.sym_count + 1), "count mismatch"),
            ("null_flags", lambda a: setattr(a, "flags", ctypes.POINTER(ctypes.c_uint32)()), "null table"),
            ("null_edge_offsets", lambda a: setattr(a, "edge_offsets", ctypes.POINTER(ctypes.c_uint32)()), "null table"),
        ]
        for label, mutate, expected_msg in cases:
            an, _k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
            mutate(an)
            rc, _, msg = self._lower_to_ir(0, None, an)
            self.assertEqual(rc, 1, f"{label}: expected INVALID_ARGUMENT (1), got {rc} ({msg})")
            self.assertIn(expected_msg, msg, f"{label}: unexpected error {msg!r}")

        # Element-level corruption checks
        an, k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        k[0][0] = 1 << 6  # reserved flag bit
        rc, _, msg = self._lower_to_ir(0, None, an)
        self.assertEqual(rc, 1)
        self.assertIn("reserved flag bit", msg)

        an, k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        k[2][0] = 999  # sl_parent out of bounds
        rc, _, msg = self._lower_to_ir(0, None, an)
        self.assertEqual(rc, 1)
        self.assertIn("sl_parent out of bounds", msg)

        an, k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        k[1][0] = 999  # symbol_fn out of bounds
        rc, _, msg = self._lower_to_ir(0, None, an)
        self.assertEqual(rc, 1)
        self.assertIn("symbol_fn out of bounds", msg)

        an, k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        k[3][1] = 10  # non-monotonic edge_offsets
        rc, _, msg = self._lower_to_ir(0, None, an)
        self.assertEqual(rc, 1)
        self.assertIn("non-monotonic edge_offsets", msg)

        an, k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        k[4][0] = 999  # edge_target out of bounds
        rc, _, msg = self._lower_to_ir(0, None, an)
        self.assertEqual(rc, 1)
        self.assertIn("edge entry out of bounds", msg)

        an, k = build_matching_analysis(self.blob_addr, len(self.blob), self.meta)
        k[5][0] = 5  # invalid edge_kind
        rc, _, msg = self._lower_to_ir(0, None, an)
        self.assertEqual(rc, 1)
        self.assertIn("edge entry out of bounds", msg)


if __name__ == "__main__":
    unittest.main()
