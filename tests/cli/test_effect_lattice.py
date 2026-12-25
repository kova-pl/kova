"""End-to-end compile-time and runtime verification of RFC-0026:
- Unified 5-Dimensional Effect Lattice (`NO_IO` / `E0238`, `NO_GLOBAL_MUT` / `E0209`,
  `NO_ALLOC` / `E0219`, `NO_SUSPEND` / `E0971`, `NO_PANIC` / `E0239`)
- Cross-package `PkgExports` propagation of all 5 lattice summary bits
- Whole-lattice `@effects_of(cb)` polymorphism on free functions and `trait` methods
  (including `impl` conformance checking via `E0724`)
- Orthogonal callback capability qualifiers (`scoped fn(...)`, `send fn(...)`, `sync fn(...)`)
  on free functions, inherent methods, trait methods, and higher-order forwarding wrappers
- Zero-breakage desugaring and `W0921` deprecation warnings for legacy `@callback_*` / `@scoped`
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova_bin() -> str:
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for rel in (
        "build/local-dev/kova",
        "build/local-dev/stage1-bin/kova",
        "build/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return str(cand)
    raise RuntimeError("kova compiler binary not found; set KOVA_BIN")


def run_check(code: str, name: str = "probe.kova") -> subprocess.CompletedProcess[str]:
    kova = find_kova_bin()
    with tempfile.TemporaryDirectory(prefix="kova_rfc26_") as tmp:
        src = Path(tmp) / name
        src.write_text(code, encoding="utf-8")
        env = os.environ.copy()
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [kova, "check", str(src)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )


def run_exec(code: str, name: str = "probe_run.kova") -> subprocess.CompletedProcess[str]:
    kova = find_kova_bin()
    with tempfile.TemporaryDirectory(prefix="kova_rfc26_run_") as tmp:
        src = Path(tmp) / name
        src.write_text(code, encoding="utf-8")
        env = os.environ.copy()
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [kova, "run", str(src)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )


def run_pair_check(provider_code: str, consumer_code: str) -> subprocess.CompletedProcess[str]:
    kova = find_kova_bin()
    with tempfile.TemporaryDirectory(prefix="kova_rfc26_xpkg_") as tmp:
        tmp_path = Path(tmp)
        prov = tmp_path / "provider.kova"
        cons = tmp_path / "consumer.kova"
        prov.write_text(provider_code, encoding="utf-8")
        cons.write_text(consumer_code, encoding="utf-8")
        env = os.environ.copy()
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [kova, "check", str(cons)],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )


class TestEffectLattice(unittest.TestCase):
    def assert_fails_with(self, code: str, expected_code: str, *substrings: str) -> None:
        res = run_check(code)
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, f"expected failure {expected_code}, got rc=0:\n{combined}")
        self.assertIn(f"[{expected_code}]", combined, f"missing [{expected_code}] in:\n{combined}")
        for sub in substrings:
            self.assertIn(sub, combined, f"missing {sub!r} in:\n{combined}")

    def assert_passes(self, code: str, execute: bool = False) -> subprocess.CompletedProcess[str]:
        res = run_exec(code) if execute else run_check(code)
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, f"expected success, got rc={res.returncode}:\n{combined}")
        return res

    # ── 1. Real `@io` Boundary & `@no_io` (`E0238`) ───────────────────────────

    def test_no_io_blocks_io_annotated_fn_direct_transitive_and_scc(self) -> None:
        self.assert_fails_with(
            """@io
fn write_disk() -> void {}
@no_io
fn bad() -> void { write_disk() }
""",
            "E0238",
            "bad -> write_disk",
        )
        self.assert_fails_with(
            """@io
fn leaf_io() -> void {}
fn mid() -> void { leaf_io() }
@no_io
fn entry() -> void { mid() }
""",
            "E0238",
            "entry -> mid -> leaf_io",
        )
        self.assert_fails_with(
            """@io
fn leaf_io() -> i64 { return 1 }
fn cyc_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return cyc_b(n - 1)
}
fn cyc_b(n: i64) -> i64 {
    if n == 1 { return leaf_io() }
    return cyc_a(n - 1)
}
@no_io
fn entry(n: i64) -> i64 { return cyc_a(n) }
""",
            "E0238",
            "entry -> cyc_a -> cyc_b -> leaf_io",
        )

    def test_no_io_blocks_io_builtins_and_dishonest_extern(self) -> None:
        self.assert_fails_with(
            """fn log_it() -> void { println("hi") }
@no_io
fn bad() -> void { log_it() }
""",
            "E0238",
            "bad -> log_it -> println",
        )
        self.assert_fails_with(
            """@no_io
extern "C" fn printf(fmt: *const u8) -> i32
@no_io
fn bad(p: *const u8) -> i32 {
    return unsafe { printf(p) }
}
""",
            "E0238",
            "printf",
        )
        # `@pure` implies `NO_IO` -> calling `@io` fn from `@pure` fails with E0209
        self.assert_fails_with(
            """@io
fn net_send() -> void {}
@pure
fn bad_pure() -> void { net_send() }
""",
            "E0209",
            "bad_pure -> net_send",
        )

    def test_no_io_vs_no_global_mut_separation(self) -> None:
        # `UnsafeCell.set` mutates internal state without performing external I/O:
        # allowed under `@no_io`, forbidden under `@pure`.
        self.assert_passes(
            """import std.mem.{UnsafeCell}
@no_io
fn update_cell(c: UnsafeCell[i64], v: i64) -> void {
    c.set(v)
}
fn main() -> i64 {
    let c = UnsafeCell.new(1)
    update_cell(c, 42)
    assert_eq(c.get(), 42)
    return 0
}
""",
            execute=True,
        )
        self.assert_fails_with(
            """import std.mem.{UnsafeCell}
@pure
fn bad_pure_cell(c: UnsafeCell[i64], v: i64) -> void {
    c.set(v)
}
""",
            "E0209",
            "UnsafeCell.set",
        )

    def test_no_io_callback_contract_and_pure_subtyping(self) -> None:
        self.assert_passes(
            """@pure
fn double(x: i64) -> i64 { return x * 2 }
@no_io
fn run_no_io(x: i64, f: @no_io fn(i64) -> i64) -> i64 {
    return f(x)
}
fn main() -> i64 {
    assert_eq(run_no_io(21, double), 42)
    assert_eq(run_no_io(20, |v| v + 1), 21)
    return 0
}
""",
            execute=True,
        )
        self.assert_fails_with(
            """@io
fn noisy(x: i64) -> i64 { return x }
fn run_no_io(x: i64, f: @no_io fn(i64) -> i64) -> i64 { return f(x) }
fn bad() -> i64 {
    let cb = |v: i64| -> i64 { return noisy(v) }
    return run_no_io(1, cb)
}
""",
            "E0238",
            "noisy",
        )

    # ── 2. Transitive `@no_panic` (`E0239`) ───────────────────────────────────

    def test_no_panic_direct_transitive_scc_and_dishonest_extern(self) -> None:
        self.assert_fails_with(
            """@no_panic
fn bad_assert(x: i64) -> i64 {
    assert(x > 0)
    return x
}
""",
            "E0239",
            "bad_assert -> assert",
        )
        self.assert_fails_with(
            """fn leaf(x: i64) -> i64 {
    if x < 0 { assert_msg(false, "neg") }
    return x
}
fn mid(x: i64) -> i64 { return leaf(x) }
@no_panic
fn entry(x: i64) -> i64 { return mid(x) }
""",
            "E0239",
            "entry -> mid -> leaf -> assert_msg",
        )
        self.assert_fails_with(
            """fn p_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return p_b(n - 1)
}
fn p_b(n: i64) -> i64 {
    if n == 1 { trap() }
    return p_a(n - 1)
}
@no_panic
fn entry(n: i64) -> i64 { return p_a(n) }
""",
            "E0239",
            "entry -> p_a -> p_b -> trap",
        )
        self.assert_fails_with(
            """@no_panic
extern "C" fn abort() -> void
@no_panic
fn bad() -> void { unsafe { abort() } }
""",
            "E0239",
            "abort",
        )

    def test_no_panic_callback_and_clean_execution(self) -> None:
        self.assert_passes(
            """@no_panic
@no_io
@no_alloc
@no_suspend
@pure
fn safe_div(a: i64, b: i64) -> Option[i64] {
    if b == 0 { return None }
    return Some(a / b)
}
@no_panic
fn apply_safe(x: i64, f: @no_panic fn(i64) -> i64) -> i64 {
    return f(x)
}
fn main() -> i64 {
    let v = match safe_div(84, 2) {
        Some(n) => n,
        None => 0,
    }
    assert_eq(apply_safe(v, |k| k + 1), 43)
    return 0
}
""",
            execute=True,
        )
        self.assert_fails_with(
            """fn might_panic(x: i64) -> i64 {
    assert_eq(x, 1)
    return x
}
fn apply_safe(x: i64, f: @no_panic fn(i64) -> i64) -> i64 { return f(x) }
fn bad() -> i64 {
    let cb = |v: i64| -> i64 { return might_panic(v) }
    return apply_safe(2, cb)
}
""",
            "E0239",
            "might_panic",
        )

    # ── 3. Cross-Package `PkgExports` Propagation of All 5 Lattice Bits ───────

    def test_cross_package_5d_lattice_export_and_enforcement(self) -> None:
        provider = """package provider
import std.mem.{UnsafeCell}

pub fn do_io() -> i64 {
    println("xpkg io")
    return 1
}

pub fn do_panic(x: i64) -> i64 {
    assert(x > 0)
    return x
}

pub fn do_alloc(a: String) -> String {
    return a + "!"
}

pub fn do_suspend() -> i64 {
    return select { tick_ns(0) => 1 }
}

pub fn do_impure(c: UnsafeCell[i64]) -> void {
    c.set(9)
}

pub fn clean_add(a: i64, b: i64) -> i64 {
    return a + b
}
"""
        for label, consumer_body, expected_code in (
            ("no_io", "@no_io\nfn bad() -> i64 { return do_io() }", "E0238"),
            ("no_panic", "@no_panic\nfn bad() -> i64 { return do_panic(1) }", "E0239"),
            ("no_alloc", "@no_alloc\nfn bad(s: String) -> String { return do_alloc(s) }", "E0219"),
            ("no_suspend", "@no_suspend\nfn bad() -> i64 { return do_suspend() }", "E0971"),
            ("pure", "import std.mem.{UnsafeCell}\n@pure\nfn bad(c: UnsafeCell[i64]) -> void { do_impure(c) }", "E0209"),
        ):
            with self.subTest(dim=label):
                cons = f"""package consumer
import provider.{{do_io, do_panic, do_alloc, do_suspend, do_impure, clean_add}}
{consumer_body}
"""
                res = run_pair_check(provider, cons)
                combined = res.stdout + "\n" + res.stderr
                self.assertNotEqual(res.returncode, 0, f"{label}: expected {expected_code}, got rc=0:\n{combined}")
                self.assertIn(f"[{expected_code}]", combined, f"{label}: missing {expected_code}:\n{combined}")

        clean_cons = """package consumer
import provider.{clean_add}
@no_io
@no_panic
@no_alloc
@no_suspend
@pure
fn ok(a: i64, b: i64) -> i64 { return clean_add(a, b) }
"""
        res = run_pair_check(provider, clean_cons)
        self.assertEqual(res.returncode, 0, f"expected clean cross-pkg check to pass:\n{res.stdout}\n{res.stderr}")

    # ── 4. Whole-Lattice `@effects_of(cb)` + Trait Method Support ─────────────

    def test_effects_of_5d_polymorphism_free_fn(self) -> None:
        self.assert_passes(
            """@effects_of(cb)
pub fn transform[T](x: T, cb: fn(T) -> T) -> T {
    return cb(x)
}

@no_io
@no_panic
@no_alloc
@no_suspend
@pure
fn clean_use(x: i64) -> i64 {
    return transform[i64](x, |v| v * 2)
}

fn dirty_use(x: i64) -> i64 {
    return transform[i64](x, |v| {
        assert(v >= 0)
        println("dirty")
        let _s = "a" + "b"
        return v + 1
    })
}

fn main() -> i64 {
    assert_eq(clean_use(21), 42)
    return 0
}
""",
            execute=True,
        )
        # Violating `@no_io` through `@effects_of`
        self.assert_fails_with(
            """@effects_of(cb)
fn transform(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
@io
fn log_val(x: i64) -> i64 { return x }
@no_io
fn bad(x: i64) -> i64 { return transform(x, |v| log_val(v)) }
""",
            "E0238",
            "log_val",
        )
        # Violating `@no_panic` through `@effects_of`
        self.assert_fails_with(
            """@effects_of(cb)
fn transform(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
fn check_val(x: i64) -> i64 { assert(x > 0); return x }
@no_panic
fn bad(x: i64) -> i64 { return transform(x, |v| check_val(v)) }
""",
            "E0239",
            "check_val",
        )

    def test_trait_effects_of_positive_and_caller_enforcement(self) -> None:
        # Clean trait impl passes under all 5 restrictions and executes!
        self.assert_passes(
            """pub trait CollectionOps {
    @effects_of(f)
    fn for_each(self, f: fn(i64) -> i64) -> i64
}

struct Pair { a: i64, b: i64 }

impl CollectionOps for Pair {
    fn for_each(self, f: fn(i64) -> i64) -> i64 {
        return f(self.a) + f(self.b)
    }
}

@no_io
@no_panic
@no_alloc
@no_suspend
@pure
fn sum_doubled(p: Pair) -> i64 {
    return p.for_each(|x| x * 2)
}

@no_io
@no_panic
@no_alloc
@no_suspend
@pure
fn generic_run[C: CollectionOps](c: C) -> i64 {
    return c.for_each(|x| x + 1)
}

fn dirty_caller(p: Pair) -> i64 {
    return p.for_each(|x| {
        println("side")
        return x
    })
}

fn main() -> i64 {
    let p = Pair { a: 10, b: 11 }
    assert_eq(sum_doubled(p), 42)
    assert_eq(generic_run[Pair](p), 23)
    return 0
}
""",
            execute=True,
        )
        # Passing a dirty callback to a clean trait `@effects_of` impl from restricted caller fails!
        self.assert_fails_with(
            """pub trait CollectionOps[T] {
    @effects_of(f)
    fn for_each(self, f: fn(T) -> T) -> T
}
struct Pair { a: i64, b: i64 }
impl CollectionOps[i64] for Pair {
    fn for_each(self, f: fn(i64) -> i64) -> i64 {
        return f(self.a) + f(self.b)
    }
}
fn io_cb(x: i64) -> i64 { println("io"); return x }
@no_io
fn bad(p: Pair) -> i64 {
    return p.for_each(|x| io_cb(x))
}
""",
            "E0238",
            "io_cb",
        )
        self.assert_fails_with(
            """pub trait CollectionOps[T] {
    @effects_of(f)
    fn for_each(self, f: fn(T) -> T) -> T
}
struct Pair { a: i64, b: i64 }
impl CollectionOps[i64] for Pair {
    fn for_each(self, f: fn(i64) -> i64) -> i64 {
        return f(self.a) + f(self.b)
    }
}
fn panic_cb(x: i64) -> i64 { assert(x > 0); return x }
@no_panic
fn bad(p: Pair) -> i64 {
    return p.for_each(|x| panic_cb(x))
}
""",
            "E0239",
            "panic_cb",
        )

    def test_trait_effects_of_rejects_dishonest_impl_sneaking_effects(self) -> None:
        base_trait = """pub trait CollectionOps[T] {
    @effects_of(f)
    fn for_each(self, f: fn(T) -> T) -> T
}
struct Bad { a: i64 }
"""
        cases = (
            ("alloc", 'let _s = "a" + "b"\n        return f(self.a)', "allocate"),
            ("io", 'println("sneak")\n        return f(self.a)', "I/O"),
            ("suspend", 'let _t = select { tick_ns(0) => 1 }\n        return f(self.a)', "suspend"),
            ("panic", 'assert(self.a > 0)\n        return f(self.a)', "panic"),
        )
        for label, body, expect_word in cases:
            with self.subTest(sneak=label):
                code = base_trait + f"""impl CollectionOps[i64] for Bad {{
    fn for_each(self, f: fn(i64) -> i64) -> i64 {{
        {body}
    }}
}}
"""
                self.assert_fails_with(code, "E0724", expect_word)

        # Sneaking `UnsafeCell.set` (impurity) in trait `@effects_of` impl
        self.assert_fails_with(
            """import std.mem.{UnsafeCell}
pub trait CollectionOps[T] {
    @effects_of(f)
    fn for_each(self, f: fn(T) -> T) -> T
}
struct BadCell { c: UnsafeCell[i64] }
impl CollectionOps[i64] for BadCell {
    fn for_each(self, f: fn(i64) -> i64) -> i64 {
        self.c.set(1)
        return f(self.c.get())
    }
}
""",
            "E0724",
            "UnsafeCell.set",
        )

    def test_trait_no_io_and_no_panic_impl_contract_conformance(self) -> None:
        self.assert_fails_with(
            """trait PureOp {
    @no_io
    fn run(self) -> i64
}
struct S { x: i64 }
impl PureOp for S {
    fn run(self) -> i64 { return self.x }
}
""",
            "E0724",
            "@no_io",
        )
        self.assert_fails_with(
            """trait SafeOp {
    @no_panic
    fn run(self) -> i64
}
struct S { x: i64 }
impl SafeOp for S {
    fn run(self) -> i64 { return self.x }
}
""",
            "E0724",
            "@no_panic",
        )

    # ── 5. Orthogonal Callback Capability Qualifiers (`scoped`/`send`/`sync`) ──

    def test_orthogonal_qualifiers_free_fn_composable_and_runtime(self) -> None:
        self.assert_passes(
            """@no_alloc
@no_io
@no_panic
fn add_ten(x: i64) -> i64 { return x + 10 }

fn run_scoped(x: i64, job: scoped fn(i64) -> i64) -> i64 {
    return job(x)
}

fn run_send(x: i64, job: send fn(i64) -> i64) -> i64 {
    return job(x)
}

fn run_sync(x: i64, job: sync fn(i64) -> i64) -> i64 {
    return job(x)
}

fn run_composed(x: i64, job: scoped sync @no_alloc @no_io @no_panic fn(i64) -> i64) -> i64 {
    return job(x)
}

fn main() -> i64 {
    let k: i64 = 5
    assert_eq(run_scoped(1, |v| v + k), 6)
    assert_eq(run_send(32, add_ten), 42)
    assert_eq(run_sync(10, |v| v + k), 15)
    assert_eq(run_composed(32, add_ten), 42)
    assert_eq(run_composed(10, |v| v + k), 15)
    return 0
}
""",
            execute=True,
        )

    def test_send_and_sync_reject_thread_bound_and_mut_captures(self) -> None:
        self.assert_fails_with(
            """@thread_bound
struct LocalOnly { v: i64 }
fn run_send(job: send fn() -> i64) -> i64 { return job() }
fn bad() -> i64 {
    let lo = LocalOnly { v: 7 }
    return run_send(|| lo.v)
}
""",
            "E0729",
        )
        self.assert_fails_with(
            """@thread_bound
struct LocalOnly { v: i64 }
fn run_sync(job: sync fn() -> i64) -> i64 { return job() }
fn bad() -> i64 {
    let lo = LocalOnly { v: 7 }
    return run_sync(|| lo.v)
}
""",
            "E0729",
        )
        # Mutable capture is exclusive (!Send, !Sync)
        self.assert_fails_with(
            """fn run_sync(job: sync fn() -> i64) -> i64 { return job() }
fn bad() -> i64 {
    let mut n: i64 = 0
    return run_sync(|| { n = n + 1; return n })
}
""",
            "E0729",
        )

    def test_scoped_fn_escape_rejected_with_e0933(self) -> None:
        # 1. Return `scoped fn` from function
        self.assert_fails_with(
            """fn bad_ret(cb: scoped fn(i64) -> i64) -> fn(i64) -> i64 {
    return cb
}
""",
            "E0933",
        )
        # 2. Store `scoped fn` in struct field
        self.assert_fails_with(
            """struct Hold { f: fn(i64) -> i64 }
fn bad_store(cb: scoped fn(i64) -> i64) -> Hold {
    return Hold { f: cb }
}
""",
            "E0933",
        )
        # 3. Forward `scoped fn` to non-scoped parameter
        self.assert_fails_with(
            """fn sink(f: fn(i64) -> i64) -> i64 { return f(1) }
fn bad_pass(cb: scoped fn(i64) -> i64) -> i64 {
    return sink(cb)
}
""",
            "E0933",
        )
        # 4. Capture `scoped fn` in escaping closure passed to non-scoped sink
        self.assert_fails_with(
            """fn sink(f: fn(i64) -> i64) -> i64 { return f(1) }
fn bad_cap(cb: scoped fn(i64) -> i64) -> i64 {
    return sink(|x| cb(x))
}
""",
            "E0933",
        )
        # 5. Tail-expression return of `scoped fn` (no `return` keyword)
        self.assert_fails_with(
            """fn bad_tail(cb: scoped fn(i64) -> i64) -> fn(i64) -> i64 {
    cb
}
""",
            "E0933",
        )
        # 6. Escape `scoped fn` via Option / Tuple / Array wrappers
        self.assert_fails_with(
            """fn bad_opt(cb: scoped fn(i64) -> i64) -> Option[fn(i64) -> i64] {
    return Some(cb)
}
""",
            "E0933",
        )
        self.assert_fails_with(
            """fn bad_tup(cb: scoped fn(i64) -> i64) -> (fn(i64) -> i64, i64) {
    return (cb, 1)
}
""",
            "E0933",
        )
        self.assert_fails_with(
            """fn bad_arr(cb: scoped fn(i64) -> i64) -> [fn(i64) -> i64; 1] {
    return [cb]
}
""",
            "E0933",
        )

    def test_qualifiers_on_methods_traits_and_forwarding_wrappers(self) -> None:
        # Positive: inherent method, trait method (concrete, generic, dyn), and higher-order wrappers
        self.assert_passes(
            """trait Executor {
    fn run(self, x: i64, job: scoped send sync @no_alloc @no_suspend fn(i64) -> i64) -> i64
}

struct Worker { bias: i64 }

impl Worker {
    fn run_inherent(self, x: i64, job: scoped send @no_suspend fn(i64) -> i64) -> i64 {
        return self.bias + job(x)
    }
}

impl Executor for Worker {
    fn run(self, x: i64, job: scoped send sync @no_alloc @no_suspend fn(i64) -> i64) -> i64 {
        return self.bias + job(x)
    }
}

fn inner_scoped_sync(x: i64, cb: scoped sync @no_suspend fn(i64) -> i64) -> i64 {
    return cb(x)
}

fn wrap_direct(x: i64, cb: scoped sync @no_suspend fn(i64) -> i64) -> i64 {
    return inner_scoped_sync(x, cb)
}

fn wrap_closure(x: i64, cb: scoped sync @no_suspend fn(i64) -> i64) -> i64 {
    return inner_scoped_sync(x, |v| cb(v + 1))
}

fn run_generic[E: Executor](e: E, x: i64, cb: scoped send sync @no_alloc @no_suspend fn(i64) -> i64) -> i64 {
    return e.run(x, cb)
}

fn run_generic_sync_slice[T: Sync](items: []T, f: scoped sync @no_suspend fn(i64) -> i64) -> i64 {
    return inner_scoped_sync(0, |_| f(items.len()))
}

fn main() -> i64 {
    let w = Worker { bias: 2 }
    assert_eq(w.run_inherent(40, |v| v), 42)
    assert_eq(w.run(20, |v| v * 2), 42)
    assert_eq(run_generic[Worker](w, 20, |v| v * 2), 42)
    assert_eq(wrap_direct(41, |v| v + 1), 42)
    assert_eq(wrap_closure(40, |v| v + 1), 42)
    let arr: [i64; 3] = [1, 2, 3]
    assert_eq(run_generic_sync_slice[i64](arr, |n| n * 14), 42)
    let w2 = Worker { bias: 1 }
    let dw: dyn Executor = w2
    assert_eq(dw.run(41, |v| v), 42)
    return 0
}
""",
            execute=True,
        )

        # Negative 1: Wrapper forwarding plain `fn` to `send fn` (direct & via closure)
        self.assert_fails_with(
            """fn target(cb: send fn(i64) -> i64) -> i64 { return cb(1) }
fn bad_wrap(cb: fn(i64) -> i64) -> i64 { return target(cb) }
""",
            "E0729",
        )
        self.assert_fails_with(
            """fn target(cb: send fn(i64) -> i64) -> i64 { return cb(1) }
fn bad_wrap(cb: fn(i64) -> i64) -> i64 { return target(|x| cb(x)) }
""",
            "E0729",
        )
        # Negative 2: `send` and `sync` are orthogonal (`send fn` cannot satisfy `sync fn`)
        self.assert_fails_with(
            """fn target(cb: sync fn(i64) -> i64) -> i64 { return cb(1) }
fn bad_wrap(cb: send fn(i64) -> i64) -> i64 { return target(cb) }
""",
            "E0729",
        )
        # Negative 3: Trait impl dropping `send` qualifier rejected with E0724
        self.assert_fails_with(
            """trait Executor {
    fn run(self, job: send fn() -> i64) -> i64
}
struct W { v: i64 }
impl Executor for W {
    fn run(self, job: fn() -> i64) -> i64 { return job() }
}
""",
            "E0724",
        )
        # Negative 5: Unconstrained generic T slice captured into `sync fn`
        self.assert_fails_with(
            """fn run_sync(cb: scoped sync @no_suspend fn(i64) -> i64) -> i64 { return cb(0) }
fn bad_generic[T](items: []T) -> i64 {
    return run_sync(|_| items.len())
}
""",
            "E0729",
        )
        # Negative 6: `dyn Trait` with `@effects_of(f)` enforces caller's `@no_io`
        self.assert_fails_with(
            """pub trait RunDyn {
    @effects_of(f)
    fn apply(self, f: fn(i64) -> i64) -> i64
}
struct S { x: i64 }
impl RunDyn for S {
    fn apply(self, f: fn(i64) -> i64) -> i64 { return f(self.x) }
}
fn io_cb(x: i64) -> i64 { println("dyn_io"); return x }
@no_io
fn bad_dyn(r: dyn RunDyn) -> i64 { return r.apply(io_cb) }
""",
            "E0238",
            "io_cb",
        )
        # Negative 4: Generic trait & dyn trait calls reject non-Send closure
        self.assert_fails_with(
            """@thread_bound
struct LocalOnly { v: i64 }
trait Executor {
    fn run(self, job: send fn() -> i64) -> i64
}
fn go[E: Executor](e: E) -> i64 {
    let lo = LocalOnly { v: 1 }
    return e.run(|| lo.v)
}
""",
            "E0729",
        )
        self.assert_fails_with(
            """@thread_bound
struct LocalOnly { v: i64 }
trait Executor {
    fn run(self, job: send fn() -> i64) -> i64
}
fn go(e: dyn Executor) -> i64 {
    let lo = LocalOnly { v: 1 }
    return e.run(|| lo.v)
}
""",
            "E0729",
        )

    def test_legacy_callback_annotations_desugar_with_deprecation_warning(self) -> None:
        # Backward compatibility: legacy `@callback_send` / `@callback_sync` / `@scoped`
        # still compile and execute cleanly while emitting non-breaking W0921 migration warning.
        res = self.assert_passes(
            """@scoped(job)
@callback_send(job)
@callback_sync(job)
fn run_legacy(x: i64, job: fn(i64) -> i64) -> i64 {
    return job(x)
}

fn main() -> i64 {
    assert_eq(run_legacy(41, |v| v + 1), 42)
    return 0
}
""",
            execute=True,
        )
        chk = run_check(
            """@scoped(job)
@callback_send(job)
@callback_sync(job)
fn run_legacy(x: i64, job: fn(i64) -> i64) -> i64 {
    return job(x)
}
"""
        )
        combined = chk.stdout + "\n" + chk.stderr
        self.assertEqual(chk.returncode, 0, combined)
        self.assertIn("[W0921]", combined)
        self.assertIn("send fn(...)", combined)
        self.assertIn("sync fn(...)", combined)
        self.assertIn("scoped fn(...)", combined)

        # Desugared legacy `@callback_send` still enforces `Send`
        self.assert_fails_with(
            """@thread_bound
struct LocalOnly { v: i64 }
@callback_send(job)
fn run_legacy(job: fn() -> i64) -> i64 { return job() }
fn bad() -> i64 {
    let lo = LocalOnly { v: 3 }
    return run_legacy(|| lo.v)
}
""",
            "E0729",
        )
        # Desugared legacy `@scoped` still prevents escape
        self.assert_fails_with(
            """@scoped(job)
fn bad_escape(job: fn() -> i64) -> fn() -> i64 {
    return job
}
""",
            "E0933",
        )

    def test_no_suspend_callback_contract_fn_closure_field_and_wrapper(self) -> None:
        # Direct suspending fn item
        self.assert_fails_with(
            """fn do_susp() -> i64 { return select { tick_ns(0) => 1 } }
@no_suspend
fn run_ns(f: @no_suspend fn() -> i64) -> i64 { return f() }
fn bad() -> i64 { return run_ns(do_susp) }
""",
            "E0971",
            "do_susp",
        )
        # Local suspending closure
        self.assert_fails_with(
            """fn do_susp() -> i64 { return select { tick_ns(0) => 1 } }
@no_suspend
fn run_ns(f: @no_suspend fn() -> i64) -> i64 { return f() }
fn bad() -> i64 {
    let cb = || do_susp()
    return run_ns(cb)
}
""",
            "E0971",
        )
        # Struct field with `@no_suspend fn`
        self.assert_fails_with(
            """fn do_susp() -> i64 { return select { tick_ns(0) => 1 } }
struct H { cb: @no_suspend fn() -> i64 }
fn bad() -> H { return H { cb: do_susp } }
""",
            "E0971",
        )
        # Opaque forwarding wrapper `fn()` -> `@no_suspend fn()`
        self.assert_fails_with(
            """@no_suspend
fn run_ns(f: @no_suspend fn() -> i64) -> i64 { return f() }
fn sneaky(f: fn() -> i64) -> i64 { return run_ns(f) }
""",
            "E0971",
        )

    def test_impl_block_effect_annotations_and_default_trait_effects_of(self) -> None:
        # `impl`-level `@no_io/@no_panic/@no_alloc/@pure` must be enforced on method bodies
        self.assert_fails_with(
            """pub trait SafeTrait {
    @no_io
    @no_panic
    @no_alloc
    @pure
    fn run(self) -> i64
}
struct S { x: i64 }
@no_io
@no_panic
@no_alloc
@pure
impl SafeTrait for S {
    fn run(self) -> i64 {
        println("sneak")
        return self.x
    }
}
""",
            "E0238",
        )
        self.assert_fails_with(
            """struct S { x: i64 }
@no_panic
impl S {
    fn bad(self) -> i64 {
        assert(false)
        return self.x
    }
}
""",
            "E0239",
        )
        # Default trait method with `@effects_of(f)` must enforce impl conformance (E0724)
        self.assert_fails_with(
            """pub trait Ops {
    @effects_of(f)
    fn run(self, f: fn(i64) -> i64) -> i64 {
        assert(false)
        return f(1)
    }
}
struct S { x: i64 }
impl Ops for S {}
""",
            "E0724",
        )
        # Positive: calling `@effects_of(f)` trait method via `dyn Trait` under `@no_suspend` with clean callback
        self.assert_passes(
            """pub trait Ops {
    @effects_of(f)
    fn run(self, f: fn(i64) -> i64) -> i64
}
struct S { x: i64 }
impl Ops for S {
    fn run(self, f: fn(i64) -> i64) -> i64 { return f(self.x) }
}
@no_suspend
fn caller(ops: dyn Ops) -> i64 { return ops.run(|v| v + 1) }
fn main() -> i64 {
    let s = S { x: 41 }
    let d: dyn Ops = s
    assert_eq(caller(d), 42)
    return 0
}
""",
            execute=True,
        )

    def test_scoped_compound_enum_generic_extern_and_pkg_spoof_rejected(self) -> None:
        # Compound `Option[scoped fn]` escape
        self.assert_fails_with(
            """fn bad(cb: scoped fn(i64) -> i64) -> Option[scoped fn(i64) -> i64] {
    return Some(cb)
}
""",
            "E0933",
        )
        # Single-payload enum ctor escape
        self.assert_fails_with(
            """enum Holder { Wrap(fn(i64) -> i64) }
fn bad(cb: scoped fn(i64) -> i64) -> Holder {
    return Holder.Wrap(cb)
}
""",
            "E0933",
        )
        # Compound capture `(cb, 1)` into escaping closure
        self.assert_fails_with(
            """fn sink(f: fn(i64) -> i64) -> i64 { return f(1) }
fn bad(cb: scoped fn(i64) -> i64) -> i64 {
    let p = (cb, 1)
    return sink(|x| (p.0)(x))
}
""",
            "E0933",
        )
        # Generic wrapper `fn wrap[T](x: T) -> Box[T]` cannot accept `scoped fn`
        self.assert_fails_with(
            """struct Box[T] { v: T }
fn wrap[T](x: T) -> Box[T] { return Box { v: x } }
fn bad(cb: scoped fn(i64) -> i64) -> Box[scoped fn(i64) -> i64] {
    return wrap(cb)
}
""",
            "E0933",
        )
        # Spoofed `package std.task` cannot bypass `E0933`
        self.assert_fails_with(
            """package std.task
fn bad(cb: scoped fn(i64) -> i64) -> fn(i64) -> i64 {
    return cb
}
""",
            "E0933",
        )

    def test_send_sync_spawn_compound_generic_and_impl_bound_isolation(self) -> None:
        # Plain `fn()` wrapped in tuple cannot satisfy `send fn()`
        self.assert_fails_with(
            """fn run_send(job: send fn() -> i64) -> i64 { return job() }
fn bad(cb: fn() -> i64) -> i64 {
    let p = (cb, 1)
    return run_send(|| (p.0)())
}
""",
            "E0729",
        )
        # Plain `fn()` passed directly to `spawn` rejected with E0945
        self.assert_fails_with(
            """fn bad(cb: fn() -> void) -> void {
    let _ = spawn(cb)
}
""",
            "E0945",
        )
        # Instantiated generic struct with `@thread_bound` field rejected for `send fn`
        self.assert_fails_with(
            """@thread_bound
struct LocalOnly { v: i64 }
struct GenericWrap[T] { x: T, lo: LocalOnly }
fn run_send(job: send fn() -> i64) -> i64 { return job() }
fn bad() -> i64 {
    let w = GenericWrap[i64] { x: 1, lo: LocalOnly { v: 7 } }
    return run_send(|| w.lo.v)
}
""",
            "E0729",
        )
        # Sibling `impl[T: Sync] Box[T]` cannot leak `Sync` bound into unconstrained `impl[T] Box[T]`
        self.assert_fails_with(
            """struct Box[T] { v: T }
impl[T: Sync] Box[T] {
    fn sync_ok(self) -> i64 { return 1 }
}
fn run_sync(job: sync fn() -> i64) -> i64 { return job() }
impl[T] Box[T] {
    fn bad(self, items: []T) -> i64 {
        return run_sync(|| items.len())
    }
}
""",
            "E0729",
        )

    def test_parser_sync_send_scoped_type_alias_before_fn_decl(self) -> None:
        self.assert_passes(
            """struct sync { v: i64 }
type MySync = sync
fn main() -> i64 {
    let s: MySync = sync { v: 42 }
    assert_eq(s.v, 42)
    return 0
}
""",
            execute=True,
        )

    def test_round2_scoped_outer_capture_closure_tail_and_generic_slice_markers(self) -> None:
        # Outer mut local capture assignment cannot escape `scoped fn` (E0933)
        self.assert_fails_with(
            """fn run_with_scoped(mut f: scoped mut fn(scoped fn(i64) -> i64) -> void) -> void {
    let x: i64 = 42
    f(|v| v + x)
}
fn uaf_escape() -> i64 {
    let mut slot: Option[scoped fn(i64) -> i64] = None
    run_with_scoped(|cb| { slot = Some(cb) })
    return match slot { Some(g) => g(1), None => 0 }
}
""",
            "E0933",
        )
        # Closure tail expression returning `scoped fn` rejected with E0933
        self.assert_fails_with(
            """fn bad() -> void {
    let f: fn(scoped fn(i64) -> i64) -> scoped fn(i64) -> i64 = |c| c
    let _ = f
}
""",
            "E0933",
        )
        # Generic struct/enum holding `[]T` requires `T: Sync` (not `T: Send`) to be `Send`
        self.assert_fails_with(
            """struct SliceWrap[T] { s: []T }
fn run_send(job: send fn() -> i64) -> i64 { return job() }
fn bad[T: Send](xs: []T) -> i64 {
    let w = SliceWrap[T] { s: xs }
    return run_send(|| w.s.len())
}
""",
            "E0729",
        )
        self.assert_fails_with(
            """enum SliceEnum[T] { Has([]T), Empty }
fn run_send(job: send fn() -> i64) -> i64 { return job() }
fn bad[T: Send](xs: []T) -> i64 {
    let e = SliceEnum[T].Has(xs)
    return run_send(|| match e { SliceEnum.Has(s) => s.len(), SliceEnum.Empty => 0 })
}
""",
            "E0729",
        )
        # Positive: generic `SliceWrap[T]` with `T: Sync` IS `Send`!
        self.assert_passes(
            """struct SliceWrap[T] { s: []T }
fn run_send(job: send fn() -> i64) -> i64 { return job() }
fn ok[T: Sync](xs: []T) -> i64 {
    let w = SliceWrap[T] { s: xs }
    return run_send(|| w.s.len())
}
fn main() -> i64 {
    let arr: [i64; 3] = [1, 2, 3]
    assert_eq(ok[i64](arr), 3)
    return 0
}
""",
            execute=True,
        )


if __name__ == "__main__":
    unittest.main()
