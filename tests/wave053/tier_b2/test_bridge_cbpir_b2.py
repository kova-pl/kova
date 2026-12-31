#!/usr/bin/env python3
"""End-to-end ctypes tests for 0.5.3 Tier B-2 authoritative CBPIR metadata.

Tests `libkova_llvm_bridge` directly with crafted CBPIR v1 blobs so the suite
remains runnable even independently of frontend/borrow-checker regressions.
"""

import ctypes
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CBPIR_MAGIC = 0x52504243
CBPIR_VERSION = 1
CBPIR_HEADER_SIZE = 64
CBPIR_SECTION_COUNT = 14
CBPIR_PAYLOAD_OFFSET = CBPIR_HEADER_SIZE + CBPIR_SECTION_COUNT * 24
CBPIR_NONE = 0xFFFFFFFF

CBPIR_MOD_CORO_SPLIT_DONE = 1 << 4
CBPIR_TY_VOID = 1
CBPIR_TY_I32 = 5
CBPIR_TY_I64 = 6
CBPIR_TY_PTR_MUT = 32

CBPIR_FN_EXTERN = 1 << 0
CBPIR_FN_NO_SUSPEND = 1 << 4
CBPIR_FN_IS_PUB = 1 << 17
CBPIR_FN_SL_ENTRY = 1 << 21

CBPIR_WIRE_NORETURN = 1 << 59
CBPIR_SL_ROLE_SHIFT = 60
CBPIR_SL_ROLE_INIT_IN_PLACE = 2
CBPIR_SL_ROLE_RESUME = 6
CBPIR_SL_ROLE_DESTROY = 7

CBPIR_BLKF_ENTRY = 1
CBPIR_OP_PARAM = 2
CBPIR_OP_ADD = 7
CBPIR_OP_RETURN = 20
CBPIR_FLAG_NO_OVERFLOW = 1 << 9


def with_sl_role(eff: int, role: int) -> int:
    return (eff & ~(7 << CBPIR_SL_ROLE_SHIFT)) | ((role & 7) << CBPIR_SL_ROLE_SHIFT)


def _pad8(data: bytearray) -> bytes:
    rem = len(data) & 7
    if rem:
        data.extend(b"\x00" * (8 - rem))
    return bytes(data)


class CbpirBuilder:
    def __init__(self) -> None:
        self.strtab = bytearray(b"\x00")
        self.syms = bytearray()
        self.sym_count = 0
        self.types = bytearray()
        self.type_count = 0
        self.fields = bytearray()
        self.field_count = 0
        self.variants = bytearray()
        self.globals = bytearray()
        self.funcs = bytearray()
        self.func_count = 0
        self.pods = bytearray()
        self.pod_count = 0
        self.blocks = bytearray()
        self.block_count = 0
        self.insts = bytearray()
        self.inst_count = 0
        self.extra = bytearray()
        self.extra_count = 0
        self.consts = bytearray()
        self.span_scopes = bytearray()
        self.files = bytearray()

    def sym(self, text: str) -> int:
        enc = text.encode("utf-8")
        off = len(self.strtab)
        self.strtab.extend(enc + b"\x00")
        sid = self.sym_count
        self.syms.extend(struct.pack("<IIQ", off, len(enc), 0))
        self.sym_count += 1
        return sid

    def ty(self, kind: int, first: int = CBPIR_NONE, align: int = 0) -> int:
        tid = self.type_count
        self.types.extend(struct.pack("<BBHIIIIIII", kind, 0, 0, align, CBPIR_NONE, CBPIR_NONE, first, CBPIR_NONE, 0, 0))
        self.type_count += 1
        return tid

    def field(self, name_sym: int, type_id: int, align: int = 8) -> int:
        fid = self.field_count
        self.fields.extend(struct.pack("<IIII", name_sym, type_id, align, 0))
        self.field_count += 1
        return fid

    def func(self, name: str, ret_type: int, params_start: int = 0, params_len: int = 0,
             flags: int = 0, pod_index: int = CBPIR_NONE, effect_mask: int = 0) -> int:
        sid = self.sym(name)
        fid = self.func_count
        self.funcs.extend(struct.pack(
            "<IIIIIIIIIIQ", sid, sid, CBPIR_NONE, ret_type,
            params_start, params_len, CBPIR_NONE, CBPIR_NONE,
            flags, pod_index, effect_mask,
        ))
        self.func_count += 1
        return fid

    def extra_u32(self, val: int) -> int:
        idx = self.extra_count
        self.extra.extend(struct.pack("<I", val))
        self.extra_count += 1
        return idx

    def inst(self, opcode: int, flags: int, result_id: int, type_id: int,
             op0: int = 0, op1: int = 0, op2: int = 0) -> int:
        idx = self.inst_count
        self.insts.extend(struct.pack("<HHIIIIIII", opcode, flags, result_id, type_id, op0, op1, op2, CBPIR_NONE, CBPIR_NONE))
        self.inst_count += 1
        return idx

    def block(self, inst_locals: list[int], flags: int = CBPIR_BLKF_ENTRY) -> int:
        start = self.extra_count
        for li in inst_locals:
            self.extra_u32(li)
        bid = self.block_count
        self.blocks.extend(struct.pack("<IIIIII", start, len(inst_locals), CBPIR_NONE, 0, 0, flags))
        self.block_count += 1
        return bid

    def pod(self, fn_id: int, blocks_start: int, blocks_len: int, insts_start: int, insts_len: int) -> int:
        pid = self.pod_count
        self.pods.extend(struct.pack(
            "<IIIIIIIIIIII", fn_id, blocks_start, blocks_len, insts_start, insts_len,
            0, 0, 0, 0, CBPIR_NONE, 0, 0,
        ))
        self.pod_count += 1
        return pid

    def build(self, module_flags: int = 0) -> bytes:
        sections = [
            (1, 1, self.strtab, len(self.strtab)),
            (2, 16, self.syms, self.sym_count),
            (3, 32, self.types, self.type_count),
            (4, 16, self.fields, self.field_count),
            (5, 16, self.variants, 0),
            (6, 32, self.globals, 0),
            (7, 48, self.funcs, self.func_count),
            (8, 48, self.pods, self.pod_count),
            (9, 24, self.blocks, self.block_count),
            (10, 32, self.insts, self.inst_count),
            (11, 4, self.extra, self.extra_count),
            (12, 16, self.consts, 0),
            (13, 8, self.span_scopes, 0),
            (14, 8, self.files, 0),
        ]
        dirs = bytearray()
        payload = bytearray()
        off = CBPIR_PAYLOAD_OFFSET
        for kind, stride, raw, count in sections:
            dirs.extend(struct.pack("<IIQQ", kind, stride, off, count))
            padded = _pad8(bytearray(raw))
            payload.extend(padded)
            off += len(padded)
        hdr = struct.pack(
            "<IHHQQIIII24s",
            CBPIR_MAGIC, CBPIR_VERSION, CBPIR_HEADER_SIZE, off,
            CBPIR_HEADER_SIZE, CBPIR_SECTION_COUNT, module_flags,
            CBPIR_NONE, CBPIR_NONE, b"\x00" * 24,
        )
        return hdr + bytes(dirs) + bytes(payload)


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


def load_bridge():
    env_path = os.environ.get("KOVA_LLVM_BRIDGE_PATH")
    candidates = [Path(env_path)] if env_path else [
        ROOT / "build" / "libkova_llvm_bridge.dylib",
        ROOT / "build" / "libkova_llvm_bridge.so",
    ]
    for path in candidates:
        if path.is_file():
            lib = ctypes.CDLL(str(path))
            lib.kova_llvm_bridge_cgu_create.argtypes = [ctypes.POINTER(BridgeCguOptions), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(BridgeError)]
            lib.kova_llvm_bridge_cgu_create.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_lower_pir.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(BridgePirOptions), ctypes.POINTER(BridgeError)]
            lib.kova_llvm_bridge_cgu_lower_pir.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_emit_ir.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(BridgeError)]
            lib.kova_llvm_bridge_cgu_emit_ir.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_destroy.argtypes = [ctypes.c_void_p]
            lib.kova_llvm_bridge_cgu_destroy.restype = None
            return lib
    raise unittest.SkipTest("libkova_llvm_bridge not found; set KOVA_LLVM_BRIDGE_PATH")


def lower_blob(lib, blob: bytes, shard: list[int] | None = None) -> str:
    err = BridgeError()
    opts = BridgeCguOptions(BridgeTarget(1, None), 0, 0, None)
    cgu = ctypes.c_void_p()
    rc = lib.kova_llvm_bridge_cgu_create(ctypes.byref(opts), ctypes.byref(cgu), ctypes.byref(err))
    assert rc == 0, err.message.decode()
    try:
        aligned = (ctypes.c_char * (len(blob) + 8))()
        addr = ctypes.addressof(aligned)
        pad = (8 - (addr & 7)) & 7
        ctypes.memmove(addr + pad, blob, len(blob))
        shard_arr = None
        shard_cnt = 0
        if shard is not None:
            shard_arr = (ctypes.c_uint32 * len(shard))(*shard)
            shard_cnt = len(shard)
        pir_opts = BridgePirOptions(0, 0, 0, shard_cnt, shard_arr, b"tier_b2")
        rc = lib.kova_llvm_bridge_cgu_lower_pir(cgu, ctypes.c_void_p(addr + pad), len(blob), ctypes.byref(pir_opts), ctypes.byref(err))
        assert rc == 0, err.message.decode()
        with tempfile.NamedTemporaryFile(suffix=".ll", delete=False) as tf:
            ir_path = tf.name
        try:
            rc = lib.kova_llvm_bridge_cgu_emit_ir(cgu, ir_path.encode("utf-8"), ctypes.byref(err))
            assert rc == 0, err.message.decode()
            return Path(ir_path).read_text(encoding="utf-8")
        finally:
            Path(ir_path).unlink(missing_ok=True)
    finally:
        lib.kova_llvm_bridge_cgu_destroy(cgu)


class TierB2BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lib = load_bridge()

    def test_noreturn_wire_bit_drives_llvm_attr(self) -> None:
        b = CbpirBuilder()
        t_void = b.ty(CBPIR_TY_VOID)
        b.func("custom_noreturn_helper", t_void, flags=CBPIR_FN_EXTERN, effect_mask=CBPIR_WIRE_NORETURN)
        b.func("keel_rt_fatal_trap", t_void, flags=CBPIR_FN_EXTERN, effect_mask=0)
        b.func("keel_trap_custom", t_void, flags=CBPIR_FN_EXTERN, effect_mask=0)
        ir = lower_blob(self.lib, b.build())
        # Both custom_noreturn_helper (via CBPIR_WIRE_NORETURN) and keel_rt_fatal_trap
        # must carry cold noreturn nounwind; keel_trap_custom must NOT.
        attrs = {}
        for line in ir.splitlines():
            if line.startswith("attributes #"):
                tag = line.split("=", 1)[0].replace("attributes ", "").strip()
                attrs[tag] = line
        def fn_attr_line(name: str) -> str:
            for line in ir.splitlines():
                if f"@{name}(" in line and line.startswith("declare "):
                    for tok in line.split():
                        if tok.startswith("#"):
                            return attrs.get(tok, "")
                    return ""
            return ""
        self.assertIn("noreturn", fn_attr_line("custom_noreturn_helper"))
        self.assertIn("cold", fn_attr_line("custom_noreturn_helper"))
        self.assertIn("noreturn", fn_attr_line("keel_rt_fatal_trap"))
        self.assertNotIn("noreturn", fn_attr_line("keel_trap_custom"))

    def test_checked_arith_and_explicit_in_place_role_shard_expansion(self) -> None:
        b = CbpirBuilder()
        t_void = b.ty(CBPIR_TY_VOID)
        t_i64 = b.ty(CBPIR_TY_I64)
        t_ptr = b.ty(CBPIR_TY_PTR_MUT, first=t_void, align=8)
        s_a = b.sym("a")
        s_b = b.sym("b")
        p_ab = b.field(s_a, t_i64, 8)
        b.field(s_b, t_i64, 8)
        p_ptr = b.field(b.sym("p"), t_ptr, 8)
        b.field(b.sym("q"), t_ptr, 8)
        b.field(b.sym("s"), t_ptr, 8)

        # fn 0: parent_fn (pub, defined pod in shard 0)
        b0 = b.block([])
        b.pod(0, b0, 1, 0, 0)
        b.func("parent_fn", t_void, flags=CBPIR_FN_IS_PUB | CBPIR_FN_NO_SUSPEND, pod_index=0)
        # fn 1: parent_fn$sl_init_in_place renamed with custom 17-byte suffix; explicit role bit MUST link to parent_fn!
        p1_i0 = b.inst_count
        b.inst(CBPIR_OP_PARAM, 0, 0, t_ptr, 0)
        b.inst(CBPIR_OP_RETURN, 0, CBPIR_NONE, t_ptr, 0)
        b1 = b.block([0, 1])
        b.pod(1, b1, 1, p1_i0, 2)
        b.func("parent_fn$custom_in_place!", t_ptr, params_start=p_ptr, params_len=3,
               flags=CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND, pod_index=1,
               effect_mask=with_sl_role(0, CBPIR_SL_ROLE_INIT_IN_PLACE))
        # fn 2: parent_fn$sl_resume with one checked ADD and one NO_OVERFLOW ADD
        p2_i0 = b.inst_count
        b.inst(CBPIR_OP_PARAM, 0, 0, t_i64, 0)
        b.inst(CBPIR_OP_PARAM, 0, 1, t_i64, 1)
        b.inst(CBPIR_OP_ADD, 0, 2, t_i64, 0, 1)
        b.inst(CBPIR_OP_ADD, CBPIR_FLAG_NO_OVERFLOW, 3, t_i64, 2, 1)
        b.inst(CBPIR_OP_RETURN, 0, CBPIR_NONE, t_i64, 3)
        b2 = b.block([0, 1, 2, 3, 4])
        b.pod(2, b2, 1, p2_i0, 5)
        b.func("parent_fn$sl_resume", t_i64, params_start=p_ab, params_len=2,
               flags=CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND, pod_index=2,
               effect_mask=with_sl_role(0, CBPIR_SL_ROLE_RESUME))
        # fn 3: parent_fn$sl_destroy (explicit DESTROY role)
        b.func("parent_fn$sl_destroy", t_void, params_start=p_ptr, params_len=2,
               flags=CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND,
               effect_mask=with_sl_role(0, CBPIR_SL_ROLE_DESTROY))
        # fn 4: unrelated_other_shard (must NOT be defined when lowering shard=[0])
        b4 = b.block([])
        b.pod(4, b4, 1, 0, 0)
        b.func("unrelated_other_shard", t_void, flags=CBPIR_FN_IS_PUB | CBPIR_FN_NO_SUSPEND, pod_index=3)

        blob = b.build(CBPIR_MOD_CORO_SPLIT_DONE)
        ir = lower_blob(self.lib, blob, shard=[0])

        def is_defined(sym: str) -> bool:
            return any(line.startswith("define ") and f'"{sym}"' in line for line in ir.splitlines()) or \
                any(line.startswith("define ") and f"@{sym}(" in line for line in ir.splitlines())

        def is_declared(sym: str) -> bool:
            return any(line.startswith("declare ") and (f'"{sym}"' in line or f"@{sym}(" in line) for line in ir.splitlines())

        self.assertTrue(is_defined("parent_fn"), ir)
        self.assertTrue(is_defined("parent_fn$custom_in_place!"), ir)
        self.assertTrue(is_defined("parent_fn$sl_resume"), ir)
        self.assertFalse(is_defined("unrelated_other_shard"), ir)
        self.assertTrue(is_declared("unrelated_other_shard"), ir)
        self.assertIn("llvm.sadd.with.overflow.i64", ir)
        self.assertIn("add nsw i64", ir)


if __name__ == "__main__":
    unittest.main()
