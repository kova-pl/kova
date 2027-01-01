#!/usr/bin/env python3
"""Wave 9A Track U1 targeted tests: C1 cleanup, C2 optional kova_llvm_jit split,
C3 Kova-side cbpir_const_sret promotion, and cpp-loc-guard CI removal.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
