"""Regression tests for LLVM FFI, multi-shard TLS, and Trap ABI boundaries.

Covers:
1. Mutable borrow (`mut self`) parameters returning pointers, slices, or integer
   addresses must not carry `captures(none)` at -O2 / -O3.
2. Explicit and synthesized TLS cells preserve `internal` linkage and
   `@llvm.threadlocal.address` in single-module mode, and use a single shard
   owner (hidden definition in owner shard, hidden external declaration in
   non-owner shards) in multi-shard builds, preserving multi-thread isolation.
3. `FN_ADDR` / coercion to `extern "C" fn` returns the C ABI export wrapper for
   `@export` functions and a C ABI conversion thunk for non-`@export` functions
   and captureless closures, while `@export` used as a Kova closure keeps Kova
   ABI and normal `isolate` recovery.
4. C ABI indirect calls (`extern "C" fn(...)`) use `build_c_abi_fn_type` and are
   skipped by `rewrite_large_aggregates`, preserving C ABI for >64B aggregates.
5. Export wrappers establish a runtime FFI trap boundary
   (`kova_rt_ffi_trap_enter` / `kova_rt_ffi_trap_exit`) isolating
   `isolation_top`, `err_top`, and the cleanup stack floor so traps inside C
   callbacks cannot unwind across C stack frames or run outer Kova `defer`
   cleanups, while normal Kova-to-Kova `isolate` and inner callback `isolate`
   still recover cleanly.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""


def _resolve_kova_bin() -> Path:
    for key in ("KOVA_BIN", "KOVA_CORE_BIN"):
        val = os.environ.get(key, "")
        if val and Path(val).is_file():
            return Path(val).resolve()
    for cand in (
        ROOT / "build" / "local-dev" / f"kova{EXE}",
        ROOT / "build" / "local-dev" / "self-hosted-bin" / f"kova{EXE}",
        ROOT / "build" / f"kova{EXE}",
        ROOT / "build" / f"kova-stage3{EXE}",
    ):
        if cand.is_file():
            return cand.resolve()
    raise RuntimeError("kova compiler binary not found; set KOVA_BIN")


def _resolve_c_compiler() -> str | None:
    for cand in (
        os.environ.get("CC", ""),
        os.environ.get("KOVA_TEST_CLANG", ""),
        "clang",
        "cc",
        "gcc",
    ):
        if not cand:
            continue
        if Path(cand).is_file():
            return cand
        found = shutil.which(cand)
        if found:
            return found
    return None


def _resolve_tool(cc: str | None, *names: str) -> str | None:
    cc_dir = Path(cc).resolve().parent if cc and Path(cc).is_file() else None
    for name in names:
        if cc_dir:
            sib = cc_dir / f"{name}{EXE}"
            if sib.is_file():
                return str(sib)
        found = shutil.which(name)
        if found:
            return found
    return None


def _build_env(work: Path, kova_bin: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("KOVA_")
        or k in ("KOVA_BACKEND_RSP", "KOVA_STATIC_TOOLCHAIN_SYSROOT")
    }
    cas_root = env.get("KOVA_TEST_CAS_DIR", str(work / "cas_disabled" / "sub"))
    env.update(
        KOVA_SOURCE_ROOT=str(ROOT),
        KOVA_INSTALLED_ROOT=str(ROOT),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_GLOBAL_CACHE_DIR=cas_root,
        KOVA_LOCAL_CACHE_DIR=str(work / "local_cache"),
        KOVA_NO_CACHE="1",
    )
    rsp = kova_bin.with_name("kova_backend_libs.rsp")
    if rsp.is_file():
        env.setdefault("KOVA_BACKEND_RSP", str(rsp))
    rt_lib = kova_bin.with_name("libkova_rt.a")
    if rt_lib.is_file():
        env.setdefault("KOVA_RT_LIB", str(rt_lib))
    env.update(extra)
    return env


def _compile_c_obj(cc: str, c_src: Path, obj_out: Path, opt: str = "-O2") -> None:
    cmd = [cc, opt, "-c", str(c_src), "-o", str(obj_out)]
    sysroot = os.environ.get("KOVA_STATIC_TOOLCHAIN_SYSROOT", "")
    if sysroot and Path(sysroot).is_dir():
        musl_root = Path(sysroot).parent
        if (musl_root / "include").is_dir() and "clang" in Path(cc).name:
            cmd = [
                cc,
                "--target=x86_64-unknown-linux-musl",
                f"--sysroot={musl_root}",
                opt,
                "-c",
                str(c_src),
                "-o",
                str(obj_out),
            ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise AssertionError(f"C compile failed:\n{res.stdout}\n{res.stderr}")


class LlvmFfiAndTlsAbiBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = _resolve_kova_bin()
        cls.cc = _resolve_c_compiler()

    def _run_kova(
        self, args: list[str], cwd: Path, env: dict[str, str], check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [str(self.kova), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if check and res.returncode != 0:
            raise AssertionError(
                f"kova {' '.join(args)} failed ({res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        return res

    def test_mut_self_return_escape_no_captures_none_O2_O3(self) -> None:
        """mut self returning pointer, slice, or integer address must not carry captures(none)."""
        src_code = """\
package mut_self_escape

pub struct BoxedVal {
    pub vals: [2]i64,
}

impl BoxedVal {
    @inline(never)
    pub fn as_mut_ptr(mut self) -> *mut i64 {
        return unsafe { builtin.ptr_cast[*mut i64](&self.vals[0]) }
    }

    @inline(never)
    pub fn as_addr(mut self) -> i64 {
        return unsafe { builtin.lossy_to[i64](builtin.addr(&self.vals[0])) }
    }

    @inline(never)
    pub fn as_slice(mut self) -> []i64 {
        return self.vals[..]
    }
}

@inline(never)
fn write_via_ptr(p: *mut i64, v: i64) {
    unsafe { *p = v }
}

@inline(never)
fn write_via_addr(addr: i64, v: i64) {
    unsafe { ptr_store[i64](addr, 0, v) }
}

fn main() {
    let mut b1 = BoxedVal { vals: [10, 20] }
    let p = b1.as_mut_ptr()
    b1.vals[0] = 11
    write_via_ptr(p, 99)
    assert_eq(b1.vals[0], 99)

    let mut b2 = BoxedVal { vals: [30, 40] }
    let addr = b2.as_addr()
    b2.vals[0] = 31
    write_via_addr(addr, 123)
    assert_eq(b2.vals[0], 123)

    let mut b3 = BoxedVal { vals: [50, 60] }
    let p3 = b3.as_mut_ptr()
    let s = b3.as_slice()
    write_via_ptr(p3, 246)
    assert_eq(s[0], 246)
    assert_eq(s[1], 60)
    println("mut_self_escape_ok")
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-ffi-mutself-") as tmp:
            work = Path(tmp).resolve()
            src = work / "mut_self_escape.kova"
            src.write_text(src_code, encoding="utf-8")
            env = _build_env(work, self.kova)

            ir = self._run_kova(
                ["check", str(src), "--emit-llvm", "--opt=0"],
                work,
                env,
            ).stdout
            for fn_substr in ("as_mut_ptr", "as_addr", "as_slice"):
                matches = [
                    ln for ln in ir.splitlines()
                    if ln.startswith("define ") and fn_substr in ln
                ]
                self.assertTrue(matches, f"missing IR definition for {fn_substr}")
                for decl in matches:
                    self.assertNotIn("captures(none)", decl, f"mut self must not have captures(none): {decl}")

            for opt in ("2", "3"):
                out_bin = work / f"mut_self_O{opt}{EXE}"
                self._run_kova(
                    ["build", str(src), f"--opt={opt}", "--verify-llvm", "-o", str(out_bin)],
                    work,
                    env,
                )
                run_res = subprocess.run([str(out_bin)], cwd=work, capture_output=True, text=True, timeout=30)
                self.assertEqual(run_res.returncode, 0, f"-O{opt} failed: {run_res.stdout}\n{run_res.stderr}")
                self.assertIn("mut_self_escape_ok", run_res.stdout)

    def test_multi_shard_tls_single_object_and_visibility(self) -> None:
        """Multi-shard (>=4 CGUs, >=48 fns) TLS cells share one hidden owner and stay thread-isolated."""
        c_pthread_helper = """\
#include <pthread.h>
#include <stdint.h>

extern int64_t tls_worker_run(int64_t delta);

typedef struct {
    int64_t delta;
    int64_t out;
} WorkerArg;

static void* worker_entry(void* p) {
    WorkerArg* a = (WorkerArg*)p;
    a->out = tls_worker_run(a->delta);
    return NULL;
}

int64_t run_two_tls_threads(int64_t d1, int64_t d2) {
    WorkerArg a1 = { d1, 0 };
    WorkerArg a2 = { d2, 0 };
    pthread_t t1, t2;
    if (pthread_create(&t1, NULL, worker_entry, &a1) != 0) return -1;
    if (pthread_create(&t2, NULL, worker_entry, &a2) != 0) return -2;
    pthread_join(t1, NULL);
    pthread_join(t2, NULL);
    return a1.out * 100000 + a2.out;
}
"""
        shard_fns = []
        shard_calls = []
        for i in range(48):
            shard_fns.append(
                f"""\
@inline(never)
fn shard_step_{i}(delta: i64) -> i64 {{
    g_tls_counter = g_tls_counter + delta
    g_tls_dtor_cell = g_tls_dtor_cell + delta * 10
    g_tls_box.val = g_tls_box.val + delta
    return g_tls_counter
}}"""
            )
            shard_calls.append(f"    let _s{i} = shard_step_{i}(delta)")

        use_pthread = self.cc is not None and os.name != "nt"
        pthread_decl = 'extern "C" fn run_two_tls_threads(d1: i64, d2: i64) -> i64\n' if use_pthread else ""
        pthread_check = (
            """\
    let mt = unsafe { run_two_tls_threads(2, 3) }
    // Each thread starts at 0 and runs 48 shard steps:
    // d1=2 -> counter=96, dtor=960 -> 1056; d2=3 -> counter=144, dtor=1440 -> 1584
    assert_eq(mt, 1056 * 100000 + 1584)
    // Main thread's own TLS cells remain untouched by worker threads.
    assert_eq(g_tls_counter, 48)
    assert_eq(g_tls_dtor_cell, 480)
    assert_eq(g_tls_box.val, 48)
"""
            if use_pthread
            else ""
        )

        kova_src = (
            """\
package tls_shards

"""
            + pthread_decl
            + """\
struct TlsBox {
    val: i64,
}

@thread_local
let mut g_tls_counter: i64 = 0

@thread_local(dtor: cleanup_cell)
let mut g_tls_dtor_cell: i64 = 0

@thread_local
let mut g_tls_box: TlsBox = TlsBox { val: 0 }

fn cleanup_cell(_v: i64) {}

"""
            + "\n\n".join(shard_fns)
            + """

@export("tls_worker_run")
fn tls_worker_run(delta: i64) -> i64 {
"""
            + "\n".join(shard_calls)
            + """
    return g_tls_counter + g_tls_dtor_cell
}

fn main() {
    let main_sum = tls_worker_run(1)
    assert_eq(main_sum, 528)
    assert_eq(g_tls_counter, 48)
    assert_eq(g_tls_dtor_cell, 480)
    assert_eq(g_tls_box.val, 48)
"""
            + pthread_check
            + """\
    println("multi_shard_tls_ok")
}
"""
        )

        with tempfile.TemporaryDirectory(prefix="kova-ffi-tls-") as tmp:
            work = Path(tmp).resolve()
            proj = work / "proj"
            (proj / "src").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "tls_shards", version: "0.1.0", kova: "0.2.0", paths: ["src"], capabilities: [] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(kova_src, encoding="utf-8")

            link_args: list[str] = []
            if use_pthread:
                c_file = work / "tls_threads.c"
                c_obj = work / "tls_threads.o"
                c_file.write_text(c_pthread_helper, encoding="utf-8")
                _compile_c_obj(self.cc, c_file, c_obj, opt="-O2")
                link_args.append(f"--link-lib={c_obj}")

            for opt in ("0", "2", "3"):
                out_bin = work / f"tls_shards_O{opt}{EXE}"
                keep_obj = work / f"tls_shards_O{opt}.a"
                env = _build_env(work, self.kova, KOVA_CGU_COUNT="4", KOVA_CGU_WORKERS="2")
                self._run_kova(
                    [
                        "build",
                        str(proj),
                        f"--opt={opt}",
                        "--verify-llvm",
                        f"--keep-obj={keep_obj}",
                        *link_args,
                        "-o",
                        str(out_bin),
                    ],
                    proj,
                    env,
                )
                run_res = subprocess.run([str(out_bin)], cwd=proj, capture_output=True, text=True, timeout=30)
                self.assertEqual(run_res.returncode, 0, f"-O{opt} failed: {run_res.stdout}\n{run_res.stderr}")
                self.assertIn("multi_shard_tls_ok", run_res.stdout)

                if opt == "0":
                    ar_tool = _resolve_tool(self.cc, "llvm-ar", "ar")
                    nm_tool = _resolve_tool(self.cc, "llvm-nm", "nm")
                    if ar_tool and nm_tool and keep_obj.is_file():
                        members = [
                            m for m in subprocess.check_output([ar_tool, "t", str(keep_obj)], text=True).splitlines()
                            if m and not m.startswith("__.SYMDEF")
                        ]
                        self.assertGreaterEqual(len(members), 4, f"expected >=4 CGU shards, got {members}")
                        nm_lines = subprocess.check_output([nm_tool, "-A", str(keep_obj)], text=True).splitlines()
                        sym_pfx = "_" if sys.platform == "darwin" else ""
                        for raw_sym in (
                            "kova_fn_tls_shards_g_tls_counter.cell",
                            "kova_fn_tls_shards_g_tls_dtor_cell.cell",
                            "kova_fn_tls_shards_g_tls_box.cell",
                        ):
                            sym = f"{sym_pfx}{raw_sym}"
                            sym_lines = [ln for ln in nm_lines if ln.endswith(f" {sym}")]
                            defs = [
                                ln for ln in sym_lines
                                if any(f" {code} {sym}" in ln for code in ("B", "D", "S", "T", "s"))
                            ]
                            undefs = [ln for ln in sym_lines if f" U {sym}" in ln]
                            self.assertEqual(len(defs), 1, f"expected single owner def for {sym}: {sym_lines}")
                            self.assertGreaterEqual(len(undefs), 3, f"expected >=3 non-owner extern decls for {sym}: {sym_lines}")
                    readobj_tool = _resolve_tool(self.cc, "llvm-readobj")
                    if readobj_tool and keep_obj.is_file():
                        ro_out = subprocess.check_output([readobj_tool, "--symbols", str(keep_obj)], text=True)
                        if sys.platform == "darwin":
                            self.assertIn("PrivateExtern", ro_out)
                        else:
                            self.assertIn("STV_HIDDEN", ro_out)

            # Single-module check --emit-llvm must preserve internal TLS linkage and llvm.threadlocal.address.
            env = _build_env(work, self.kova)
            ir = self._run_kova(
                ["check", str(proj / "src" / "main.kova"), "--emit-llvm", "--opt=0"],
                proj,
                env,
            ).stdout
            self.assertRegex(ir, r"internal thread_local(?:\([^)]+\))? global i64 (?:0|zeroinitializer)")
            self.assertIn("@llvm.threadlocal.address.p0", ir)

    def test_c_callback_and_large_aggregate_indirect_call_O2_O3(self) -> None:
        """C ABI indirect calls, @export as Kova closure, and non-@export/captureless closure thunks."""
        if not self.cc:
            self.skipTest("C compiler not available")

        c_helper = """\
#include <stdint.h>

typedef struct {
    int64_t f0;
    int64_t f1;
    int64_t f2;
    int64_t f3;
    int64_t f4;
    int64_t f5;
    int64_t f6;
    int64_t f7;
    int64_t f8;
    int64_t f9;
} BigPayload;

typedef BigPayload (*big_cb_t)(BigPayload, int64_t);

BigPayload c_transform_big(BigPayload p, int64_t delta) {
    BigPayload out = p;
    out.f0 += delta;
    out.f4 += delta * 2;
    out.f9 += delta * 3;
    return out;
}

big_cb_t c_get_big_fn(void) {
    return c_transform_big;
}

BigPayload c_invoke_big_cb(big_cb_t cb, BigPayload p, int64_t delta) {
    return cb(p, delta);
}
"""
        kova_src = """\
package c_abi_indirect

pub struct BigPayload {
    pub f0: i64,
    pub f1: i64,
    pub f2: i64,
    pub f3: i64,
    pub f4: i64,
    pub f5: i64,
    pub f6: i64,
    pub f7: i64,
    pub f8: i64,
    pub f9: i64,
}

type BigCb = extern "C" fn(BigPayload, i64) -> BigPayload

extern "C" fn c_get_big_fn() -> BigCb
extern "C" fn c_invoke_big_cb(cb: BigCb, p: BigPayload, delta: i64) -> BigPayload

@export("kova_big_cb_export")
fn kova_big_cb(p: BigPayload, delta: i64) -> BigPayload {
    return BigPayload {
        f0: p.f0 + delta,
        f1: p.f1 + 1,
        f2: p.f2 + 2,
        f3: p.f3 + 3,
        f4: p.f4 + delta * 4,
        f5: p.f5 + 5,
        f6: p.f6 + 6,
        f7: p.f7 + 7,
        f8: p.f8 + 8,
        f9: p.f9 + delta * 5,
    }
}

@inline(never)
fn kova_non_export_big_cb(p: BigPayload, delta: i64) -> BigPayload {
    return BigPayload {
        f0: p.f0 + delta * 2,
        f1: p.f1,
        f2: p.f2,
        f3: p.f3,
        f4: p.f4 + delta * 3,
        f5: p.f5,
        f6: p.f6,
        f7: p.f7,
        f8: p.f8,
        f9: p.f9 + delta * 6,
    }
}

@inline(never)
fn apply_kova_closure(f: fn(BigPayload, i64) -> BigPayload, p: BigPayload, delta: i64) -> BigPayload {
    return f(p, delta)
}

fn make_payload() -> BigPayload {
    return BigPayload {
        f0: 10, f1: 20, f2: 30, f3: 40, f4: 50,
        f5: 60, f6: 70, f7: 80, f8: 90, f9: 100,
    }
}

fn main() {
    // 1. C ABI indirect call into a real C callee with an 80-byte aggregate.
    let c_fn: BigCb = unsafe { c_get_big_fn() }
    let r1 = unsafe { c_fn(make_payload(), 7) }
    assert_eq(r1.f0, 17)
    assert_eq(r1.f4, 64)
    assert_eq(r1.f9, 121)
    assert_eq(r1.f5, 60)

    // 2. Pass Kova @export function pointer to C; FN_ADDR must yield @kova_big_cb_export.
    let k_fn: BigCb = kova_big_cb
    let r2 = unsafe { c_invoke_big_cb(k_fn, make_payload(), 5) }
    assert_eq(r2.f0, 15)
    assert_eq(r2.f1, 21)
    assert_eq(r2.f4, 70)
    assert_eq(r2.f9, 125)

    // 3. Direct Kova-side indirect call through the C ABI function pointer to @export.
    let r3 = unsafe { k_fn(make_payload(), 3) }
    assert_eq(r3.f0, 13)
    assert_eq(r3.f4, 62)
    assert_eq(r3.f9, 115)

    // 4. @export function used as a normal Kova closure must stay on Kova ABI.
    let k_cl: fn(BigPayload, i64) -> BigPayload = kova_big_cb
    let r4 = apply_kova_closure(k_cl, make_payload(), 2)
    assert_eq(r4.f0, 12)
    assert_eq(r4.f4, 58)
    assert_eq(r4.f9, 110)

    // 5. Non-@export function converted to extern "C" fn uses a C ABI conversion thunk.
    let ne_fn: BigCb = kova_non_export_big_cb
    let r5 = unsafe { c_invoke_big_cb(ne_fn, make_payload(), 4) }
    assert_eq(r5.f0, 18)
    assert_eq(r5.f4, 62)
    assert_eq(r5.f9, 124)
    let r5b = unsafe { ne_fn(make_payload(), 2) }
    assert_eq(r5b.f0, 14)
    assert_eq(r5b.f4, 56)
    assert_eq(r5b.f9, 112)

    // 6. Captureless closure converted to extern "C" fn with >64B aggregate uses C ABI thunk.
    let lam_cb: BigCb = |p: BigPayload, delta: i64| -> BigPayload {
        return BigPayload {
            f0: p.f0 + delta * 10,
            f1: p.f1,
            f2: p.f2,
            f3: p.f3,
            f4: p.f4 + delta * 20,
            f5: p.f5,
            f6: p.f6,
            f7: p.f7,
            f8: p.f8,
            f9: p.f9 + delta * 30,
        }
    }
    let r6 = unsafe { c_invoke_big_cb(lam_cb, make_payload(), 2) }
    assert_eq(r6.f0, 30)
    assert_eq(r6.f4, 90)
    assert_eq(r6.f9, 160)
    let r6b = unsafe { lam_cb(make_payload(), 1) }
    assert_eq(r6b.f0, 20)
    assert_eq(r6b.f4, 70)
    assert_eq(r6b.f9, 130)

    println("c_abi_big_indirect_ok")
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-ffi-bigcb-") as tmp:
            work = Path(tmp).resolve()
            c_file = work / "helper.c"
            c_obj = work / "helper.o"
            k_file = work / "c_abi_indirect.kova"
            c_file.write_text(c_helper, encoding="utf-8")
            k_file.write_text(kova_src, encoding="utf-8")
            _compile_c_obj(self.cc, c_file, c_obj, opt="-O2")
            env = _build_env(work, self.kova)

            ir = self._run_kova(
                ["check", str(k_file), "--emit-llvm", "--opt=0"],
                work,
                env,
            ).stdout
            self.assertIn("@kova_big_cb_export", ir)
            self.assertIn("store ptr @kova_big_cb_export", ir)
            self.assertIn(".cabi_thunk", ir)
            self.assertIn("@kova_rt_ffi_trap_enter", ir)
            self.assertIn("@kova_rt_ffi_trap_exit", ir)
            self.assertIn("sret(", ir)

            for opt in ("0", "2", "3"):
                out_bin = work / f"c_abi_big_O{opt}{EXE}"
                self._run_kova(
                    [
                        "build",
                        str(k_file),
                        f"--opt={opt}",
                        "--verify-llvm",
                        f"--link-lib={c_obj}",
                        "-o",
                        str(out_bin),
                    ],
                    work,
                    env,
                )
                run_res = subprocess.run([str(out_bin)], cwd=work, capture_output=True, text=True, timeout=30)
                self.assertEqual(run_res.returncode, 0, f"-O{opt} failed: {run_res.stdout}\n{run_res.stderr}")
                self.assertIn("c_abi_big_indirect_ok", run_res.stdout)

    def test_c_callback_trap_boundary_and_normal_isolate_O2_O3(self) -> None:
        """Traps inside C callbacks must not unwind across C frames or run outer Kova defer cleanups."""
        if not self.cc:
            self.skipTest("C compiler not available")

        c_helper = """\
#include <stdint.h>
#include <stdio.h>

typedef int64_t (*cb_i64_t)(int64_t);

int64_t c_trampoline(cb_i64_t cb, int64_t x) {
    return cb(x) + 1;
}

void c_mark_outer_defer(int64_t tag) {
    if (tag == 1) {
        puts("outer_ok_defer_ran");
    } else {
        puts("BUG_OUTER_DEFER_RAN");
    }
    fflush(stdout);
}
"""
        kova_src = """\
package ffi_trap_boundary

import std.err.{isolate}

extern "C" fn c_trampoline(cb: extern "C" fn(i64) -> i64, x: i64) -> i64
@no_suspend
extern "C" fn c_mark_outer_defer(tag: i64)
extern "C" fn getenv(name: String) -> *const u8

@export("kova_cb_inner_isolate")
fn kova_cb_inner_isolate(x: i64) -> i64 {
    let inner = isolate(|| -> i64 {
        assert_msg(false, "inner_callback_trap")
        return 0
    })
    assert_eq(inner.is_err(), true)
    return x * 10
}

@export("kova_cb_uncaught_trap")
fn kova_cb_uncaught_trap(_x: i64) -> i64 {
    assert_msg(false, "uncaught_ffi_callback_trap")
    return 0
}

@inline(never)
fn call_kova_fn(f: @no_suspend fn(i64) -> i64, x: i64) -> i64 {
    return f(x)
}

@inline(never)
fn run_export_as_kova_closure(v: i64) -> i64 {
    let cl: @no_suspend fn(i64) -> i64 = kova_cb_uncaught_trap
    return call_kova_fn(cl, v)
}

@inline(never)
fn run_outer_ok_with_defer(v: i64) -> i64 {
    defer { unsafe { c_mark_outer_defer(1) } }
    let cb: extern "C" fn(i64) -> i64 = kova_cb_inner_isolate
    return unsafe { c_trampoline(cb, v) }
}

@inline(never)
fn run_outer_trap_with_defer(v: i64) -> i64 {
    defer { unsafe { c_mark_outer_defer(2) } }
    let cb: extern "C" fn(i64) -> i64 = kova_cb_uncaught_trap
    return unsafe { c_trampoline(cb, v) }
}

fn main() {
    // 1. Normal Kova-to-Kova isolate still catches traps cleanly.
    let r1 = isolate(|| -> i64 {
        assert_msg(false, "direct_kova_trap")
        return 0
    })
    assert_eq(r1.is_err(), true)

    // 1b. @export function called as a Kova closure (fn(i64) -> i64) stays on Kova ABI
    //     and still recovers cleanly inside isolate.
    let r1b = isolate(|| -> i64 {
        return run_export_as_kova_closure(2)
    })
    assert_eq(r1b.is_err(), true)

    // 2. Outer isolate -> C trampoline -> export wrapper -> inner isolate catches trap,
    //    returns cleanly through C, outer defer runs, and outer isolate remains intact.
    let r2 = isolate(|| -> i64 {
        return run_outer_ok_with_defer(4)
    })
    match r2 {
        Ok(val) => assert_eq(val, 41),
        Err(_) => assert(false),
    }

    // 3. When FFI_TRIGGER_TRAP env var is set, outer isolate + outer defer -> C trampoline ->
    //    uncaught trap must abort fatally without unwinding into outer isolate or running outer defer.
    let trigger = unsafe { getenv("FFI_TRIGGER_TRAP") }
    if unsafe { builtin.addr(trigger) } != 0 {
        let r3 = isolate(|| -> i64 {
            return run_outer_trap_with_defer(9)
        })
        println("BUG_UNWOUND_ACROSS_C_FRAME")
        assert_eq(r3.is_ok(), true)
        return
    }

    println("ffi_trap_normal_ok")
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-ffi-trap-") as tmp:
            work = Path(tmp).resolve()
            c_file = work / "trampoline.c"
            c_obj = work / "trampoline.o"
            k_file = work / "ffi_trap_boundary.kova"
            c_file.write_text(c_helper, encoding="utf-8")
            k_file.write_text(kova_src, encoding="utf-8")
            _compile_c_obj(self.cc, c_file, c_obj, opt="-O2")
            env = _build_env(work, self.kova)

            for opt in ("2", "3"):
                out_bin = work / f"ffi_trap_O{opt}{EXE}"
                self._run_kova(
                    [
                        "build",
                        str(k_file),
                        f"--opt={opt}",
                        "--verify-llvm",
                        f"--link-lib={c_obj}",
                        "-o",
                        str(out_bin),
                    ],
                    work,
                    env,
                )

                # Normal + inner-isolate-in-callback mode must succeed and run outer defer.
                ok_env = {k: v for k, v in os.environ.items() if k != "FFI_TRIGGER_TRAP"}
                run_ok = subprocess.run([str(out_bin)], cwd=work, env=ok_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(run_ok.returncode, 0, f"-O{opt} normal mode failed: {run_ok.stdout}\n{run_ok.stderr}")
                self.assertIn("outer_ok_defer_ran", run_ok.stdout)
                self.assertIn("ffi_trap_normal_ok", run_ok.stdout)

                # Uncaught trap inside C callback must terminate fatally, never recover outer isolate,
                # and never execute outer Kova defer cleanups across the C stack frame.
                trap_env = dict(ok_env, FFI_TRIGGER_TRAP="1")
                run_trap = subprocess.run([str(out_bin)], cwd=work, env=trap_env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(
                    run_trap.returncode,
                    0,
                    f"-O{opt} trap inside C callback must terminate fatally: stdout={run_trap.stdout!r} stderr={run_trap.stderr!r}",
                )
                self.assertNotIn("BUG_UNWOUND_ACROSS_C_FRAME", run_trap.stdout)
                self.assertNotIn("BUG_OUTER_DEFER_RAN", run_trap.stdout)

    def test_transparent_text_and_enum_c_abi_callbacks_and_exports(self) -> None:
        """@repr(.transparent) wrapping String or tag-only enum must unwrap/rewrap cleanly across C ABI."""
        if not self.cc:
            self.skipTest("C compiler not available")

        c_helper = """\
#include <stdint.h>
#include <string.h>

typedef uint8_t (*enum_cb_t)(uint8_t);
typedef const char* (*str_cb_t)(const char*);

uint8_t c_flip_mode(uint8_t m) {
    return (uint8_t)((m + 1) % 3);
}

enum_cb_t c_get_enum_cb(void) {
    return c_flip_mode;
}

uint8_t c_call_enum_cb(enum_cb_t cb, uint8_t m) {
    return cb(m);
}

const char* c_echo_or_tag(const char* s) {
    if (s && strcmp(s, "ping") == 0) return "pong";
    return "other";
}

str_cb_t c_get_str_cb(void) {
    return c_echo_or_tag;
}

const char* c_call_str_cb(str_cb_t cb, const char* s) {
    return cb(s);
}
"""
        kova_src = """\
package transparent_c_abi

@repr(.u8)
pub enum Mode {
    Idle = 0,
    Active = 1,
    Done = 2,
}

@repr(.transparent)
pub struct ModeWrap {
    pub inner: Mode,
}

@repr(.transparent)
pub struct LabelWrap {
    pub text: String,
}

type ModeCb = extern "C" fn(ModeWrap) -> ModeWrap
type LabelCb = extern "C" fn(LabelWrap) -> LabelWrap

extern "C" fn c_get_enum_cb() -> ModeCb
extern "C" fn c_call_enum_cb(cb: ModeCb, m: ModeWrap) -> ModeWrap
extern "C" fn c_get_str_cb() -> LabelCb
extern "C" fn c_call_str_cb(cb: LabelCb, s: LabelWrap) -> LabelWrap

@export("kova_export_mode_step")
fn kova_export_mode_step(w: ModeWrap) -> ModeWrap {
    return match w.inner {
        Mode.Idle => ModeWrap { inner: Mode.Active },
        Mode.Active => ModeWrap { inner: Mode.Done },
        Mode.Done => ModeWrap { inner: Mode.Idle },
    }
}

@inline(never)
fn kova_thunk_mode_step(w: ModeWrap) -> ModeWrap {
    return match w.inner {
        Mode.Idle => ModeWrap { inner: Mode.Done },
        Mode.Active => ModeWrap { inner: Mode.Idle },
        Mode.Done => ModeWrap { inner: Mode.Active },
    }
}

@export("kova_export_label_step")
fn kova_export_label_step(w: LabelWrap) -> LabelWrap {
    if w.text == "hello" {
        return LabelWrap { text: "world" }
    }
    return LabelWrap { text: "fallback" }
}

@inline(never)
fn kova_thunk_label_step(w: LabelWrap) -> LabelWrap {
    if w.text == "alpha" {
        return LabelWrap { text: "beta" }
    }
    return LabelWrap { text: "gamma" }
}

fn mode_ord(w: ModeWrap) -> i64 {
    return match w.inner {
        Mode.Idle => 0,
        Mode.Active => 1,
        Mode.Done => 2,
    }
}

fn main() {
    let c_mode_fn: ModeCb = unsafe { c_get_enum_cb() }
    assert_eq(mode_ord(unsafe { c_mode_fn(ModeWrap { inner: Mode.Idle }) }), 1)
    assert_eq(mode_ord(unsafe { c_mode_fn(ModeWrap { inner: Mode.Done }) }), 0)

    let exp_mode_fn: ModeCb = kova_export_mode_step
    assert_eq(mode_ord(unsafe { c_call_enum_cb(exp_mode_fn, ModeWrap { inner: Mode.Active }) }), 2)
    assert_eq(mode_ord(unsafe { exp_mode_fn(ModeWrap { inner: Mode.Done }) }), 0)

    let thunk_mode_fn: ModeCb = kova_thunk_mode_step
    assert_eq(mode_ord(unsafe { c_call_enum_cb(thunk_mode_fn, ModeWrap { inner: Mode.Idle }) }), 2)
    assert_eq(mode_ord(unsafe { thunk_mode_fn(ModeWrap { inner: Mode.Done }) }), 1)

    let c_str_fn: LabelCb = unsafe { c_get_str_cb() }
    assert_eq(unsafe { c_str_fn(LabelWrap { text: "ping" }) }.text, "pong")
    assert_eq(unsafe { c_str_fn(LabelWrap { text: "zzz" }) }.text, "other")

    let exp_str_fn: LabelCb = kova_export_label_step
    assert_eq(unsafe { c_call_str_cb(exp_str_fn, LabelWrap { text: "hello" }) }.text, "world")
    assert_eq(unsafe { exp_str_fn(LabelWrap { text: "other" }) }.text, "fallback")

    let thunk_str_fn: LabelCb = kova_thunk_label_step
    assert_eq(unsafe { c_call_str_cb(thunk_str_fn, LabelWrap { text: "alpha" }) }.text, "beta")
    assert_eq(unsafe { thunk_str_fn(LabelWrap { text: "nope" }) }.text, "gamma")

    println("transparent_c_abi_ok")
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-ffi-transparent-") as tmp:
            work = Path(tmp).resolve()
            c_file = work / "transparent_helper.c"
            c_obj = work / "transparent_helper.o"
            k_file = work / "transparent_c_abi.kova"
            c_file.write_text(c_helper, encoding="utf-8")
            k_file.write_text(kova_src, encoding="utf-8")
            _compile_c_obj(self.cc, c_file, c_obj, opt="-O2")
            env = _build_env(work, self.kova)

            for opt in ("0", "2"):
                out_bin = work / f"transparent_O{opt}{EXE}"
                self._run_kova(
                    [
                        "build",
                        str(k_file),
                        f"--opt={opt}",
                        "--verify-llvm",
                        f"--link-lib={c_obj}",
                        "-o",
                        str(out_bin),
                    ],
                    work,
                    env,
                )
                run_res = subprocess.run([str(out_bin)], cwd=work, capture_output=True, text=True, timeout=30)
                self.assertEqual(run_res.returncode, 0, f"-O{opt} failed: {run_res.stdout}\n{run_res.stderr}")
                self.assertIn("transparent_c_abi_ok", run_res.stdout)

    def test_leaf_export_and_runtime_pkg_omit_ffi_trap_guard(self) -> None:
        """Pure leaf exports and runtime.* packages omit FFI trap guards and link standalone."""
        if not self.cc:
            self.skipTest("C compiler not available")

        leaf_src = """\
package leaf_export_probe

@export("kova_leaf_xor")
pub fn leaf_xor(a: u64, b: u64) -> u64 {
    return (a & b) ^ 42
}
"""
        rt_src = """\
package runtime.guard_probe

extern "C" fn external_rt_hook(x: i64) -> i64

@export("kova_rt_probe_entry")
pub fn rt_probe_entry(x: i64) -> i64 {
    return unsafe { external_rt_hook(x) }
}
"""
        c_driver = """\
#include <stdint.h>
extern uint64_t kova_leaf_xor(uint64_t a, uint64_t b);
int main(void) {
    return kova_leaf_xor(0xff00, 0x0f00) != ((0xff00ULL & 0x0f00ULL) ^ 42ULL);
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-ffi-leaf-") as tmp:
            work = Path(tmp).resolve()
            leaf_file = work / "leaf.kova"
            rt_file = work / "rt_probe.kova"
            c_file = work / "driver.c"
            obj = work / "leaf.o"
            exe = work / f"driver{EXE}"
            leaf_file.write_text(leaf_src, encoding="utf-8")
            rt_file.write_text(rt_src, encoding="utf-8")
            c_file.write_text(c_driver, encoding="utf-8")
            env = _build_env(work, self.kova)

            leaf_ir = self._run_kova(["check", str(leaf_file), "--emit-llvm", "--opt=0"], work, env).stdout
            self.assertIn("@kova_leaf_xor", leaf_ir)
            self.assertNotIn("@kova_rt_ffi_trap_enter", leaf_ir)
            self.assertNotIn("@kova_rt_ffi_trap_exit", leaf_ir)

            rt_ir = self._run_kova(["check", str(rt_file), "--emit-llvm", "--opt=0"], work, env).stdout
            self.assertIn("@kova_rt_probe_entry", rt_ir)
            self.assertNotIn("@kova_rt_ffi_trap_enter", rt_ir)
            self.assertNotIn("@kova_rt_ffi_trap_exit", rt_ir)

            self._run_kova(
                ["build", str(leaf_file), "--emit-obj", "--export-only", "--opt=2", "--verify-llvm", "-o", str(obj)],
                work,
                env,
            )
            link_res = subprocess.run([self.cc, str(c_file), str(obj), "-o", str(exe)], capture_output=True, text=True, timeout=60)
            self.assertEqual(link_res.returncode, 0, f"standalone link failed:\n{link_res.stdout}\n{link_res.stderr}")
            run_res = subprocess.run([str(exe)], cwd=work, capture_output=True, text=True, timeout=30)
            self.assertEqual(run_res.returncode, 0)


    def test_c_abi_indirect_narrow_unsigned_and_bool_extension(self) -> None:
        """M2-BUG-3: indirect extern "C" fnptr calls zero-extend bool/u8/u16 and sign-extend i8/i16."""
        if not self.cc:
            self.skipTest("C compiler not available")

        c_helper = """\
#include <stdbool.h>
#include <stdint.h>

typedef int64_t (*narrow_cb_t)(bool, uint8_t, uint16_t, int8_t, int16_t);

static int64_t c_check_narrow(bool b, uint8_t u8v, uint16_t u16v, int8_t i8v, int16_t i16v) {
    if ((uint8_t)b != 1u) return -1001;
    if (u8v != 255u) return -1002;
    if (u16v != 65535u) return -1003;
    if (i8v != -1) return -1004;
    if (i16v != -1) return -1005;
    return (int64_t)b + (int64_t)u8v + (int64_t)u16v + (int64_t)i8v + (int64_t)i16v;
}

narrow_cb_t c_get_narrow_cb(void) {
    return c_check_narrow;
}
"""
        kova_src = """\
package c_abi_indirect_narrow

type NarrowCb = extern "C" fn(bool, u8, u16, i8, i16) -> i64

extern "C" fn c_get_narrow_cb() -> NarrowCb

fn main() {
    let cb: NarrowCb = unsafe { c_get_narrow_cb() }
    let res = unsafe { cb(true, 255, 65535, -1, -1) }
    // 1 + 255 + 65535 - 1 - 1 = 65789
    assert_eq(res, 65789)
    println("c_abi_indirect_narrow_ok")
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-ffi-narrowcb-") as tmp:
            work = Path(tmp).resolve()
            c_file = work / "helper.c"
            c_obj = work / "helper.o"
            k_file = work / "c_abi_indirect_narrow.kova"
            c_file.write_text(c_helper, encoding="utf-8")
            k_file.write_text(kova_src, encoding="utf-8")
            _compile_c_obj(self.cc, c_file, c_obj, opt="-O2")
            env = _build_env(work, self.kova)

            ir = self._run_kova(
                ["check", str(k_file), "--emit-llvm", "--opt=0", "--target=x86_64-unknown-linux-gnu"],
                work,
                env,
            ).stdout
            # Narrow extension attrs must be preserved on SysV/Darwin/Wasm indirect extern "C" calls
            # (pir_lower_rt.cpp disables them on Linux AArch64 and Win64): bool/u8/u16 zeroext, i8/i16 signext.
            self.assertRegex(
                ir,
                r"call i64 %\w+\(i1 zeroext true, i8 zeroext -1, i16 zeroext -1, i8 signext (-1|%\w+), i16 signext (-1|%\w+)\)",
                f"Expected zeroext/signext attrs on indirect C-ABI fnptr call:\n{ir}",
            )

            # Mismatched arity on indirect extern "C" fnptr call must be rejected.
            bad_file = work / "c_abi_indirect_bad_arity.kova"
            bad_file.write_text(
                'package bad_arity\n'
                'type NarrowCb = extern "C" fn(bool, u8, u16, i8, i16) -> i64\n'
                'extern "C" fn c_get_narrow_cb() -> NarrowCb\n'
                'fn main() {\n'
                '    let cb: NarrowCb = unsafe { c_get_narrow_cb() }\n'
                '    let _ = unsafe { cb(true, 1) }\n'
                '}\n',
                encoding="utf-8",
            )
            bad_res = subprocess.run(
                [str(self.kova), "check", str(bad_file)],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_res.returncode, 0, "mismatched-arity C-ABI fnptr call must be rejected")

            for opt in ("0", "2", "3"):
                out_bin = work / f"narrow_cb_O{opt}{EXE}"
                self._run_kova(
                    [
                        "build",
                        str(k_file),
                        f"--opt={opt}",
                        "--verify-llvm",
                        f"--link-lib={c_obj}",
                        "-o",
                        str(out_bin),
                    ],
                    work,
                    env,
                )
                run_res = subprocess.run([str(out_bin)], cwd=work, capture_output=True, text=True, timeout=30)
                self.assertEqual(run_res.returncode, 0, f"-O{opt} failed: {run_res.stdout}\n{run_res.stderr}")
                self.assertIn("c_abi_indirect_narrow_ok", run_res.stdout)

if __name__ == "__main__":
    unittest.main()
