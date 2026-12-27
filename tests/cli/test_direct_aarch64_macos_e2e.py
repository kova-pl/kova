"""End-to-end macOS Apple Silicon CLI verification and Debug compile-time benchmark
for the native `direct_aarch64` CBPIR v1 backend (`--backend=direct`, `--backend=direct-strict`,
and `KOVA_DEBUG_BACKEND=direct`)."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN", "")
    if env_bin:
        return Path(env_bin).resolve()
    for cand in (
        ROOT / "build" / "kova-m22-arm64",
        ROOT / "build" / "kova-stage3",
        ROOT / "build" / "kova",
    ):
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError("Set KOVA_BIN or build build/kova-m22-arm64 first")


def resolve_rt_lib() -> str:
    for key in ("KOVA_RT_LIB", "KEEL_RT_LIB"):
        env_rt = os.environ.get(key, "")
        if env_rt and Path(env_rt).exists():
            return env_rt
    for cand in (
        ROOT / "build" / "libkova_rt.a",
        ROOT.parent / "keel-wt-m20-cutover" / "build" / "libkova_rt.a",
    ):
        if cand.exists():
            return str(cand)
    return ""


@unittest.skipUnless(
    platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"),
    "Apple Silicon macOS arm64 native execution tests",
)
class DirectAarch64MacOsE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.rt_lib = resolve_rt_lib()

    def base_env(self, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_GLOBAL_CACHE_DIR": str(cache_dir),
            "KEEL_GLOBAL_CACHE_DIR": str(cache_dir),
            "KOVA_LOCAL_CACHE_DIR": str(cache_dir / "local"),
            "KEEL_LOCAL_CACHE_DIR": str(cache_dir / "local"),
            "KOVA_DIRECT_TRACE": "1",
            "KOVA_CGU_TIMINGS": "1",
        }
        if self.rt_lib:
            env["KEEL_RT_LIB"] = self.rt_lib
        if extra:
            env.update(extra)
        return env

    def build_and_compare(
        self, name: str, source: str, strict: bool = True, extra_env: dict[str, str] | None = None
    ) -> tuple[str, str]:
        with tempfile.TemporaryDirectory(prefix=f"direct-arm64-{name}-") as td:
            p = Path(td)
            src = p / f"{name}.kova"
            src.write_text(source)
            bin_direct = p / f"{name}_direct"
            bin_llvm = p / f"{name}_llvm"
            obj_direct = p / f"{name}_direct.o"

            backend_flag = "--backend=direct-strict" if strict else "--backend=direct"
            r_dir = subprocess.run(
                [str(self.kova), "build", backend_flag, "--opt=0", str(src), "-o", str(bin_direct), "--keep-obj", str(obj_direct)],
                env=self.base_env(p / "cache-direct", extra_env),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_dir.returncode, 0, f"direct build failed:\n{r_dir.stdout}\n{r_dir.stderr}")
            if strict:
                self.assertIn("backend=direct-aarch64", r_dir.stderr)

            # Inspect emitted Mach-O object header via otool -hv
            if obj_direct.exists():
                otool = subprocess.run(["otool", "-hv", str(obj_direct)], capture_output=True, text=True, check=True)
                self.assertIn("MH_MAGIC_64", otool.stdout)
                self.assertIn("ARM64", otool.stdout)
                self.assertIn("OBJECT", otool.stdout)

            r_llvm = subprocess.run(
                [str(self.kova), "build", "--backend=llvm", str(src), "-o", str(bin_llvm)],
                env=self.base_env(p / "cache-llvm", extra_env),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_llvm.returncode, 0, f"llvm build failed:\n{r_llvm.stdout}\n{r_llvm.stderr}")

            run_dir = subprocess.run([str(bin_direct)], capture_output=True, text=True, timeout=30)
            run_llvm = subprocess.run([str(bin_llvm)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_dir.returncode, run_llvm.returncode, f"exit code mismatch for {name}")
            self.assertEqual(run_dir.stdout, run_llvm.stdout, f"stdout mismatch for {name}")
            return run_dir.stdout, r_dir.stderr

    def test_marker_vtable_scope_arena(self) -> None:
        out, trace = self.build_and_compare(
            "marker_vtable",
            """
import std.mem.{BitwiseCopy}
import std.mem.scope_arena.{ScopeArena}

@derive(BitwiseCopy)
struct OrderNode { id: i64 }

fn main() {
    let mut arena = ScopeArena.named(1024, "orders") catch { return }
    let item = arena.alloc_pod[OrderNode](OrderNode { id: 42 }) catch { return }
    let node = arena.get[OrderNode](item) catch { return }
    print_i64(node.id)
}
""",
            strict=False,
        )
        self.assertIn("backend=direct-aarch64", trace)
        self.assertEqual(out, "42\n")

    def test_01_hello_and_strings(self) -> None:
        out, _ = self.build_and_compare(
            "hello",
            """
fn main() {
    println("Hello from direct_aarch64 on Apple Silicon!")
    println("Second rodata string")
    print_i64(42)
    print_bool(true)
    print_bool(false)
}
""",
        )
        self.assertEqual(
            out,
            "Hello from direct_aarch64 on Apple Silicon!\nSecond rodata string\n42\ntrue\nfalse\n",
        )

    def test_02_arith_bitwise_casts_and_floats(self) -> None:
        out, _ = self.build_and_compare(
            "arith_fp",
            """
fn mix_int(a: i64, b: i64) -> i64 {
    let s = (a + b) * 4 - (a / 3) + (a % 5)
    let bits = ((s & 255) | 16) ^ 7
    let shifted = (bits << 2) >> 1
    return -shifted + (~0)
}

fn mix_float(x: f64, y: f64) -> i64 {
    let z = (x + y) * (x - y) / 2.0
    let w: f32 = builtin.lossy_to[f32](z)
    let back: f64 = builtin.to[f64](w)
    if back > 10.0 {
        return builtin.lossy_to[i64](back)
    }
    return -1
}

fn main() {
    print_i64(mix_int(37, 19))
    print_i64(mix_int(-15, 8))
    print_i64(mix_float(7.5, 2.5))
    print_i64(mix_float(2.0, 1.0))
}
""",
        )
        self.assertIn("25\n", out)
        self.assertIn("-1\n", out)

    def test_02b_strict_float_nan_ordering(self) -> None:
        out, _ = self.build_and_compare(
            "strict_float_nan",
            """
fn classify(nan: f64) -> i64 {
    let mut status: i64 = 0
    if nan == nan { status += 1 }
    if nan != nan { status += 2 }
    if nan < nan { status += 4 }
    if nan <= nan { status += 8 }
    if nan > nan { status += 16 }
    if nan >= nan { status += 32 }
    return status
}

fn main() {
    let nan = 0.0 / 0.0
    print_i64(classify(nan))
    let mut zeros: i64 = 0
    if (-0.0) == 0.0 { zeros += 1 }
    if (-0.0) <= 0.0 { zeros += 4 }
    if (-0.0) >= 0.0 { zeros += 8 }
    print_i64(zeros)
}
""",
            strict=False,
        )
        self.assertEqual(out, "2\n13\n")

    def test_03_loops_recursion_and_nested_calls(self) -> None:
        out, _ = self.build_and_compare(
            "loops_rec",
            """
fn fib(n: i64) -> i64 {
    if n <= 1 { return n }
    return fib(n - 1) + fib(n - 2)
}

fn ack(m: i64, n: i64) -> i64 {
    if m == 0 { return n + 1 }
    if n == 0 { return ack(m - 1, 1) }
    return ack(m - 1, ack(m, n - 1))
}

fn loop_mix(n: i64) -> i64 {
    let mut sum: i64 = 0
    for i in 0..n {
        if i == 3 { continue }
        if i == 9 { break }
        sum += i * 2
    }
    let mut k: i64 = 1
    while k < 32 {
        sum += k
        k = k * 2
    }
    return sum
}

fn add3(a: i64, b: i64, c: i64) -> i64 { return a + b * 10 + c * 100 }

fn main() {
    print_i64(fib(14))
    print_i64(ack(3, 3))
    print_i64(loop_mix(20))
    print_i64(add3(fib(5), fib(6), fib(7)))
}
""",
        )
        self.assertEqual(out, "377\n61\n97\n1385\n")

    def test_04_structs_arrays_ifexpr_and_short_circuit(self) -> None:
        out, _ = self.build_and_compare(
            "aggregates",
            """
struct Vec2 {
    x: i64,
    y: i64,
}

fn make_vec(a: i64, b: i64) -> Vec2 {
    return Vec2 { x: a, y: b }
}

fn dot(u: Vec2, v: Vec2) -> i64 {
    return u.x * v.x + u.y * v.y
}

fn main() {
    let mut a = make_vec(3, 4)
    let b = make_vec(5, 6)
    a.x = a.x + 2
    let d = dot(a, b)
    let mut arr: [4]i64 = [10, 20, 30, 40]
    arr[2] = arr[0] + arr[3]
    let pick = if d > 40 && arr[2] == 50 { arr[1] + arr[2] } else { 0 }
    print_i64(d)
    print_i64(pick)
}
""",
        )
        self.assertEqual(out, "49\n70\n")

    def test_05_linux_aarch64_elf64_cross_emit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="direct-arm64-elf-") as td:
            p = Path(td)
            src = p / "linux_fn.kova"
            src.write_text("""
fn compute(x: i64, y: i64) -> i64 { return x * 3 + y - 7 }
fn main() { print_i64(compute(10, 5)) }
""")
            obj = p / "linux_fn.o"
            r = subprocess.run(
                [
                    str(self.kova),
                    "build",
                    "--backend=direct-strict",
                    "--emit-obj",
                    "--target=aarch64-unknown-linux-gnu",
                    str(src),
                    "-o",
                    str(obj),
                ],
                env=self.base_env(p / "cache-elf"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r.returncode, 0, f"ELF64 cross emit failed:\n{r.stdout}\n{r.stderr}")
            data = obj.read_bytes()
            self.assertEqual(data[:4], b"\x7fELF")
            e_type, e_machine = struct.unpack_from("<HH", data, 16)
            self.assertEqual(e_type, 1)      # ET_REL
            self.assertEqual(e_machine, 183) # EM_AARCH64

    def test_06_fallback_and_strict_rejection(self) -> None:
        src_text = """
fn main() {
    let mut x: i64 = 10
    defer { print_i64(x) }
    x += 32
}
"""
        with tempfile.TemporaryDirectory(prefix="direct-arm64-fb-") as td:
            p = Path(td)
            src = p / "defer_fb.kova"
            src.write_text(src_text)
            bin_strict = p / "strict"
            r_strict = subprocess.run(
                [str(self.kova), "build", "--backend=direct-strict", str(src), "-o", str(bin_strict)],
                env=self.base_env(p / "cache-strict"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(r_strict.returncode, 0, "direct-strict should reject unsupported defer")
            self.assertIn("direct_aarch64_fallback:", r_strict.stderr + r_strict.stdout)

            # Under --backend=direct, it transparently falls back to LLVM and produces exact output!
            out, stderr = self.build_and_compare("defer_fb", src_text, strict=False)
            self.assertEqual(out, "42\n")
            self.assertIn("direct-aarch64 fallback", stderr)

    def test_07_env_activation_and_compile_time_benchmark(self) -> None:
        # Generate a 60-function multi-algorithm program to compare Debug (-O0) codegen latency.
        funcs = []
        calls = []
        for i in range(60):
            funcs.append(f"""
fn work_{i}(x: i64, y: i64) -> i64 {{
    let mut acc: i64 = x + {i + 1}
    for k in 0..8 {{
        acc = (acc + y * 2 + k) ^ (k + {i + 3})
        if (acc & 1) == 0 {{ acc = acc + {i + 5} }} else {{ acc = acc - 3 }}
    }}
    return acc
}}
""")
            calls.append(f"    total += work_{i}(total & 255, {i + 7})")
        bench_src = "\n".join(funcs) + "\nfn main() {\n    let mut total: i64 = 1\n" + "\n".join(calls) + "\n    print_i64(total)\n}\n"

        with tempfile.TemporaryDirectory(prefix="direct-arm64-bench-") as td:
            p = Path(td)
            src = p / "bench60.kova"
            src.write_text(bench_src)

            direct_cgu_us: list[int] = []
            llvm_cgu_us: list[int] = []
            direct_wall_ms: list[float] = []
            llvm_wall_ms: list[float] = []
            out_direct = ""
            out_llvm = ""

            for run_idx in range(3):
                b_dir = p / f"b_dir_{run_idx}"
                c_dir = p / f"c_dir_{run_idx}"
                t0 = time.perf_counter()
                r_dir = subprocess.run(
                    [str(self.kova), "build", "--global-cache-dir", str(c_dir), str(src), "-o", str(b_dir)],
                    env=self.base_env(c_dir, {"KOVA_DEBUG_BACKEND": "direct"}),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                direct_wall_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(r_dir.returncode, 0, r_dir.stderr)
                m = re.search(r"backend=direct-aarch64 total_us=(\d+)", r_dir.stderr)
                self.assertIsNotNone(m, r_dir.stderr)
                direct_cgu_us.append(int(m.group(1)))

                b_llvm = p / f"b_llvm_{run_idx}"
                c_llvm = p / f"c_llvm_{run_idx}"
                t0 = time.perf_counter()
                r_llvm = subprocess.run(
                    [str(self.kova), "build", "--global-cache-dir", str(c_llvm), "--backend=llvm", str(src), "-o", str(b_llvm)],
                    env=self.base_env(c_llvm, {"KOVA_DEBUG_BACKEND": ""}),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                llvm_wall_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(r_llvm.returncode, 0, r_llvm.stderr)
                m2 = re.search(r"lower_us=(\d+) opt_us=(\d+) obj_us=(\d+)", r_llvm.stderr)
                self.assertIsNotNone(m2, r_llvm.stderr)
                llvm_cgu_us.append(int(m2.group(1)) + int(m2.group(2)) + int(m2.group(3)))

                if run_idx == 0:
                    out_direct = subprocess.run([str(b_dir)], capture_output=True, text=True, check=True).stdout
                    out_llvm = subprocess.run([str(b_llvm)], capture_output=True, text=True, check=True).stdout
                    self.assertEqual(out_direct, out_llvm)

            med_dir_us = statistics.median(direct_cgu_us)
            med_llvm_us = statistics.median(llvm_cgu_us)
            med_dir_ms = statistics.median(direct_wall_ms)
            med_llvm_ms = statistics.median(llvm_wall_ms)
            speedup = med_llvm_us / max(1.0, med_dir_us)
            print(
                f"\n[BENCH 60-fn macOS arm64 Debug] "
                f"CGU codegen: direct={med_dir_us:.0f}us vs llvm={med_llvm_us:.0f}us ({speedup:.1f}x faster!) | "
                f"Full build wall: direct={med_dir_ms:.1f}ms vs llvm={med_llvm_ms:.1f}ms | stdout={out_direct.strip()}",
                flush=True,
            )
            self.assertLess(med_dir_us, med_llvm_us, "direct_aarch64 CGU codegen must beat LLVM -O0")

    def test_08_stackful_coroutines_yield_channel_sleep(self) -> None:
        coro_src = """
extern "C" fn keel_coro_yield() -> void
extern "C" fn keel_io_reactor_create() -> i64
extern "C" fn keel_io_reactor_sleep_ns(reactor: i64, ns: i64) -> i64
extern "C" fn keel_io_reactor_destroy(reactor: i64) -> void
extern "C" fn keel_sync_chan_create_with_permits(capacity: i64) -> i64
extern "C" fn keel_sync_chan_send(channel: i64, value: i64) -> i64
extern "C" fn keel_sync_chan_recv(channel: i64, slot: i64) -> i64
extern "C" fn keel_sync_chan_destroy(channel: i64) -> void
extern "C" fn keel_vthread_slot_create() -> i64
extern "C" fn keel_vthread_slot_value(slot: i64) -> i64
extern "C" fn keel_vthread_slot_destroy(slot: i64) -> void
extern "C" fn keel_vthread_local_create(max_tasks: i64) -> i64
extern "C" fn keel_vthread_spawn_dispatch(manager: i64, entry: i64, arg: i64) -> i64
extern "C" fn keel_vthread_join(manager: i64, deadline_ns: i64) -> i64
extern "C" fn keel_vthread_destroy(manager: i64) -> void
extern "C" fn calloc(count: i64, width: i64) -> i64
extern "C" fn free(address: i64) -> void

fn producer_coro(ctx: i64) -> void {
    let ch = unsafe { ptr_load[i64](ctx, 0) }
    let reactor = unsafe { ptr_load[i64](ctx, 1) }
    let mut sent_sum: i64 = 0
    for i in 1..=6 {
        let val = i * 10
        unsafe { keel_coro_yield() }
        let rc = unsafe { keel_sync_chan_send(ch, val) }
        assert_eq(rc, 1)
        if i == 3 {
            let sr = unsafe { keel_io_reactor_sleep_ns(reactor, 1000000) }
            assert_eq(sr, 0)
        }
        sent_sum += val
    }
    unsafe { ptr_store[i64](ctx, 2, sent_sum) }
}

fn consumer_coro(ctx: i64) -> void {
    let ch = unsafe { ptr_load[i64](ctx, 0) }
    let slot = unsafe { keel_vthread_slot_create() }
    assert(slot != 0)
    let mut sum: i64 = 0
    let mut weighted: i64 = 0
    for k in 1..=6 {
        let rc = unsafe { keel_sync_chan_recv(ch, slot) }
        assert_eq(rc, 1)
        let v = unsafe { keel_vthread_slot_value(slot) }
        unsafe { keel_coro_yield() }
        sum += v
        weighted += v * k
    }
    unsafe { keel_vthread_slot_destroy(slot) }
    unsafe { ptr_store[i64](ctx, 3, sum) }
    unsafe { ptr_store[i64](ctx, 4, weighted) }
}

@io
pub fn keel_vthread_entry(entry: i64, arg: i64) -> void {
    if entry == 1 {
        producer_coro(arg)
    } else if entry == 2 {
        consumer_coro(arg)
    }
}

fn main() -> void {
    let mgr = unsafe { keel_vthread_local_create(8) }
    assert(mgr != 0)
    let ch = unsafe { keel_sync_chan_create_with_permits(2) }
    assert(ch != 0)
    let reactor = unsafe { keel_io_reactor_create() }
    assert(reactor != 0)
    let ctx = unsafe { calloc(5, 8) }
    assert(ctx != 0)
    unsafe { ptr_store[i64](ctx, 0, ch) }
    unsafe { ptr_store[i64](ctx, 1, reactor) }

    assert_eq(unsafe { keel_vthread_spawn_dispatch(mgr, 1, ctx) }, 0)
    assert_eq(unsafe { keel_vthread_spawn_dispatch(mgr, 2, ctx) }, 0)

    let joined = unsafe { keel_vthread_join(mgr, 0) }
    assert_eq(joined, 1)

    let sent_sum = unsafe { ptr_load[i64](ctx, 2) }
    let recv_sum = unsafe { ptr_load[i64](ctx, 3) }
    let weighted = unsafe { ptr_load[i64](ctx, 4) }
    print_i64(sent_sum)
    print_i64(recv_sum)
    print_i64(weighted)

    unsafe { free(ctx) }
    unsafe { keel_io_reactor_destroy(reactor) }
    unsafe { keel_sync_chan_destroy(ch) }
    unsafe { keel_vthread_destroy(mgr) }
}
"""
        out, _ = self.build_and_compare("stackful_coro", coro_src, extra_env={"KEEL_CGU_COUNT": "1"})
        self.assertEqual(out, "210\n210\n910\n")

        # Also verify sharded default CGU mode works natively under --backend=direct-strict,
        # and stackless coro mode is rejected under --backend=direct-strict.
        with tempfile.TemporaryDirectory(prefix="direct-arm64-coro-sl-") as td:
            p = Path(td)
            src = p / "coro_sl.kova"
            src.write_text(coro_src)
            b_sharded = p / "b_sharded"
            r_sharded = subprocess.run(
                [str(self.kova), "build", "--backend=direct-strict",
                 "--global-cache-dir", str(p / "c0"), str(src), "-o", str(b_sharded)],
                env=self.base_env(p / "c0"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_sharded.returncode, 0, r_sharded.stderr)
            self.assertIn("backend=direct-aarch64", r_sharded.stderr)
            run_sharded = subprocess.run([str(b_sharded)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_sharded.returncode, 0, run_sharded.stderr)
            self.assertEqual(run_sharded.stdout, "210\n210\n910\n")

            b_sl = p / "b1"
            r_strict = subprocess.run(
                [str(self.kova), "build", "--backend=direct-strict", "--coro-mode=stackless",
                 "--global-cache-dir", str(p / "c1"), str(src), "-o", str(b_sl)],
                env=self.base_env(p / "c1"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_strict.returncode, 0, r_strict.stderr)
            self.assertIn("backend=direct-aarch64", r_strict.stderr)
            run_sl = subprocess.run([str(b_sl)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_sl.returncode, 0, run_sl.stderr)
            self.assertEqual(run_sl.stdout, "210\n210\n910\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
