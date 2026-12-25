"""End-to-end compile-time verification of whole-call-graph SCC enforcement
for `@no_alloc` (E0219), `@pure` (E0209), closure effects, and `@effects_of`
higher-order effect polymorphism.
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
    with tempfile.TemporaryDirectory(prefix="kova_eff_scc_") as tmp:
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
        )


def run_exec(code: str, name: str = "probe_run.kova") -> subprocess.CompletedProcess[str]:
    kova = find_kova_bin()
    with tempfile.TemporaryDirectory(prefix="kova_eff_scc_run_") as tmp:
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
        )


class TestEffectSccNoAllocAndPure(unittest.TestCase):
    def assert_fails_with(self, code: str, expected_code: str, *substrings: str) -> None:
        res = run_check(code)
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, f"expected failure {expected_code}, got rc=0:\n{combined}")
        self.assertIn(f"[{expected_code}]", combined, f"missing [{expected_code}] in:\n{combined}")
        for sub in substrings:
            self.assertIn(sub, combined, f"missing {sub!r} in:\n{combined}")

    def assert_passes(self, code: str, execute: bool = False) -> None:
        res = run_exec(code) if execute else run_check(code)
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, f"expected success, got rc={res.returncode}:\n{combined}")

    # ── Direct & Transitive `@no_alloc` (E0219) ───────────────────────────────

    def test_no_alloc_direct_new(self) -> None:
        self.assert_fails_with(
            """struct Boxed { x: i64 }
@no_alloc
fn bad() -> void {
    let _b = new Boxed { x: 1 }
}
""",
            "E0219",
            "bad",
            "new allocation",
        )

    def test_no_alloc_direct_string_concat_and_template(self) -> None:
        self.assert_fails_with(
            """@no_alloc
fn bad_concat(a: String, b: String) -> String {
    return a + b
}
""",
            "E0219",
            "bad_concat",
            "string concatenation",
        )
        self.assert_fails_with(
            """@no_alloc
fn bad_tpl(n: i64) -> String {
    return f"n={n}"
}
""",
            "E0219",
            "bad_tpl",
            "string interpolation",
        )

    def test_no_alloc_direct_heap_containers(self) -> None:
        self.assert_fails_with(
            """import std.collections.{Vec}
@no_alloc
fn bad_push(mut v: Vec[i64]) -> void {
    v.push(42)
}
""",
            "E0219",
            "bad_push",
            "Vec.push",
        )
        self.assert_fails_with(
            """import std.bytes.{Bytes}
@no_alloc
fn bad_bytes() -> Bytes {
    return Bytes.with_capacity(16)
}
""",
            "E0219",
            "bad_bytes",
            "Bytes.with_capacity",
        )

    def test_no_alloc_extern_c_and_dishonest_malloc_guard(self) -> None:
        self.assert_fails_with(
            """extern "C" fn custom_alloc(n: i64) -> i64
@no_alloc
fn bad() -> i64 {
    return unsafe { custom_alloc(64) }
}
""",
            "E0219",
            "bad",
            "custom_alloc",
        )
        # Even if an extern allocator is dishonestly marked `@no_alloc`, reject it!
        self.assert_fails_with(
            """@no_alloc
extern "C" fn malloc(n: i64) -> i64
@no_alloc
fn bad() -> i64 {
    return unsafe { malloc(64) }
}
""",
            "E0219",
            "bad",
            "malloc",
        )

    def test_no_alloc_transitive_and_scc_cycle(self) -> None:
        self.assert_fails_with(
            """fn leaf(a: String) -> String { return a + "!" }
fn mid(a: String) -> String { return leaf(a) }
@no_alloc
fn entry(a: String) -> String { return mid(a) }
""",
            "E0219",
            "entry -> mid -> leaf -> string concatenation",
        )
        self.assert_fails_with(
            """struct Node { v: i64 }
fn scc_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return scc_b(n - 1)
}
fn scc_b(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return scc_c(n - 1)
}
fn scc_c(n: i64) -> i64 {
    if n == 1 { let _p = new Node { v: n } }
    return scc_a(n - 1)
}
@no_alloc
fn entry(n: i64) -> i64 { return scc_a(n) }
""",
            "E0219",
            "entry -> scc_a -> scc_b -> scc_c -> new allocation",
        )

    def test_no_alloc_escaping_capturing_closure(self) -> None:
        self.assert_fails_with(
            """@no_alloc
fn make_adder(k: i64) -> fn(i64) -> i64 {
    return move |x: i64| -> i64 { return x + k }
}
""",
            "E0219",
            "make_adder",
            "escaping closure capture",
        )

    def test_no_alloc_cannot_trust_annotated_kova_callee_body(self) -> None:
        # Both inner (dishonestly marked `@no_alloc`) and outer must fail!
        self.assert_fails_with(
            """@no_alloc
fn dishonest() -> String {
    return "a" + "b"
}
@no_alloc
fn outer() -> String {
    return dishonest()
}
""",
            "E0219",
            "dishonest",
            "outer",
        )

    # ── Direct & Transitive `@pure` (E0209) ───────────────────────────────────

    def test_pure_direct_and_transitive_println(self) -> None:
        self.assert_fails_with(
            """fn leaf() -> void { println("side effect") }
fn mid() -> void { leaf() }
@pure
fn bad_pure() -> void { mid() }
""",
            "E0209",
            "bad_pure -> mid -> leaf -> println",
        )

    def test_pure_scc_cycle_impure(self) -> None:
        self.assert_fails_with(
            """fn p_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return p_b(n - 1)
}
fn p_b(n: i64) -> i64 {
    if n == 1 { eprintln("boom") }
    return p_a(n - 1)
}
@pure
fn entry(n: i64) -> i64 { return p_a(n) }
""",
            "E0209",
            "entry -> p_a -> p_b -> eprintln",
        )

    def test_pure_unsafe_cell_mutation_and_extern_c(self) -> None:
        self.assert_fails_with(
            """import std.mem.{UnsafeCell}
@pure
fn bad_cell(c: UnsafeCell[i64]) -> void {
    c.set(99)
}
""",
            "E0209",
            "bad_cell",
            "UnsafeCell.set",
        )
        self.assert_fails_with(
            """extern "C" fn external_side_effect() -> i64
@pure
fn bad_ext() -> i64 {
    return unsafe { external_side_effect() }
}
""",
            "E0209",
            "bad_ext",
            "external_side_effect",
        )
        # Even if marked `@pure`, nondeterministic externs like `rand` must be rejected!
        self.assert_fails_with(
            """@pure
extern "C" fn rand() -> i32
@pure
fn bad_rand() -> i32 {
    return unsafe { rand() }
}
""",
            "E0209",
            "bad_rand",
            "rand",
        )

    def test_pure_allows_local_let_mut_and_math(self) -> None:
        self.assert_passes(
            """import std.math
@pure
@no_alloc
fn compute(n: i64) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < n {
        sum = sum + i
        i += 1
    }
    let s = (0.5).sin()
    let c = (0.5).cos()
    let _m = (s * s + c * c).sqrt()
    return sum
}
fn main() -> i64 {
    assert_eq(compute(5), 10)
    return 0
}
""",
            execute=True,
        )

    # ── Closure `@no_alloc` & `@pure` Violations ──────────────────────────────

    def test_closure_direct_and_transitive_no_alloc_and_pure(self) -> None:
        self.assert_fails_with(
            """fn takes_no_alloc(f: @no_alloc fn(i64) -> i64) -> i64 { return f(1) }
fn alloc_helper(x: i64) -> i64 {
    let _s = "a" + "b"
    return x
}
fn main() -> i64 {
    return takes_no_alloc(|v| alloc_helper(v))
}
""",
            "E0219",
            "alloc_helper",
        )
        # Closure stored in a local variable and then passed to `@no_alloc fn`
        self.assert_fails_with(
            """fn takes_no_alloc(f: @no_alloc fn(i64) -> i64) -> i64 { return f(1) }
fn alloc_helper(x: i64) -> i64 {
    let _s = "a" + "b"
    return x
}
fn main() -> i64 {
    let cb = |v: i64| -> i64 { return alloc_helper(v) }
    return takes_no_alloc(cb)
}
""",
            "E0219",
            "alloc_helper",
        )
        self.assert_fails_with(
            """fn takes_pure(f: @pure fn(i64) -> i64) -> i64 { return f(1) }
fn impure_helper(x: i64) -> i64 {
    println("log")
    return x
}
fn main() -> i64 {
    return takes_pure(|v| impure_helper(v))
}
""",
            "E0209",
            "impure_helper",
        )

    # ── Real `@effects_of` Higher-Order Polymorphism ──────────────────────────

    def test_effects_of_polymorphism_no_poisoning_and_rejection(self) -> None:
        # Clean caller + allocating caller sharing the same `@effects_of` HOF must pass!
        self.assert_passes(
            """@effects_of(cb)
pub fn map_val[T](x: T, cb: fn(T) -> T) -> T {
    return cb(x)
}
@no_alloc
@pure
fn clean_caller(x: i64) -> i64 {
    return map_val[i64](x, |v| v + 1)
}
fn dirty_caller(x: i64) -> i64 {
    return map_val[i64](x, |v| {
        let s = "x" + "y"
        println(s)
        return v + 2
    })
}
fn main() -> i64 {
    assert_eq(clean_caller(41), 42)
    return 0
}
""",
            execute=True,
        )
        # Passing an allocating closure to `@effects_of` from `@no_alloc` must fail E0219!
        self.assert_fails_with(
            """@effects_of(cb)
pub fn map_val[T](x: T, cb: fn(T) -> T) -> T {
    return cb(x)
}
fn alloc_leaf(x: i64) -> i64 {
    let _s = "a" + "b"
    return x
}
@no_alloc
fn bad_caller(x: i64) -> i64 {
    return map_val[i64](x, |v| alloc_leaf(v))
}
""",
            "E0219",
            "bad_caller",
            "alloc_leaf",
        )
        # Passing an impure closure to `@effects_of` from `@pure` must fail E0209!
        self.assert_fails_with(
            """@effects_of(cb)
pub fn map_val[T](x: T, cb: fn(T) -> T) -> T {
    return cb(x)
}
fn print_leaf(x: i64) -> i64 {
    println("impure")
    return x
}
@pure
fn bad_pure_caller(x: i64) -> i64 {
    return map_val[i64](x, |v| print_leaf(v))
}
""",
            "E0209",
            "bad_pure_caller",
            "print_leaf",
        )

    # ── Hardening Regressions (Review Blockers #1-#5) ─────────────────────────

    def test_closure_type_overstamping_blocked_across_mut_tuple_struct_array_opt_if(self) -> None:
        # 1a. `let mut cb = |x| alloc_h(impure_h(x)); cb(1)` inside `@no_alloc @pure`
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn impure_h(x: i64) -> i64 { println("x"); return x }
@no_alloc
@pure
fn bad() -> i64 {
    let mut cb = |x: i64| -> i64 { return alloc_h(impure_h(x)) }
    return cb(1)
}
""",
            "E0219",
            "alloc_h",
        )
        # 1b. `let mut cb = ...; takes_strict(cb)`
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn takes_strict(f: @no_alloc fn(i64) -> i64) -> i64 { return f(1) }
fn bad() -> i64 {
    let mut cb = |x: i64| -> i64 { return alloc_h(x) }
    return takes_strict(cb)
}
""",
            "E0219",
            "alloc_h",
        )
        # 1c. `let mut cb = ...; map_val(1, cb)` (`@effects_of`)
        self.assert_fails_with(
            """@effects_of(cb)
fn map_val(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
@no_alloc
fn bad() -> i64 {
    let mut cb = |x: i64| -> i64 { return alloc_h(x) }
    return map_val(1, cb)
}
""",
            "E0219",
            "alloc_h",
        )
        # 1d. Tuple-projected closure `(p.0)(1)`
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
@no_alloc
fn bad() -> i64 {
    let p = (|x: i64| -> i64 { return alloc_h(x) }, 0)
    return (p.0)(1)
}
""",
            "E0219",
            "alloc_h",
        )
        # 1e. Struct field / array / Option / if coercion to `@no_alloc fn`
        self.assert_fails_with(
            """struct Holder { f: @no_alloc fn(i64) -> i64 }
fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad() -> Holder {
    let cb = |x: i64| -> i64 { return alloc_h(x) }
    return Holder { f: cb }
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad() -> Option[@no_alloc fn(i64) -> i64] {
    let cb = |x: i64| -> i64 { return alloc_h(x) }
    return Some(cb)
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad(flag: bool) -> @no_alloc fn(i64) -> i64 {
    let cb = |x: i64| -> i64 { return alloc_h(x) }
    let r: @no_alloc fn(i64) -> i64 = if flag { cb } else { cb }
    return r
}
""",
            "E0219",
            "alloc_h",
        )

    def test_capturing_closure_passed_to_effects_of_rejected_in_no_alloc(self) -> None:
        # Matches PIR `h2c_closure_may_escape` (CBPIR_OP_NEW for capturing closure passed to non-par fn)
        self.assert_fails_with(
            """@effects_of(cb)
fn apply(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
@no_alloc
fn bad(k: i64, x: i64) -> i64 {
    return apply(x, |v| v + k)
}
""",
            "E0219",
            "escaping closure capture",
        )

    def test_string_plus_eq_rejected_in_no_alloc(self) -> None:
        self.assert_fails_with(
            """@no_alloc
fn bad(mut s: String) -> String {
    s += "world"
    return s
}
""",
            "E0219",
            "string concatenation (+=)",
        )

    def test_select_rejected_in_pure_and_no_alloc(self) -> None:
        self.assert_fails_with(
            """@pure
fn bad_pure_select() -> i64 {
    return select { tick_ns(0) => 1 }
}
""",
            "E0209",
            "select",
        )
        self.assert_fails_with(
            """@no_alloc
fn bad_noalloc_select() -> i64 {
    return select { tick_ns(0) => 1 }
}
""",
            "E0219",
            "select",
        )

    def test_drop_nested_generic_move_param_and_closure_locals(self) -> None:
        # 5a. Nested struct field Drop
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
        println("drop")
    }
}
@unique
struct Wrapper { inner: Inner }
@no_alloc
@pure
fn bad_nested() -> i64 {
    let w = Wrapper { inner: Inner { x: 1 } }
    return w.inner.x
}
""",
            "E0219",
            "Inner.drop",
        )
        # 5b. Monomorphized generic Drop (`MyBox$Drop.drop$m$i64`)
        self.assert_fails_with(
            """@unique
struct MyBox[T] { val: T }
impl[T] Drop for MyBox[T] {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn bad_generic_drop() -> i64 {
    let b = MyBox[i64] { val: 7 }
    return b.val
}
""",
            "E0219",
            "drop",
        )
        # 5c. Owned `move` param Drop
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn bad_move_param(move v: Inner) -> i64 {
    return v.x
}
""",
            "E0219",
            "Inner.drop",
        )
        # 5d. Closure-body local Drop attached to closure's `lifted_fn_id`
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
fn takes_strict(f: @no_alloc fn(i64) -> i64) -> i64 { return f(1) }
fn bad_closure_drop() -> i64 {
    return takes_strict(|v| {
        let i = Inner { x: v }
        return i.x
    })
}
""",
            "E0219",
            "Inner.drop",
        )

    def test_multibranch_closure_and_compound_cb_coercions(self) -> None:
        # Round-2 Blocker #1A: multi-branch if/match/effects_of with distinct closures
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
@no_alloc
@pure
fn bad(flag: bool) -> i64 {
    let ok = |x: i64| -> i64 { return x + 1 }
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    return (if flag { ok } else { dirty })(1)
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
@no_alloc
@pure
fn bad(n: i64) -> i64 {
    let ok = |x: i64| -> i64 { return x + 1 }
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    let f = match n { 0 => ok, _ => dirty }
    return f(1)
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """@effects_of(cb)
fn map_val(x: i64, cb: fn(i64) -> i64) -> i64 { return cb(x) }
fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
@no_alloc
fn bad(flag: bool) -> i64 {
    let ok = |x: i64| -> i64 { return x + 1 }
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    return map_val(1, if flag { ok } else { dirty })
}
""",
            "E0219",
            "alloc_h",
        )
        # Round-2 Blocker #1B: BLOCK/IF/ORELSE/CATCH/tuple-destructuring cb_checks
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad(flag: bool) -> @no_alloc fn(i64) -> i64 {
    let ok = |x: i64| -> i64 { return x + 1 }
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    return if flag { ok } else { dirty }
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad(flag: bool) -> @no_alloc fn(i64) -> i64 {
    let ok = |x: i64| -> i64 { return x + 1 }
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    let r: @no_alloc fn(i64) -> i64 = if flag { ok } else { let _ = 1; dirty }
    return r
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn takes_strict(f: @no_alloc fn(i64) -> i64) -> i64 { return f(1) }
fn bad(flag: bool) -> i64 {
    let ok = |x: i64| -> i64 { return x + 1 }
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    return takes_strict(if flag { ok } else { dirty })
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad(opt: Option[@no_alloc fn(i64) -> i64]) -> @no_alloc fn(i64) -> i64 {
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    return opt orelse dirty
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad(res: Result[@no_alloc fn(i64) -> i64, i64]) -> @no_alloc fn(i64) -> i64 {
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    return res catch { dirty }
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad() -> @no_alloc fn(i64) -> i64 {
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    let (f, _): (@no_alloc fn(i64) -> i64, i64) = (dirty, 0)
    return f
}
""",
            "E0219",
            "alloc_h",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad(cond: bool) -> @no_alloc fn(i64) -> i64 {
    let mut g = |x: i64| -> i64 { return x }
    if cond {
        g = |x: i64| -> i64 { return alloc_h(x) }
    }
    let f: @no_alloc fn(i64) -> i64 = g
    return f
}
""",
            "E0219",
        )
        self.assert_fails_with(
            """fn alloc_h(x: i64) -> i64 { let _s = "a" + "b"; return x }
fn bad() -> @no_alloc fn(i64) -> i64 {
    let dirty = |x: i64| -> i64 { return alloc_h(x) }
    let p = (dirty, 0)
    let (f, _): (@no_alloc fn(i64) -> i64, i64) = p
    return f
}
""",
            "E0219",
            "alloc_h",
        )

    def test_wildcard_drop_enforced(self) -> None:
        # Round-2 Blocker #2: `let _ = Inner { ... }` and `let (_, a) = (Inner { ... }, 2)`
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
        println("drop")
    }
}
@no_alloc
@pure
fn bad_wild() -> void {
    let _ = Inner { x: 1 }
}
""",
            "E0219",
            "Inner.drop",
        )
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
        println("drop")
    }
}
@no_alloc
@pure
fn bad_tup_wild() -> i64 {
    let (_, a) = (Inner { x: 1 }, 2)
    return a
}
""",
            "E0219",
            "Inner.drop",
        )

    def test_unconditional_move_param_no_spurious_drop_vs_conditional_drop(self) -> None:
        # Positive: Vec[Inner] pushes via `@no_alloc Vec.write(index, move value)` without
        # triggering spurious `Inner.drop` in `Vec.write`, and `@no_alloc` forwarding `move x`
        # unconditionally into `Some(move x)` compiles cleanly.
        self.assert_passes(
            """import std.collections.{Vec}
@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn wrap_inner(move x: Inner) -> Option[Inner] {
    return Some(move x)
}
fn main() -> void {
    let mut v = Vec[Inner].new()
    v.push(move Inner { x: 1 })
    let _o = wrap_inner(move Inner { x: 2 })
}
"""
        )
        # Negative: early return before move CAN drop `x`, so `@no_alloc` MUST reject it.
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn bad_early_ret(cond: bool, move x: Inner) -> Option[Inner] {
    if cond { return None }
    return Some(move x)
}
""",
            "E0219",
            "Inner.drop",
        )
        # Negative: discarding `Some(move x)` in expression statement drops the temporary!
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn bad_discard_temp(move x: Inner) -> void {
    Some(move x)
}
""",
            "E0219",
            "Inner.drop",
        )
        # Negative (Delta Blocker #2a): `drop(move x)` and `builtin.drop_in_place(move x)`
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
        println("drop")
    }
}
@no_alloc
@pure
fn bad_drop_builtin(move x: Inner) -> void {
    drop(move x)
}
""",
            "E0219",
            "Inner.drop",
        )
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
        println("drop")
    }
}
@no_alloc
@pure
fn bad_drop_in_place(move x: Inner) -> void {
    unsafe { builtin.drop_in_place(move x) }
}
""",
            "E0219",
            "Inner.drop",
        )
        # Negative (Delta Blocker #2b): borrowing temporary wrapper `Some(move x).is_some()` / `borrow_opt(Some(move x))`
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn borrow_opt(_o: Option[Inner]) -> bool { return true }
@no_alloc
fn bad_borrow_opt(move x: Inner) -> bool {
    return borrow_opt(Some(move x))
}
""",
            "E0219",
            "Inner.drop",
        )
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn bad_is_some(move x: Inner) -> bool {
    return Some(move x).is_some()
}
""",
            "E0219",
            "Inner.drop",
        )
        # Negative (Delta Blocker #2c): later sibling early-exit `(move x, r?)` / `Pair { a: move x, b: { if cond { return None }; 1 } }`
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@no_alloc
fn bad_late_try(r: Result[i64, i64], move x: Inner) -> Result[(Inner, i64), i64] {
    return Ok((move x, r?))
}
""",
            "E0219",
            "Inner.drop",
        )
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
@unique
struct Pair { a: Inner, b: i64 }
@no_alloc
fn bad_late_field_exit(cond: bool, move x: Inner) -> Option[Pair] {
    return Some(Pair { a: move x, b: { if cond { return None }; 1 } })
}
""",
            "E0219",
            "Inner.drop",
        )
        # Negative (Delta Blocker #3): early exit in `with (mem: ...)` header and template/new expr
        self.assert_fails_with(
            """import std.mem.{ArenaMgr}
@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        println("drop")
    }
}
@pure
fn bad_with_header(cond: bool, move x: Inner) -> Option[Inner] {
    return with (mem: { if cond { return None }; ArenaMgr.unbounded() }) { Some(move x) }
}
""",
            "E0209",
            "Inner.drop",
        )
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        println("drop")
    }
}
@pure
fn bad_template_exit(r: Result[i64, i64], move x: Inner) -> Result[Inner, i64] {
    let _s = f"val={r?}"
    return Ok(move x)
}
""",
            "E0209",
            "Inner.drop",
        )
        self.assert_fails_with(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        println("drop")
    }
}
@pure
fn bad_new_exit(cond: bool, move x: Inner) -> Option[Inner] {
    let _p = new { if cond { return None }; 1 }
    return Some(move x)
}
""",
            "E0209",
            "Inner.drop",
        )
        # Positive (Delta Blocker #1 & #4): method calls + unit enum ctors before unconditional move do NOT cause spurious E0219
        self.assert_passes(
            """@unique
struct Inner { x: i64 }
impl Drop for Inner {
    fn drop(move self) {
        let _s = "a" + "b"
    }
}
enum UnitE { A, B }
struct Helper { v: i64 }
impl Helper {
    @no_alloc
    fn m0(self) -> i64 { return self.v }
}
fn dummy_if(c: bool) -> i64 { if c { return 1 }; return 2 }
@no_alloc
fn ok_method_and_unit_enum(h: Helper, move x: Inner) -> Option[Inner] {
    let _e = UnitE.A
    let _v = h.m0()
    return Some(move x)
}
"""
        )


if __name__ == "__main__":
    unittest.main()
