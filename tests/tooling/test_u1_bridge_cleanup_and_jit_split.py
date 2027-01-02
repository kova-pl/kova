#!/usr/bin/env python3
"""Wave 9A Track U1 targeted tests: C1 cleanup, C2 optional kova_llvm_jit split,
C3 Kova-side cbpir_const_sret promotion, and cpp-loc-guard CI removal.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = ROOT / "compiler" / "backend" / "llvm" / "bridge"
CMAKE_DIR = ROOT / "cmake"


class BridgeError(ctypes.Structure):
    _fields_ = [("message", ctypes.c_char * 512)]


class TrackU1BridgeCleanupAndJitSplitTests(unittest.TestCase):
    def test_cpp_loc_guard_ci_removed(self) -> None:
        self.assertFalse((ROOT / ".github/workflows/cpp-loc-guard.yml").exists())
        mq = (ROOT / "scripts/configure_github_merge_queue.py").read_text(encoding="utf-8")
        self.assertNotIn("cpp-loc-guard", mq)

    def test_c1_legacy_keel_aliases_removed_and_stubs_compacted(self) -> None:
        for path in (
            BRIDGE_DIR / "llvm_bridge.cpp",
            BRIDGE_DIR / "llvm_bridge_lazy.c",
            CMAKE_DIR / "kova_llvm_bridge.map",
            CMAKE_DIR / "kova_llvm_bridge.exports",
            CMAKE_DIR / "kova_llvm_bridge.def",
        ):
            self.assertNotIn("keel_llvm_bridge_", path.read_text(encoding="utf-8"), str(path))
        hdr = (BRIDGE_DIR / "llvm_bridge.h").read_text(encoding="utf-8")
        self.assertIn("KOVA_LLVM_BRIDGE_USE_STUBS", hdr)
        self.assertLessEqual(len(hdr.splitlines()), 460)

    def test_bridge_export_tables_cover_all_kova_extern_symbols(self) -> None:
        kova_syms: set[str] = set()
        for path in (ROOT / "compiler").rglob("*.kova"):
            text = path.read_text(encoding="utf-8")
            kova_syms.update(re.findall(r'extern\s+"C"\s+fn\s+(kova_llvm_bridge_\w+)', text))
        self.assertIn("kova_llvm_bridge_cgu_lower_pir_analyzed", kova_syms)
        self.assertIn("kova_llvm_bridge_cgu_set_c_abi_plan", kova_syms)

        def_syms = set(re.findall(r"\b(kova_llvm_bridge_\w+)\b", (CMAKE_DIR / "kova_llvm_bridge.def").read_text(encoding="utf-8")))
        exp_syms = {
            line.strip().lstrip("_")
            for line in (CMAKE_DIR / "kova_llvm_bridge.exports").read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        map_syms = set(re.findall(r"\b(kova_llvm_bridge_\w+)\s*;", (CMAKE_DIR / "kova_llvm_bridge.map").read_text(encoding="utf-8")))

        self.assertEqual(sorted(kova_syms - def_syms), [], "missing from cmake/kova_llvm_bridge.def")
        self.assertEqual(sorted(kova_syms - exp_syms), [], "missing from cmake/kova_llvm_bridge.exports")
        self.assertEqual(sorted(kova_syms - map_syms), [], "missing from cmake/kova_llvm_bridge.map")
        self.assertEqual(def_syms, exp_syms, ".def and .exports diverged")
        self.assertEqual(def_syms, map_syms, ".def and .map diverged")

    def test_c2_jit_split_out_of_core_llvm_bridge_cpp(self) -> None:
        core_cpp = (BRIDGE_DIR / "llvm_bridge.cpp").read_text(encoding="utf-8")
        jit_cpp = (BRIDGE_DIR / "llvm_bridge_jit.cpp").read_text(encoding="utf-8")
        cmake = (CMAKE_DIR / "KovaLlvmBridge.cmake").read_text(encoding="utf-8")

        for token in (
            "::fork(",
            "LLVMJITLink",
            "ExecutionEngine/JITLink",
            "ExecutionEngine/Orc",
            "BridgeUdsMemoryManager",
            "BridgeUdsJITLinkContext",
            "OrcRuntimeDylibGenerator",
            "run_orc_jit_objects",
            "hotpatch_reloc_core.h",
        ):
            self.assertNotIn(token, core_cpp, f"unexpected {token!r} in core llvm_bridge.cpp")

        for token in (
            "BridgeUdsMemoryManager",
            "BridgeUdsJITLinkContext",
            "run_jitlink_uds",
            "kova_llvm_bridge_jitlink_hotpatch",
            "OrcRuntimeDylibGenerator",
            "run_orc_jit_objects",
            "kova_llvm_bridge_jit_run_objects",
        ):
            self.assertIn(token, jit_cpp, f"missing {token!r} in llvm_bridge_jit.cpp")

        self.assertIn("option(KOVA_LLVM_BRIDGE_JIT", cmake)
        self.assertIn("add_library(kova_llvm_jit OBJECT", cmake)
        self.assertIn("#ifndef KOVA_LLVM_BRIDGE_JIT", core_cpp)

    def test_c3_const_sret_promotion_removed_from_cpp_and_moved_to_kova(self) -> None:
        core_cpp = (BRIDGE_DIR / "llvm_bridge.cpp").read_text(encoding="utf-8")
        for token in (
            "serialize_llvm_constant",
            "is_const_sret_getter",
            "is_readonly_alloca_for_init",
            "promote_const_sret_getters",
            "const_sret_fns",
        ):
            self.assertNotIn(token, core_cpp, f"unexpected {token!r} in llvm_bridge.cpp")

        kova_pass = ROOT / "compiler/pir/cbpir_const_sret.kova"
        self.assertTrue(kova_pass.is_file())
        pass_src = kova_pass.read_text(encoding="utf-8")
        self.assertIn("cbpir_promote_const_sret_blob", pass_src)
        self.assertIn("CBPIR_GLOBAL_RODATA", pass_src)
        lower_cgu = (ROOT / "compiler/llvm_lower_cgu.kova").read_text(encoding="utf-8")
        self.assertIn("cbpir_promote_const_sret_blob", lower_cgu)

    def test_c2_nojit_dylib_returns_unavailable_if_configured(self) -> None:
        nojit_lib = Path(os.environ.get("KOVA_U1_NOJIT_BRIDGE", "/tmp/bld-053-u1-nojit/libkova_llvm_bridge.dylib"))
        if not nojit_lib.is_file():
            self.skipTest("no KOVA_LLVM_BRIDGE_JIT=OFF bridge dylib present")
        lib = ctypes.CDLL(str(nojit_lib))
        lib.kova_llvm_bridge_jitlink_hotpatch.argtypes = [
            ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
            ctypes.c_uint32, ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(BridgeError),
        ]
        lib.kova_llvm_bridge_jitlink_hotpatch.restype = ctypes.c_int32
        err = BridgeError()
        entry = ctypes.c_uint64(1)
        epoch = ctypes.c_uint64(1)
        rc = lib.kova_llvm_bridge_jitlink_hotpatch(
            b"a.o", b"a.sock", b"entry", 0, 0,
            ctypes.byref(entry), ctypes.byref(epoch), ctypes.byref(err),
        )
        self.assertEqual(rc, 9)  # KOVA_LLVM_BRIDGE_UNAVAILABLE
        self.assertEqual(entry.value, 0)
        self.assertEqual(epoch.value, 0)
        self.assertIn(b"KOVA_LLVM_BRIDGE_JIT", err.message)

        lib.kova_llvm_bridge_jit_run_objects.argtypes = [
            ctypes.POINTER(ctypes.c_char_p), ctypes.c_size_t, ctypes.c_char_p,
            ctypes.c_int, ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_int), ctypes.c_char_p,
        ]
        lib.kova_llvm_bridge_jit_run_objects.restype = ctypes.c_int32
        objs = (ctypes.c_char_p * 1)(b"a.o")
        exit_code = ctypes.c_int(7)
        err_buf = ctypes.create_string_buffer(512)
        rc2 = lib.kova_llvm_bridge_jit_run_objects(objs, 1, None, 0, None, ctypes.byref(exit_code), err_buf)
        self.assertEqual(rc2, 9)
        self.assertEqual(exit_code.value, 0)
        self.assertIn(b"KOVA_LLVM_BRIDGE_JIT", err_buf.value)

    def test_p1_7_jit_option_changes_bridge_cache_key(self) -> None:
        cmake = (CMAKE_DIR / "KovaLlvmBridge.cmake").read_text(encoding="utf-8")
        m = re.search(r"kova_toolchain_cache\(llvm-bridge.*?OPTIONS\s+(.*?)\)", cmake, re.DOTALL)
        self.assertIsNotNone(m, "kova_toolchain_cache(llvm-bridge ... OPTIONS ...) not found")
        self.assertIn("KOVA_LLVM_BRIDGE_JIT=${KOVA_LLVM_BRIDGE_JIT}", m.group(1))
        # Run the actual KovaToolchainCache.cmake cache function via cmake -P for ON vs OFF.
        with tempfile.TemporaryDirectory(prefix="u1-cache-key-") as tmp:
            td = Path(tmp)
            dummy_in = td / "dummy.cpp"
            dummy_in.write_text("int f() { return 0; }\n", encoding="utf-8")
            script = td / "probe.cmake"
            script.write_text(f"""\
set(CMAKE_SOURCE_DIR "{ROOT}")
set(CMAKE_BINARY_DIR "{td}")
set(CMAKE_BUILD_TYPE "Release")
set(KOVA_CACHE_DIR "{td}/cache")
include("{CMAKE_DIR}/KovaToolchainCache.cmake")
set(_out_keys "")
foreach(_jit IN ITEMS ON OFF)
    set(KOVA_LLVM_BRIDGE_JIT "${{_jit}}")
    kova_toolchain_cache(llvm-bridge "libkova_llvm_bridge.dylib" CXX FINGERPRINT_ONLY
        INPUTS "{dummy_in}"
        OPTIONS "KOVA_LLVM_BRIDGE_JIT=${{KOVA_LLVM_BRIDGE_JIT}}")
    list(APPEND _out_keys "${{_keel_llvm-bridge_cache_key}}")
endforeach()
string(JOIN "|" _joined ${{_out_keys}})
message(STATUS "KEYS=${{_joined}}")
""", encoding="utf-8")
            proc = subprocess.run(["cmake", "-P", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            km = re.search(r"KEYS=([^|\s]+)\|([^\s]+)", proc.stdout)
            self.assertIsNotNone(km, proc.stdout + proc.stderr)
            self.assertNotEqual(km.group(1), km.group(2))

    def test_c3_cbpir_const_sret_array_lit_repeat_blake3_and_llvm_ir(self) -> None:
        kova_bin = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-u1/kova"))
        bridge_lib = Path(os.environ.get("KOVA_LLVM_BRIDGE_PATH", "/tmp/bld-053-u1/libkova_llvm_bridge.dylib"))
        if not kova_bin.is_file() or not bridge_lib.is_file():
            self.skipTest("requires built KOVA_BIN and libkova_llvm_bridge.dylib")

        with tempfile.TemporaryDirectory(prefix="u1-const-sret-") as tmp:
            td = Path(tmp)
            harness = td / "const_sret_probe.kova"
            out_blob = td / "promoted.cbpir"
            harness.write_text(f"""\
package main

import stage1.pir.cbpir_const_sret.{{cbpir_promote_const_sret_blob}}
import stage1.pir.cbpir_format.{{
    CBPIR_CONST_INT, CBPIR_MOD_HAS_BLAKE3, CBPIR_NONE,
    CBPIR_OP_ARRAY_LIT, CBPIR_OP_ARRAY_REPEAT, CBPIR_OP_CONST, CBPIR_OP_RETURN,
    CBPIR_TY_ARRAY, CBPIR_TY_I32, CBPIR_TY_U64,
    CBPIR_XTAG_TYPE, CBPIR_XTAG_VALUE,
    CbpirBlock, CbpirConst, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod, CbpirType,
    cbpir_validate_view,
}}
import std.fs.{{write_bytes}}
import std.process.{{exit}}

fn fail(msg: String) -> void {{
    println("FAIL: " + msg)
    exit(1)
}}

fn run_probe() -> Result[void, String] {{
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let pkg_sym = pool.intern_sym("probe")?
    let lit_sym = pool.intern_sym("__kova_const_LIT")?
    let lit_link = pool.intern_sym("kova_fn_probe____kova_const_LIT")?
    let rep_sym = pool.intern_sym("__kova_const_REP")?
    let rep_link = pool.intern_sym("kova_fn_probe____kova_const_REP")?

    // Sentinel extra_u32[0] > 1 so any hardcoded insts_start = 0 fails immediately.
    let _ = pool.push_extra(0xdeadbeef)?

    // Type 0: u64, Type 1: i32, Type 2: [4]i32 where const_id = 0 != length 4.
    let u64_tid: u32 = 0
    let i32_tid: u32 = 1
    let arr_tid: u32 = 2
    pool.types.push(CbpirType {{ kind: CBPIR_TY_U64, flags: 0, tag_bits: 0, align: 8, name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE, first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0 }})
    pool.types.push(CbpirType {{ kind: CBPIR_TY_I32, flags: 0, tag_bits: 0, align: 4, name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE, first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0 }})
    // Const 0: u64 value 4 (const index 0 != array length 4).
    pool.consts.push(CbpirConst {{ bits_or_off: 4, len_or_hi: CBPIR_CONST_INT, type_id: u64_tid }})
    pool.types.push(CbpirType {{ kind: CBPIR_TY_ARRAY, flags: 0, tag_bits: 0, align: 4, name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE, first: i32_tid, second: 0, extra_start: 0, extra_len: 0 }})

    // Consts 1..4 for LIT [10, 20, 30, 40], Const 5 for REP [7; 4].
    pool.consts.push(CbpirConst {{ bits_or_off: 10, len_or_hi: CBPIR_CONST_INT, type_id: i32_tid }})
    pool.consts.push(CbpirConst {{ bits_or_off: 20, len_or_hi: CBPIR_CONST_INT, type_id: i32_tid }})
    pool.consts.push(CbpirConst {{ bits_or_off: 30, len_or_hi: CBPIR_CONST_INT, type_id: i32_tid }})
    pool.consts.push(CbpirConst {{ bits_or_off: 40, len_or_hi: CBPIR_CONST_INT, type_id: i32_tid }})
    pool.consts.push(CbpirConst {{ bits_or_off: 7, len_or_hi: CBPIR_CONST_INT, type_id: i32_tid }})

    // Pod 0: LIT getter with leading CBPIR_XTAG_TYPE pair.
    let lit_extra = builtin.truncate[u32](builtin.bitcast[u64](pool.extra_u32.len()))
    let _ = pool.push_extra(CBPIR_XTAG_TYPE)?
    let _ = pool.push_extra(arr_tid)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(0)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(1)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(2)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(3)?

    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: i32_tid, op0: 1, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_CONST, flags: 0, result_id: 1, type_id: i32_tid, op0: 2, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_CONST, flags: 0, result_id: 2, type_id: i32_tid, op0: 3, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_CONST, flags: 0, result_id: 3, type_id: i32_tid, op0: 4, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_ARRAY_LIT, flags: 0, result_id: 4, type_id: arr_tid, op0: lit_extra, op1: 10, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: arr_tid, op0: 4, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    let lit_blk_extra = builtin.truncate[u32](builtin.bitcast[u64](pool.extra_u32.len()))
    for k in 0..6 {{ let _ = pool.push_extra(builtin.truncate[u32](builtin.bitcast[u64](k)))? }}
    pool.blocks.push(CbpirBlock {{ insts_start: lit_blk_extra, insts_len: 6, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 }})
    pool.pods.push(CbpirPod {{ fn_id: 0, blocks_start: 0, blocks_len: 1, insts_start: 0, insts_len: 6, spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0 }})
    pool.funcs.push(CbpirFuncDecl {{ name_sym: lit_sym, link_sym: lit_link, export_sym: CBPIR_NONE, ret_type: arr_tid, params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE, flags: 0, pod_index: 0, effect_mask: 0 }})

    // Pod 1: REP getter with leading CBPIR_XTAG_TYPE pair.
    let rep_extra = builtin.truncate[u32](builtin.bitcast[u64](pool.extra_u32.len()))
    let _ = pool.push_extra(CBPIR_XTAG_TYPE)?
    let _ = pool.push_extra(arr_tid)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(0)?

    let rep_inst_start = builtin.truncate[u32](builtin.bitcast[u64](pool.insts.len()))
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: i32_tid, op0: 5, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_ARRAY_REPEAT, flags: 0, result_id: 1, type_id: arr_tid, op0: rep_extra, op1: 4, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    pool.insts.push(CbpirInst {{ opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: arr_tid, op0: 1, op1: CBPIR_NONE, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE }})
    let rep_blk_extra = builtin.truncate[u32](builtin.bitcast[u64](pool.extra_u32.len()))
    for k in 0..3 {{ let _ = pool.push_extra(builtin.truncate[u32](builtin.bitcast[u64](k)))? }}
    pool.blocks.push(CbpirBlock {{ insts_start: rep_blk_extra, insts_len: 3, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 }})
    pool.pods.push(CbpirPod {{ fn_id: 1, blocks_start: 1, blocks_len: 1, insts_start: rep_inst_start, insts_len: 3, spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0 }})
    pool.funcs.push(CbpirFuncDecl {{ name_sym: rep_sym, link_sym: rep_link, export_sym: CBPIR_NONE, ret_type: arr_tid, params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE, flags: 0, pod_index: 1, effect_mask: 0 }})

    // Serialize with CBPIR_MOD_HAS_BLAKE3 enabled.
    let raw = pool.serialize(CBPIR_MOD_HAS_BLAKE3, pkg_sym, CBPIR_NONE, true)?
    defer raw.drop()
    let raw_addr = builtin.lossy_to[i64](builtin.addr(raw.as_mut_ptr()))
    let promoted = cbpir_promote_const_sret_blob(raw_addr, raw.len(), 64)?
    let Some(out) = promoted else {{ return Err("expected promotion") }}
    defer out.drop()

    // Rewritten blob must pass cbpir_validate_view (including BLAKE3).
    let _ = cbpir_validate_view(out)?

    let out_addr = builtin.lossy_to[i64](builtin.addr(out.as_mut_ptr()))
    let mut copy: [4096]u8 = [0; 4096]
    let n = out.len()
    if n > 4096 {{ return Err("blob too large") }}
    for i in 0..n {{
        copy[i] = unsafe {{ ptr_load[u8](out_addr, i) }}
    }}
    let _ = write_bytes("{out_blob}", copy[0..n]) catch {{ return Err("write failed") }}
    return Ok(void)
}}

fn main() -> void {{
    match run_probe() {{
        Ok(_) => {{ println("PROMOTED_OK") }}
        Err(msg) => {{ fail(msg) }}
    }}
}}
""", encoding="utf-8")
            env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"), KOVA_NO_CACHE="1")
            prog = td / "const_sret_probe"
            res = subprocess.run(
                [str(kova_bin), "build", str(harness), "--backend=llvm", "--obs=off", "-o", str(prog)],
                cwd=ROOT, env=env, text=True, capture_output=True, timeout=180,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            run_res = subprocess.run([str(prog)], env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("PROMOTED_OK", run_res.stdout)

            # Lower the promoted CBPIR blob through libkova_llvm_bridge.dylib and verify LLVM IR.
            blob = out_blob.read_bytes()
            class BridgeTarget(ctypes.Structure):
                _fields_ = [("kind", ctypes.c_uint32), ("triple", ctypes.c_char_p)]
            class BridgeCguOptions(ctypes.Structure):
                _fields_ = [("target", BridgeTarget), ("codegen_opt_level", ctypes.c_uint32),
                            ("position_independent", ctypes.c_uint32), ("split_dwarf_name", ctypes.c_char_p)]
            class BridgePirOptions(ctypes.Structure):
                _fields_ = [("opt_level", ctypes.c_uint32), ("flags", ctypes.c_uint32),
                            ("sanitizer", ctypes.c_uint32), ("shard_fn_count", ctypes.c_uint32),
                            ("shard_fn_ids", ctypes.POINTER(ctypes.c_uint32)), ("module_name", ctypes.c_char_p)]
            class CguAnalysisV1(ctypes.Structure):
                _fields_ = [("version", ctypes.c_uint32), ("fn_count", ctypes.c_uint32),
                            ("edge_count", ctypes.c_uint32), ("sym_count", ctypes.c_uint32),
                            ("blob_addr", ctypes.c_size_t), ("blob_len", ctypes.c_size_t),
                            ("flags", ctypes.POINTER(ctypes.c_uint32)),
                            ("symbol_fn", ctypes.POINTER(ctypes.c_uint32)),
                            ("sl_parent", ctypes.POINTER(ctypes.c_uint32)),
                            ("edge_offsets", ctypes.POINTER(ctypes.c_uint32)),
                            ("edge_targets", ctypes.POINTER(ctypes.c_uint32)),
                            ("edge_kinds", ctypes.POINTER(ctypes.c_uint8))]
            lib = ctypes.CDLL(str(bridge_lib))
            lib.kova_llvm_bridge_cgu_create.argtypes = [ctypes.POINTER(BridgeCguOptions), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(BridgeError)]
            lib.kova_llvm_bridge_cgu_create.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_lower_pir_analyzed.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(BridgePirOptions), ctypes.POINTER(CguAnalysisV1), ctypes.POINTER(BridgeError)]
            lib.kova_llvm_bridge_cgu_lower_pir_analyzed.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_emit_ir.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(BridgeError)]
            lib.kova_llvm_bridge_cgu_emit_ir.restype = ctypes.c_int32
            lib.kova_llvm_bridge_cgu_destroy.argtypes = [ctypes.c_void_p]

            err = BridgeError()
            opts = BridgeCguOptions(BridgeTarget(1, None), 0, 1, None)
            cgu = ctypes.c_void_p()
            self.assertEqual(lib.kova_llvm_bridge_cgu_create(ctypes.byref(opts), ctypes.byref(cgu), ctypes.byref(err)), 0, err.message)
            try:
                import struct
                # Read exact sym_count from CBPIR section dir entry 2 (SYMTAB, kind=2).
                dir_off = struct.unpack_from("<Q", blob, 16)[0]
                sec_cnt = struct.unpack_from("<I", blob, 24)[0]
                sym_cnt = 0
                for si in range(sec_cnt):
                    kind, _stride, _off, cnt = struct.unpack_from("<IIQQ", blob, dir_off + si * 24)
                    if kind == 2:
                        sym_cnt = cnt
                aligned = (ctypes.c_uint64 * ((len(blob) + 7) // 8))()
                ctypes.memmove(aligned, blob, len(blob))
                blob_addr = ctypes.addressof(aligned)
                flags = (ctypes.c_uint32 * 2)(0, 0)
                sym_fn = (ctypes.c_uint32 * sym_cnt)(*([0xFFFFFFFF] * sym_cnt)) if sym_cnt else None
                sl_parent = (ctypes.c_uint32 * 2)(0xFFFFFFFF, 0xFFFFFFFF)
                edge_offsets = (ctypes.c_uint32 * 3)(0, 0, 0)
                an = CguAnalysisV1(1, 2, 0, sym_cnt, blob_addr, len(blob), flags, sym_fn, sl_parent, edge_offsets, None, None)
                pir_opts = BridgePirOptions(0, 0, 0, 0, None, b"u1_const_sret")
                rc = lib.kova_llvm_bridge_cgu_lower_pir_analyzed(cgu, ctypes.c_void_p(blob_addr), len(blob), ctypes.byref(pir_opts), ctypes.byref(an), ctypes.byref(err))
                self.assertEqual(rc, 0, err.message)
                ll_path = td / "out.ll"
                rc = lib.kova_llvm_bridge_cgu_emit_ir(cgu, str(ll_path).encode(), ctypes.byref(err))
                self.assertEqual(rc, 0, err.message)
                ll = ll_path.read_text(encoding="utf-8")
                self.assertIn("internal unnamed_addr constant [4 x i32] [i32 10, i32 20, i32 30, i32 40]", ll)
                self.assertIn("internal unnamed_addr constant [4 x i32] [i32 7, i32 7, i32 7, i32 7]", ll)
                self.assertIn("@.kova.rodata.kova_fn_probe____kova_const_LIT", ll)
                self.assertIn("@.kova.rodata.kova_fn_probe____kova_const_REP", ll)
            finally:
                lib.kova_llvm_bridge_cgu_destroy(cgu)


if __name__ == "__main__":
    unittest.main()
