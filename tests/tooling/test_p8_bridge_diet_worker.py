#!/usr/bin/env python3
"""Track P8 verification suite: A01a + A01b + A01c + G01 (with R1 hardening)."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = ROOT / "compiler" / "backend" / "llvm" / "bridge"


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


def minimal_cbpir_blob() -> bytes:
    dirs = []
    off = 64 + 14 * 24
    strides = (1, 16, 32, 16, 16, 32, 48, 48, 24, 32, 4, 16, 8, 8)
    for i, stride in enumerate(strides):
        dirs.append(struct.pack("<IIQQ", i + 1, stride, off, 0))
    hdr = struct.pack(
        "<IHHQQIIII24s",
        0x52504243, 1, 64, off, 64, 14, 0, 0xFFFFFFFF, 0xFFFFFFFF, b"\x00" * 24,
    )
    return hdr + b"".join(dirs)


class P8BridgeDietAndWorkerTests(unittest.TestCase):
    def test_cpp_loc_below_14900(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/check_cpp_loc_guard.py"),
             "--enforce", "--limit", "14900"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertLessEqual(report["cpp_loc"], 14900)

    def test_a01a_cpp_analysis_removed_and_null_rejected(self) -> None:
        pir_lower = (BRIDGE_DIR / "pir_lower.cpp").read_text(encoding="utf-8")
        self.assertNotIn("OwnedCguAnalysis", pir_lower)
        self.assertNotIn("build_cgu_analysis(", pir_lower)
        self.assertIn("validate_cgu_analysis(", pir_lower)
        self.assertIn("missing required Kova CguAnalysisV1", pir_lower)

        if BRIDGE_DYLIB is None:
            self.skipTest("set KOVA_LLVM_BRIDGE_PATH to run dynamic bridge test")
        lib = ctypes.CDLL(str(BRIDGE_DYLIB))
        lib.kova_llvm_bridge_cgu_create.argtypes = [ctypes.POINTER(BridgeCguOptions), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(BridgeError)]
        lib.kova_llvm_bridge_cgu_create.restype = ctypes.c_int32
        lib.kova_llvm_bridge_cgu_lower_pir.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(BridgePirOptions), ctypes.POINTER(BridgeError)]
        lib.kova_llvm_bridge_cgu_lower_pir.restype = ctypes.c_int32
        lib.kova_llvm_bridge_cgu_destroy.argtypes = [ctypes.c_void_p]

        err = BridgeError()
        opts = BridgeCguOptions(BridgeTarget(1, None), 0, 1, None)
        cgu = ctypes.c_void_p()
        self.assertEqual(lib.kova_llvm_bridge_cgu_create(ctypes.byref(opts), ctypes.byref(cgu), ctypes.byref(err)), 0)
        try:
            blob = minimal_cbpir_blob()
            aligned = (ctypes.c_uint64 * ((len(blob) + 7) // 8))()
            ctypes.memmove(aligned, blob, len(blob))
            pir_opts = BridgePirOptions(0, 0, 0, 0, None, b"p8_null_an")
            rc = lib.kova_llvm_bridge_cgu_lower_pir(cgu, ctypes.cast(aligned, ctypes.c_void_p), len(blob), ctypes.byref(pir_opts), ctypes.byref(err))
            self.assertEqual(rc, 1)
            self.assertIn(b"missing required Kova CguAnalysisV1", err.message)
        finally:
            lib.kova_llvm_bridge_cgu_destroy(cgu)

    def test_a01b_c_abi_classifier_removed_from_cpp(self) -> None:
        rt_cpp = (BRIDGE_DIR / "pir_lower_rt.cpp").read_text(encoding="utf-8")
        for removed in (
            "PirLowerer::collect_c_abi_leaves(",
            "PirLowerer::classify_c_abi(",
            "PirLowerer::c_abi_family(",
            "c_abi_unsupported_internal_type_name(",
            "validate_c_abi_type(",
        ):
            self.assertNotIn(removed, rt_cpp)
        self.assertIn("validate_c_abi_plan(", rt_cpp)
        self.assertIn("function signature mismatch", rt_cpp)
        self.assertIn("piece exceeds arg layout_size", rt_cpp)
        self.assertEqual(rt_cpp.count("PirLowerer::build_c_abi_fn_type("), 1)
        self.assertTrue((ROOT / "compiler/pir/c_abi_plan.kova").is_file())

    def test_a01c_g01_bridge_pure_inprocess_and_worker_clean(self) -> None:
        bridge_cpp = (BRIDGE_DIR / "llvm_bridge.cpp").read_text(encoding="utf-8")
        for removed in (
            "class WorkerFiles",
            "emit_in_worker(",
            "emit_worker_request(",
            "run_child_isolated(",
            "run_link_isolated(",
            "module.bc",
            "ExecuteAndWait",
            "std::string worker_executable(",
        ):
            self.assertNotIn(removed, bridge_cpp)
        # Object emission and linking must be 100% fork-free; only the
        # pre-existing ORC JIT runner (run_orc_jit_objects) still forks.
        jit_start = bridge_cpp.index("Status run_orc_jit_objects(")
        jit_end = bridge_cpp.index('extern "C" int32_t kova_llvm_bridge_worker_entry(')
        non_jit_cpp = bridge_cpp[:jit_start] + bridge_cpp[jit_end:]
        self.assertNotIn("::fork(", non_jit_cpp)
        self.assertEqual(bridge_cpp.count("::fork("), 1)
        worker_kova = (ROOT / "compiler/llvm_worker.kova").read_text(encoding="utf-8")
        self.assertIn("buf.runtime_handle()", worker_kova)
        self.assertNotIn("buf.as_mut_ptr())", worker_kova)
        self.assertIn("link-bridge-v1", worker_kova)

    @unittest.skipUnless(KOVA is not None and shutil.which("cc"), "requires KOVA_BIN and cc")
    def test_a01b_host_c_ffi_roundtrip_structs_hfa_sret(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p8-cabi-") as tmp:
            td = Path(tmp)
            c_src = td / "abi_helper.c"
            c_obj = td / "abi_helper.o"
            c_lib = td / "libabi_helper.a"
            c_src.write_text("""
#include <stdint.h>
typedef struct { float x, y; } F2;
typedef struct { double a, b, c, d; } D4;
typedef struct { int64_t a, b; } I16;
typedef struct { int64_t a, b, c, d, e; } Big40;
typedef struct { int32_t i; float f; } Mix;
typedef struct { uint8_t tag; uint32_t val; } Small;

F2 c_add_f2(F2 a, F2 b) { F2 r = {a.x + b.x, a.y + b.y}; return r; }
D4 c_sum_d4(D4 x) { D4 r = {x.a + 1.0, x.b + 2.0, x.c + 3.0, x.d + 4.0}; return r; }
I16 c_flip_i16(I16 v) { I16 r = {v.b, v.a}; return r; }
Big40 c_make_big40(int64_t base) {
    Big40 r = {base, base + 1, base + 2, base + 3, base + 4};
    return r;
}
int64_t c_sum_big40(Big40 b) { return b.a + b.b + b.c + b.d + b.e; }
int32_t c_mix_score(Mix m) { return m.i + (int32_t)m.f; }
uint32_t c_small_val(Small s) { return (uint32_t)s.tag * 100u + s.val; }
int8_t c_wrap_i8(int8_t x) { return (int8_t)(x + 5); }
uint16_t c_wrap_u16(uint16_t x) { return (uint16_t)(x + 1000u); }
double c_wrap_f64(double x) { return x * 2.0; }
""", encoding="utf-8")
            subprocess.run(["cc", "-c", "-O2", str(c_src), "-o", str(c_obj)], check=True)
            subprocess.run(["ar", "rcs", str(c_lib), str(c_obj)], check=True)
            k_src = td / "main.kova"
            k_bin = td / "app"
            k_src.write_text("""
@repr(.c)
struct F2 { x: f32, y: f32 }
@repr(.c)
struct D4 { a: f64, b: f64, c: f64, d: f64 }
@repr(.c)
struct I16 { a: i64, b: i64 }
@repr(.c)
struct Big40 { a: i64, b: i64, c: i64, d: i64, e: i64 }
@repr(.c)
struct Mix { i: i32, f: f32 }
@repr(.c)
struct Small { tag: u8, val: u32 }
@repr(.transparent)
struct WrapI8 { v: i8 }
@repr(.transparent)
struct WrapU16 { v: u16 }
@repr(.transparent)
struct WrapF64 { v: f64 }

extern "C" fn c_add_f2(a: F2, b: F2) -> F2
extern "C" fn c_sum_d4(x: D4) -> D4
extern "C" fn c_flip_i16(v: I16) -> I16
extern "C" fn c_make_big40(base: i64) -> Big40
extern "C" fn c_sum_big40(b: Big40) -> i64
extern "C" fn c_mix_score(m: Mix) -> i32
extern "C" fn c_small_val(s: Small) -> u32
extern "C" fn c_wrap_i8(x: WrapI8) -> WrapI8
extern "C" fn c_wrap_u16(x: WrapU16) -> WrapU16
extern "C" fn c_wrap_f64(x: WrapF64) -> WrapF64

fn main() -> i64 {
    let f2 = unsafe { c_add_f2(F2 { x: 1.5, y: 2.5 }, F2 { x: 2.5, y: 3.5 }) }
    if f2.x != 4.0 || f2.y != 6.0 { return 1 }
    let d4 = unsafe { c_sum_d4(D4 { a: 1.0, b: 2.0, c: 3.0, d: 4.0 }) }
    if d4.a != 2.0 || d4.b != 4.0 || d4.c != 6.0 || d4.d != 8.0 { return 2 }
    let i16 = unsafe { c_flip_i16(I16 { a: 11, b: 22 }) }
    if i16.a != 22 || i16.b != 11 { return 3 }
    let big = unsafe { c_make_big40(10) }
    if unsafe { c_sum_big40(big) } != 60 { return 4 }
    if unsafe { c_mix_score(Mix { i: 40, f: 2.0 }) } != 42 { return 5 }
    if unsafe { c_small_val(Small { tag: 3, val: 7 }) } != 307 { return 6 }
    let wi8 = unsafe { c_wrap_i8(WrapI8 { v: -2 }) }
    if wi8.v != 3 { return 7 }
    let wu16 = unsafe { c_wrap_u16(WrapU16 { v: 23 }) }
    if wu16.v != 1023 { return 8 }
    let wf64 = unsafe { c_wrap_f64(WrapF64 { v: 21.0 }) }
    if wf64.v != 42.0 { return 9 }
    return 42
}
""", encoding="utf-8")
            env = dict(os.environ, KOVA_NO_CACHE="1")
            b = subprocess.run(
                [str(KOVA), "build", str(k_src), "-O2", "-o", str(k_bin), f"--link-lib={c_lib}"],
                cwd=td, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(b.returncode, 0, b.stdout + b.stderr)
            r = subprocess.run([str(k_bin)], cwd=td, capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 42, f"unexpected rc={r.returncode} stderr={r.stderr}")

    @unittest.skipUnless(KOVA is not None, "requires KOVA_BIN")
    def test_a01b_differential_ir_transparent_scalars_all_targets(self) -> None:
        src = """
@repr(.c)
struct Hfa2 { x: f32, y: f32 }
@repr(.c)
struct Big24 { a: i64, b: i64, c: i64 }
@repr(.transparent)
struct WrapI8 { v: i8 }
@repr(.transparent)
struct WrapU16 { v: u16 }
@repr(.transparent)
struct WrapF64 { v: f64 }
extern "C" fn take_hfa(h: Hfa2) -> Hfa2
extern "C" fn take_big(b: Big24) -> Big24
extern "C" fn take_wi8(w: WrapI8) -> WrapI8
extern "C" fn take_wu16(w: WrapU16) -> WrapU16
extern "C" fn take_wf64(w: WrapF64) -> WrapF64
extern "C" fn take_bool(b: bool) -> u8
fn main() -> i64 {
    let h = unsafe { take_hfa(Hfa2 { x: 1.0, y: 2.0 }) }
    let b = unsafe { take_big(Big24 { a: 1, b: 2, c: 3 }) }
    let wi = unsafe { take_wi8(WrapI8 { v: 1 }) }
    let wu = unsafe { take_wu16(WrapU16 { v: 2 }) }
    let wf = unsafe { take_wf64(WrapF64 { v: 1.5 }) }
    let u = unsafe { take_bool(true) }
    if h.x == 1.0 && b.a == 1 && wi.v == 1 && wu.v == 2 && wf.v == 1.5 && u == 1 { return 0 }
    return 1
}
"""
        expectations = [
            ("x86_64-unknown-linux-gnu", [
                "declare signext i8 @take_wi8(i8 signext)",
                "declare zeroext i16 @take_wu16(i16 zeroext)",
                "declare double @take_wf64(double)",
                "<2 x float>", "sret(", "byval(", "zeroext",
            ]),
            ("aarch64-apple-darwin", [
                "declare signext i8 @take_wi8(i8 signext)",
                "declare zeroext i16 @take_wu16(i16 zeroext)",
                "declare double @take_wf64(double)",
                "[2 x float]", "sret(", "zeroext",
            ]),
            ("aarch64-unknown-linux-gnu", [
                "declare i8 @take_wi8(i8)",
                "declare i16 @take_wu16(i16)",
                "declare double @take_wf64(double)",
                "[2 x float]", "sret(",
            ]),
            ("x86_64-pc-windows-msvc", [
                "declare i8 @take_wi8(i8)",
                "declare i16 @take_wu16(i16)",
                "declare double @take_wf64(double)",
                "sret(", "zeroext",
            ]),
            ("wasm32-unknown-unknown", [
                "declare signext i8 @take_wi8(i8 signext)",
                "declare zeroext i16 @take_wu16(i16 zeroext)",
                "declare double @take_wf64(double)",
                "sret(", "byval(", "zeroext",
            ]),
        ]
        with tempfile.TemporaryDirectory(prefix="p8-targets-") as tmp:
            td = Path(tmp)
            k_src = td / "abi.kova"
            k_src.write_text(src, encoding="utf-8")
            for triple, needles in expectations:
                out_ll = td / f"{triple}.ll"
                p = subprocess.run(
                    [str(KOVA), "check", "--emit-llvm", f"--target={triple}", str(k_src), "-o", str(out_ll)],
                    cwd=td, env=dict(os.environ, KOVA_NO_CACHE="1"),
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(p.returncode, 0, f"{triple}: {p.stdout}\n{p.stderr}")
                ir = out_ll.read_text(encoding="utf-8") if out_ll.is_file() else p.stdout
                for needle in needles:
                    self.assertIn(needle, ir, f"{triple}: missing {needle!r} in IR")
                self.assertNotIn("%struct.WrapI8", ir.split("@take_wi8")[1].splitlines()[0])
                self.assertNotIn("%struct.WrapU16", ir.split("@take_wu16")[1].splitlines()[0])
                self.assertNotIn("%struct.WrapF64", ir.split("@take_wf64")[1].splitlines()[0])

    @unittest.skipUnless(KOVA is not None, "requires KOVA_BIN")
    def test_g01_worker_zero_bitcode_recycling_stderr_and_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p8-worker-") as tmp:
            td = Path(tmp)
            tmp_sub = td / "tmp"
            tmp_sub.mkdir()
            src = td / "multi.kova"
            funcs = "\n".join(f"fn f{i}(x: i64) -> i64 {{ return x + {i} }}" for i in range(12))
            calls = " + ".join(f"f{i}(1)" for i in range(12))
            src.write_text(f"{funcs}\nfn main() -> i64 {{ return {calls} }}\n", encoding="utf-8")
            expected = sum(1 + i for i in range(12))

            # 1. Default isolated Stage-1 worker (both emit and link!) with bounded recycling
            out1 = td / "app_worker"
            env1 = dict(os.environ, TMPDIR=str(tmp_sub), KOVA_NO_CACHE="1",
                        KOVA_CGU_COUNT="4", KOVA_LLVM_WORKER_MAX_TASKS="2")
            p1 = subprocess.run([str(KOVA), "build", str(src), "-O2", "-o", str(out1)],
                                cwd=td, env=env1, capture_output=True, text=True, timeout=120)
            self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
            self.assertEqual(subprocess.run([str(out1)], timeout=30).returncode, expected)
            self.assertEqual(list(tmp_sub.rglob("*.bc")), [])

            # 2. In-process direct emit+link fallback produces identical result
            out2 = td / "app_inproc"
            env2 = dict(os.environ, TMPDIR=str(tmp_sub), KOVA_NO_CACHE="1",
                        KOVA_CGU_COUNT="4", KOVA_LLVM_INPROCESS="1")
            p2 = subprocess.run([str(KOVA), "build", str(src), "-O2", "-o", str(out2)],
                                cwd=td, env=env2, capture_output=True, text=True, timeout=120)
            self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
            self.assertEqual(subprocess.run([str(out2)], timeout=30).returncode, expected)

            # 3. Missing worker request contract (exit 69)
            w_miss = subprocess.run([str(KOVA), "__internal_llvm_worker", str(td / "no-such-req")],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(w_miss.returncode, 69, w_miss.stderr)
            self.assertIn("cannot read LLVM worker request", w_miss.stderr)

            # 4. Direct 13-field Stage-1 cbpir-emit-v1 worker protocol: recycling + zero *.bc + option flags
            cbpir_path = td / "multi.cbpir"
            p_cbpir = subprocess.run(
                [str(KOVA), "build", str(src), "--emit-cbpir", str(cbpir_path), "-o", str(td / "multi_tmp")],
                cwd=td, env=dict(os.environ, KOVA_NO_CACHE="1"),
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(p_cbpir.returncode, 0, p_cbpir.stdout + p_cbpir.stderr)
            blob = cbpir_path.read_bytes()
            dirs = [struct.unpack_from("<IIQQ", blob, 64 + i * 24) for i in range(14)]
            fc = int(dirs[6][3])
            half = max(1, fc // 2)
            obj0, obj1, prog, req = td / "s0.o", td / "s1.o", td / "progress", td / "cbpir_req"
            req_lines = [
                "cbpir-emit-v1", str(cbpir_path), "arm64-apple-darwin", "", "2", "1", "0", "0", "1",
                "1", str(4 * 1024 * 1024 * 1024), str(prog), "0", "2",
                # shard 0 (13-field header: opt_flags=1 for strip_diagnostics)
                str(obj0), "", "", "1", "0", "1", "", "0/2", "", "0", "0", "0",
                str(half), *[str(i) for i in range(half)],
                # shard 1
                str(obj1), "", "", "0", "0", "0", "", "1/2", "", "1", "0", "0",
                str(fc - half), *[str(i) for i in range(half, fc)],
            ]
            req.write_text("\n".join(req_lines) + "\n", encoding="utf-8")
            w1 = subprocess.run([str(KOVA), "__internal_llvm_worker", str(req)],
                                cwd=td, env=dict(os.environ, TMPDIR=str(tmp_sub)),
                                capture_output=True, text=True, timeout=120)
            self.assertEqual(w1.returncode, 0, w1.stdout + w1.stderr)
            self.assertEqual(prog.read_text(encoding="utf-8").strip().splitlines(), ["0"])
            self.assertTrue(obj0.is_file() and obj0.stat().st_size > 0)
            self.assertFalse(obj1.exists())
            req_lines[12] = "1"
            req.write_text("\n".join(req_lines) + "\n", encoding="utf-8")
            w2 = subprocess.run([str(KOVA), "__internal_llvm_worker", str(req)],
                                cwd=td, env=dict(os.environ, TMPDIR=str(tmp_sub)),
                                capture_output=True, text=True, timeout=120)
            self.assertEqual(w2.returncode, 0, w2.stdout + w2.stderr)
            self.assertEqual(prog.read_text(encoding="utf-8").strip().splitlines(), ["0", "1"])
            self.assertTrue(obj1.is_file() and obj1.stat().st_size > 0)
            self.assertEqual(list(tmp_sub.rglob("*.bc")), [])

            # 5. P0 #4: Real worker stderr is captured and surfaced through lw_capture_stderr
            bad_worker = td / "failing_worker"
            bad_worker.write_text(
                f"#!{sys.executable}\nimport sys\nsys.stderr.write('P8_CAPTURED_STDERR_MARKER\\n')\nsys.exit(77)\n",
                encoding="utf-8",
            )
            bad_worker.chmod(0o755)
            p_fail = subprocess.run(
                [str(KOVA), "build", str(src), "-O2", "-o", str(td / "app_fail")],
                cwd=td,
                env=dict(os.environ, KOVA_NO_CACHE="1", KOVA_LLVM_BRIDGE_WORKER_EXE=str(bad_worker)),
                capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(p_fail.returncode, 0)
            self.assertIn("P8_CAPTURED_STDERR_MARKER", p_fail.stdout + p_fail.stderr)

            # 6. P1 #8: Worker vs in-process parity for strip_diagnostics, export_only, wasm_debug
            for name, flags in (
                ("strip_diagnostics", ["--emit-obj", "--strip-diagnostics"]),
                ("export_only", ["--emit-obj", "--export-only"]),
                ("wasm_debug", ["--target=wasm32-unknown-unknown", "--emit-obj", "--wasm-debug"]),
            ):
                with self.subTest(option=name):
                    o_w = td / f"{name}_w.o"
                    o_i = td / f"{name}_i.o"
                    ew = dict(os.environ, KOVA_NO_CACHE="1")
                    ei = dict(os.environ, KOVA_NO_CACHE="1", KOVA_LLVM_INPROCESS="1")
                    rw = subprocess.run([str(KOVA), "build", str(src), "-O2", *flags, "-o", str(o_w)],
                                        cwd=td, env=ew, capture_output=True, text=True, timeout=120)
                    ri = subprocess.run([str(KOVA), "build", str(src), "-O2", *flags, "-o", str(o_i)],
                                        cwd=td, env=ei, capture_output=True, text=True, timeout=120)
                    self.assertEqual(rw.returncode, 0, rw.stdout + rw.stderr)
                    self.assertEqual(ri.returncode, 0, ri.stdout + ri.stderr)
                    self.assertEqual(o_w.read_bytes(), o_i.read_bytes(), f"{name}: worker vs inproc object mismatch")


if __name__ == "__main__":
    unittest.main()
