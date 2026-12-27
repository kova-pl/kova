"""KOV-2139: Explicit Clone resolution, derive conditions & failure protocol tests.

Verifies:
- Distinction between valid independent deep copy, explicit shared handle (Arc / user
  shared handle), and non-cloneable resources
- Field-by-field @derive(Clone) construction strictly from proven field capabilities
  (including observable side effects of nested custom `impl Clone` fields on structs & enums)
- Prohibition against inferring Clone from same-named inherent methods, bit layout,
  BitwiseCopy, NoDrop, Send/Sync, or movability
- Generic definitions & instantiations (including `Self` substitution on `T: Clone`),
  cross-package imports, and dynamic erasure (`dyn Trait`)
- Clone side effects, failure protocol (rejecting fallible `impl Clone` disguised as
  infallible Copy/Clone; supporting explicit `TryClone` -> `Result[Self, E]`), and R26
  distinction between explicit Clone, domain-named custom copy, and language snapshot
  (ordinary argument passing NEVER invokes user Clone hooks)
- Coherence & fraudulent derive rejection (missing field capabilities, duplicate impls,
  conflicting inherent `clone` + `@derive(Clone)`, `@unique`, `impl Drop`)
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def compiler_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    for cand in (
        ROOT / "build" / "kov2138" / "kova.exe",
        ROOT / "build" / "kova.exe",
        ROOT / "build" / "kova",
    ):
        if cand.exists():
            return cand.resolve()
    return (ROOT / "build" / "kova").resolve()


class Kov2139ExplicitCloneTests(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_SOURCE_ROOT"] = str(ROOT)
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        return env

    def run_check(self, source: str, name: str = "case.kova") -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="kov2139-chk-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            return subprocess.run(
                [str(compiler_bin()), "check", str(src)],
                cwd=tmp,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=120,
            )

    def run_test(self, source: str, name: str = "case_test.kova") -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="kov2139-run-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            return subprocess.run(
                [str(compiler_bin()), "test", str(src)],
                cwd=tmp,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=180,
            )

    def run_check_files(
        self, files: dict[str, str], entry: str = "main.kova"
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="kov2139-multi-") as tmp:
            root = Path(tmp)
            for rel, content in files.items():
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8")
            return subprocess.run(
                [str(compiler_bin()), "check", str(root / entry)],
                cwd=tmp,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=120,
            )

    def assert_ok(self, res: subprocess.CompletedProcess[str], ctx: str = "") -> None:
        self.assertEqual(
            res.returncode,
            0,
            f"expected success ({ctx}), got rc={res.returncode}\n"
            f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )

    def assert_err(
        self,
        res: subprocess.CompletedProcess[str],
        code: str | None = None,
        ctx: str = "",
    ) -> None:
        out = res.stdout + res.stderr
        self.assertNotEqual(
            res.returncode,
            0,
            f"expected failure ({ctx}), got rc=0\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )
        if code is not None:
            self.assertIn(
                code,
                out,
                f"expected diagnostic {code} ({ctx}), got:\n{out}",
            )

    # ── 1. Independent Copy vs Explicit Shared Handle vs Field-by-Field Side Effects & R26 ──

    def test_runtime_independent_copy_shared_handle_field_by_field_and_no_implicit_hook(self):
        src = """\
package main
import std.derive.{Clone, derive_clone}
import std.sync.arc.{Arc}
import std.mem.{__alloc_state, __free_state}
import rt.atomic.{atomic_load_i64, atomic_store_i64, atomic_fetch_add_i64_ordered}

// Custom Clone type with observable side effect & independent generation id.
struct Tracked {
    counter_addr: usize,
    value: i64,
    gen: i64,
}

impl Clone for Tracked {
    fn clone(self) -> Tracked {
        let n = atomic_fetch_add_i64_ordered(self.counter_addr, 1, .SeqCst) + 1
        return Tracked { counter_addr: self.counter_addr, value: self.value, gen: self.gen + n }
    }
}

// Explicit shared handle implementing Clone (bumps Arc refcount explicitly).
@unique
struct SharedInt {
    arc: Arc[i64],
}

impl Clone for SharedInt {
    fn clone(self) -> SharedInt {
        return SharedInt { arc: self.arc.clone() }
    }
}

// Derived struct wrapping custom-Clone field + explicit SharedInt handle + Copy field.
@derive(Clone)
struct Bundle {
    tracked: Tracked,
    shared: SharedInt,
    tag: i64,
}

// Derived enum covering unit, tuple, and struct variants with custom-Clone payload.
@derive(Clone)
enum Msg {
    Empty,
    One(Tracked),
    Named { item: Tracked, code: i64 },
}

// Ordinary argument passing must NEVER look up or call user Clone hooks (R26).
fn pass_by_value(t: Tracked) -> i64 {
    return t.value + t.gen
}

fn dup_generic[T: Clone](x: T) -> T {
    return x.clone()
}

fn dup_twice[T: Clone](x: T) -> T {
    return x.clone().clone()
}

@test
fn test_clone_semantics_and_no_implicit_hook() -> void {
    let raw = __alloc_state(8)
    defer __free_state(raw)
    let counter_addr = builtin.lossy_to[usize](raw)
    atomic_store_i64(counter_addr, 0, .SeqCst)

    let orig = Tracked { counter_addr: counter_addr, value: 10, gen: 0 }
    // Ordinary argument pass: clone counter must remain 0!
    let sum = pass_by_value(orig)
    assert(sum == 10)
    assert(atomic_load_i64(counter_addr, .SeqCst) == 0)

    // Explicit .clone() invokes user hook once.
    let copy1 = orig.clone()
    assert(atomic_load_i64(counter_addr, .SeqCst) == 1)
    assert(copy1.value == 10)
    assert(copy1.gen == 1)

    // Field-by-field @derive(Clone) on struct must invoke Tracked.clone() & SharedInt.clone().
    let shared = SharedInt { arc: Arc[i64].new(77) }
    let b = Bundle { tracked: orig, shared: move shared, tag: 5 }
    assert(b.shared.arc.strong_count() == 1)
    let b2 = b.clone()
    assert(atomic_load_i64(counter_addr, .SeqCst) == 2)
    assert(b2.tracked.gen == 2)
    assert(b2.tag == 5)
    assert(b.shared.arc.strong_count() == 2)
    assert(b2.shared.arc.strong_count() == 2)
    assert(b2.shared.arc.read() == 77)

    // Field-by-field @derive(Clone) on enum invokes payload .clone().
    let m1 = Msg.One(Tracked { counter_addr: counter_addr, value: 3, gen: 0 })
    let m1c = m1.clone()
    assert(atomic_load_i64(counter_addr, .SeqCst) == 3)
    match m1c {
        Msg.One(t) => { assert(t.value == 3 && t.gen == 3) }
        _ => { assert(false) }
    }

    let m2 = Msg.Named { item: Tracked { counter_addr: counter_addr, value: 9, gen: 0 }, code: 42 }
    let m2c = m2.clone()
    assert(atomic_load_i64(counter_addr, .SeqCst) == 4)
    match m2c {
        Msg.Named { item, code } => { assert(item.value == 9 && item.gen == 4 && code == 42) }
        _ => { assert(false) }
    }

    // Generic T: Clone with Self -> T return substitution (including chained clone and Copy primitives).
    let g1 = dup_generic(Tracked { counter_addr: counter_addr, value: 5, gen: 0 })
    assert(g1.value == 5 && atomic_load_i64(counter_addr, .SeqCst) == 5)
    let g2 = dup_twice(Tracked { counter_addr: counter_addr, value: 8, gen: 0 })
    assert(g2.value == 8 && atomic_load_i64(counter_addr, .SeqCst) == 7)
    assert(dup_generic(42) == 42)
    assert(dup_twice(99) == 99)
    assert(atomic_load_i64(counter_addr, .SeqCst) == 7)
}
"""
        self.assert_ok(self.run_test(src), "runtime Clone semantics & R26")

        # Also verify Arc[Uncloneable].read() is rejected by its T: Clone bound!
        arc_uncloneable_src = """\
package main
import std.sync.arc.{Arc}

@unique
struct SecretHandle { fd: i64 }

fn main() -> void {
    let a = Arc[SecretHandle].new(SecretHandle { fd: 3 })
    let _ = a.read()
}
"""
        self.assert_err(
            self.run_check(arc_uncloneable_src),
            "E0210",
            "Arc[Uncloneable].read() must be rejected by T: Clone bound",
        )

    # ── 2. Never Infer Clone From Same-Named Method, Bit Layout, or Movability ──

    def test_inherent_clone_method_never_grants_clone_capability(self):
        generic_bound_src = """\
package main
import std.derive.{Clone}

struct Impostor { x: i64 }
impl Impostor {
    pub fn clone(self) -> Impostor {
        return Impostor { x: self.x }
    }
}

fn req_clone[T: Clone](v: T) -> T {
    return v.clone()
}

fn main() -> void {
    // Impostor is Copy (plain scalar), so wrap an @unique/non-Copy type with inherent clone!
    let _ = req_clone(Impostor { x: 1 })
}
"""
        # Plain scalar Impostor IS Copy (not unique); test with non-Copy resource having inherent `clone`!
        non_copy_impostor_src = """\
package main
import std.derive.{Clone}

@unique
struct FakeCloneable { id: i64 }
impl FakeCloneable {
    pub fn clone(self) -> FakeCloneable {
        return FakeCloneable { id: self.id }
    }
}

fn req_clone[T: Clone](v: T) -> T {
    return v.clone()
}

fn main() -> void {
    let _ = req_clone(FakeCloneable { id: 1 })
}
"""
        self.assert_err(
            self.run_check(non_copy_impostor_src),
            "E0210",
            "inherent clone method cannot satisfy T: Clone",
        )

        derive_with_impostor_field_src = """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct FakeCloneable { id: i64 }
impl FakeCloneable {
    pub fn clone(self) -> FakeCloneable {
        return FakeCloneable { id: self.id }
    }
}

@derive(Clone)
struct Outer {
    inner: FakeCloneable,
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(derive_with_impostor_field_src),
            "E0827",
            "inherent clone field cannot satisfy @derive(Clone)",
        )

        domain_named_copy_src = """\
package main
import std.derive.{Clone}

@unique
struct DomainDoc { id: i64 }
impl DomainDoc {
    pub fn fork_snapshot(self) -> DomainDoc {
        return DomainDoc { id: self.id }
    }
}

fn req_clone[T: Clone](v: T) -> T {
    return v.clone()
}

fn main() -> void {
    let _ = req_clone(DomainDoc { id: 1 })
}
"""
        self.assert_err(
            self.run_check(domain_named_copy_src),
            "E0210",
            "domain-named fork_snapshot cannot satisfy T: Clone",
        )

    def test_bit_layout_nodrop_send_sync_movability_never_grant_clone(self):
        cases = [
            (
                "Unconstrained generic T cannot satisfy T: Clone",
                """\
package main
import std.derive.{Clone}
fn req_clone[T: Clone](x: T) -> T { return x.clone() }
fn bad[T](x: T) -> T { return req_clone(x) }
fn main() -> void { let _ = bad(1) }
""",
                "E0913",
            ),
            (
                "NoDrop+Send+Sync generic T cannot satisfy T: Clone",
                """\
package main
import std.derive.{Clone}
fn req_clone[T: Clone](x: T) -> T { return x.clone() }
fn bad[T: NoDrop + Send + Sync](x: T) -> T { return req_clone(x) }
fn main() -> void { let _ = bad(1) }
""",
                "E0913",
            ),
            (
                "BitwiseCopy generic T cannot satisfy T: Clone",
                """\
package main
import std.derive.{Clone}
trait BitwiseCopy {}
fn req_clone[T: Clone](x: T) -> T { return x.clone() }
fn bad[T: BitwiseCopy](x: T) -> T { return req_clone(x) }
fn main() -> void {}
""",
                "E0913",
            ),
            (
                "Movable @unique resource without impl Clone cannot satisfy T: Clone",
                """\
package main
import std.derive.{Clone}

@unique
struct FileHandle { fd: i64 }

fn move_it(move f: FileHandle) -> FileHandle { return f }
fn req_clone[T: Clone](x: T) -> T { return x.clone() }

fn main() -> void {
    let f = move_it(FileHandle { fd: 3 })
    let _ = req_clone(f)
}
""",
                "E0210",
            ),
        ]
        for label, src, code in cases:
            with self.subTest(label=label):
                self.assert_err(self.run_check(src), code, label)

    # ── 3. Generic Definitions, Conditional Derive & Instantiations ──

    def test_generic_derive_clone_conditional_instantiation(self):
        ok_src = """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct CloneableRes { id: i64 }
impl Clone for CloneableRes {
    fn clone(self) -> CloneableRes {
        return CloneableRes { id: self.id }
    }
}

@derive(Clone)
struct Pair[A, B] {
    a: A,
    b: B,
}

fn req_clone[T: Clone](x: T) -> T {
    return x.clone()
}

fn main() -> void {
    let p = Pair[CloneableRes, i64] { a: CloneableRes { id: 5 }, b: 9 }
    let p2 = req_clone(p)
    let _ = p2
}
"""
        self.assert_ok(self.run_check(ok_src), "Pair[CloneableRes, i64] satisfies Clone")

        bad_src = """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct Uncloneable { id: i64 }

@derive(Clone)
struct Pair[A, B] {
    a: A,
    b: B,
}

fn req_clone[T: Clone](x: T) -> T {
    return x.clone()
}

fn main() -> void {
    let p = Pair[Uncloneable, i64] { a: Uncloneable { id: 5 }, b: 9 }
    let _ = req_clone(p)
}
"""
        self.assert_err(
            self.run_check(bad_src),
            "E0210",
            "Pair[Uncloneable, i64] must NOT satisfy Clone",
        )

    # ── 4. Cross-Package Imports (Positive & Negative) ──

    def test_cross_package_clone_positive_and_negative(self):
        lib_src = """\
package caplib
import std.derive.{Clone, derive_clone}

@unique
pub struct Good {
    pub id: i64,
}

impl Clone for Good {
    fn clone(self) -> Good {
        return Good { id: self.id }
    }
}

@unique
pub struct Bad {
    pub id: i64,
}

@derive(Clone)
pub struct Cond[T] {
    pub inner: T,
}

pub fn make_good() -> Good { return Good { id: 1 } }
pub fn make_bad() -> Bad { return Bad { id: 2 } }
"""
        ok_main = """\
package main
import std.derive.{Clone}
import caplib.{Good, Cond, make_good}

fn req_clone[T: Clone](x: T) -> T { return x.clone() }

fn main() -> void {
    let g = make_good()
    let g2 = req_clone(g)
    let c = Cond[Good] { inner: g2 }
    let _ = req_clone(c)
}
"""
        self.assert_ok(
            self.run_check_files({"caplib/caplib.kova": lib_src, "main.kova": ok_main}),
            "cross-package Good and Cond[Good] satisfy Clone",
        )

        bad_main = """\
package main
import std.derive.{Clone}
import caplib.{Bad, make_bad}

fn req_clone[T: Clone](x: T) -> T { return x.clone() }

fn main() -> void {
    let b = make_bad()
    let _ = req_clone(b)
}
"""
        self.assert_err(
            self.run_check_files({"caplib/caplib.kova": lib_src, "main.kova": bad_main}),
            "E0210",
            "cross-package Bad without impl Clone must fail T: Clone",
        )

        bad_cond_main = """\
package main
import std.derive.{Clone}
import caplib.{Bad, Cond, make_bad}

fn req_clone[T: Clone](x: T) -> T { return x.clone() }

fn main() -> void {
    let c = Cond[Bad] { inner: make_bad() }
    let _ = req_clone(c)
}
"""
        self.assert_err(
            self.run_check_files({"caplib/caplib.kova": lib_src, "main.kova": bad_cond_main}),
            "E0210",
            "cross-package Cond[Bad] must fail T: Clone",
        )

    # ── 5. Dynamic Erasure (`dyn Trait`) ──

    def test_dynamic_erasure_positive_and_negative(self):
        # Positive: object-safe domain snapshot method works through `dyn`.
        ok_dyn = """\
package main

trait SnapshotView {
    fn snapshot_id(self) -> i64
}

struct Item { id: i64 }
impl SnapshotView for Item {
    fn snapshot_id(self) -> i64 { return self.id }
}

fn read_id(v: dyn SnapshotView) -> i64 {
    return v.snapshot_id()
}

@test
fn test_dyn_snapshot_view() -> void {
    let item = Item { id: 99 }
    assert(read_id(item) == 99)
}
"""
        self.assert_ok(self.run_test(ok_dyn), "object-safe dyn SnapshotView")

        # Negative 1: dyn Trait does not satisfy T: Clone even when concrete type does.
        dyn_not_clone_bound = """\
package main
import std.derive.{Clone}

trait Reader {
    fn read(self) -> i64
}

fn req_clone[T: Clone](x: T) -> T { return x.clone() }

fn bad(r: dyn Reader) -> void {
    let _ = req_clone(r)
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(dyn_not_clone_bound),
            "E0210",
            "dyn Reader cannot satisfy T: Clone",
        )

        # Negative 2: calling Self-returning .clone() directly on dyn Clone is rejected.
        dyn_self_clone = """\
package main

trait Clone {
    fn clone(self) -> Self
}

fn bad(c: dyn Clone) -> void {
    let _ = c.clone()
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(dyn_self_clone),
            "E0724",
            "dyn Clone cannot invoke Self-returning clone() by value",
        )

    # ── 6. Failure Protocol: Never Disguise Fallible Clone as Infallible Clone ──

    def test_fallible_clone_protocol(self):
        # Negative: disguising fallible clone returning Result in `impl Clone` is rejected!
        disguised_fallible = """\
package main
import std.derive.{Clone}

@unique
struct Socket { fd: i64 }

impl Clone for Socket {
    fn clone(self) -> Result[Socket, String] {
        return Err("dup failed")
    }
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(disguised_fallible),
            "E0724",
            "disguised fallible impl Clone returning Result must be rejected",
        )

        # Also test built-in Clone (without importing std.derive.Clone).
        builtin_disguised_fallible = """\
package main

@unique
struct Socket { fd: i64 }

impl Clone for Socket {
    fn clone(self) -> Result[Socket, String] {
        return Err("dup failed")
    }
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(builtin_disguised_fallible),
            "E0724",
            "builtin impl Clone returning Result must be rejected",
        )

        # Positive: explicit fallible TryClone trait returning Result[Self, String] works cleanly!
        explicit_try_clone = """\
package main

trait TryClone {
    fn try_clone(self) -> Result[Self, String]
}

@unique
struct BoundedBuf {
    id: i64,
    fail: bool,
}

impl TryClone for BoundedBuf {
    fn try_clone(self) -> Result[BoundedBuf, String] {
        if self.fail {
            return Err("oom")
        }
        return Ok(BoundedBuf { id: self.id + 1, fail: false })
    }
}

fn dup_fallible[T: TryClone](x: T) -> Result[T, String] {
    return x.try_clone()
}

@test
fn test_explicit_try_clone_protocol() -> void {
    let ok_buf = BoundedBuf { id: 10, fail: false }
    let res1 = dup_fallible(ok_buf)
    assert(res1.is_ok())

    let fail_buf = BoundedBuf { id: 20, fail: true }
    let res2 = dup_fallible(fail_buf)
    assert(res2.is_err())
}
"""
        self.assert_ok(self.run_test(explicit_try_clone), "explicit TryClone failure protocol")

    # ── 7. Coherence, Missing Capabilities & Fraudulent @derive(Clone) Rejections ──

    def test_coherence_and_fraudulent_derive_clone_rejections(self):
        cases = [
            (
                "Duplicate impl Clone rejected (E0721)",
                """\
package main
import std.derive.{Clone}

struct S { x: i64 }
impl Clone for S {
    fn clone(self) -> S { return S { x: self.x } }
}
impl Clone for S {
    fn clone(self) -> S { return S { x: self.x } }
}
fn main() -> void {}
""",
                "E0721",
            ),
            (
                "@derive(Clone) + manual impl Clone rejected (E0721)",
                """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
struct S { x: i64 }
impl Clone for S {
    fn clone(self) -> S { return S { x: self.x } }
}
fn main() -> void {}
""",
                "E0721",
            ),
            (
                "@derive(Clone) + conflicting inherent fn clone rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
struct S { x: i64 }
impl S {
    pub fn clone(self) -> S { return S { x: self.x + 1 } }
}
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "@derive(Clone) on @unique rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
@unique
struct UniqueCap { id: i64 }
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "@derive(Clone) on impl Drop rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
struct Guard { fd: i64 }
impl Drop for Guard {
    fn drop(mut self) -> void { let _ = self.fd }
}
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "@derive(Clone) with non-Clone field rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct NoClone { id: i64 }

@derive(Clone)
struct Holder { inner: NoClone }
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "@derive(Clone) with []mut i64 field rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
struct MutHolder { buf: []mut i64 }
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "@derive(Clone) with [0]NoClone field rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct NoClone { id: i64 }

@derive(Clone)
struct ZeroArrHolder { arr: [0]NoClone }
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "@derive(Clone) on enum with one uncloneable variant rejected (E0827)",
                """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct NoClone { id: i64 }

@derive(Clone)
enum Mixed {
    Empty,
    Bad(NoClone),
}
fn main() -> void {}
""",
                "E0827",
            ),
            (
                "Built-in impl Clone missing clone() method rejected (E0723)",
                """\
package main

struct EmptyImpl { x: i64 }
impl Clone for EmptyImpl {}
fn main() -> void {}
""",
                "E0723",
            ),
            (
                "Built-in impl Clone with mut self rejected (E0724)",
                """\
package main

struct BadRecv { x: i64 }
impl Clone for BadRecv {
    fn clone(mut self) -> BadRecv { return BadRecv { x: self.x } }
}
fn main() -> void {}
""",
                "E0724",
            ),
        ]
        for label, src, code in cases:
            with self.subTest(label=label):
                self.assert_err(self.run_check(src), code, label)

    # ── 8. R1-P1: Fixed-Size Array Elements Invoke Explicit `.clone()` in `@derive(Clone)` ──

    def test_derive_clone_fixed_array_invokes_element_clone_hooks(self):
        runtime_src = """\
package main
import std.derive.{Clone, derive_clone}
import std.sync.arc.{Arc}
import std.mem.{__alloc_state, __free_state}
import rt.atomic.{atomic_load_i64, atomic_store_i64, atomic_fetch_add_i64_ordered}

struct TrackedItem {
    counter_addr: usize,
    id: i64,
    gen: i64,
}

impl Clone for TrackedItem {
    fn clone(self) -> TrackedItem {
        let _ = atomic_fetch_add_i64_ordered(self.counter_addr, 1, .SeqCst)
        return TrackedItem {
            counter_addr: self.counter_addr,
            id: self.id,
            gen: self.gen + 1,
        }
    }
}

@derive(Clone)
struct FixedBatch {
    items: [3]TrackedItem,
    arcs: [2]Arc[i64],
    empty: [0]TrackedItem,
}

@test
fn test_fixed_array_element_clone_runs_per_element() -> void {
    let raw = __alloc_state(8)
    defer __free_state(raw)
    let counter_addr = builtin.lossy_to[usize](raw)
    atomic_store_i64(counter_addr, 0, .SeqCst)

    let batch = FixedBatch {
        items: [
            TrackedItem { counter_addr: counter_addr, id: 10, gen: 0 },
            TrackedItem { counter_addr: counter_addr, id: 20, gen: 0 },
            TrackedItem { counter_addr: counter_addr, id: 30, gen: 0 },
        ],
        arcs: [Arc[i64].new(101), Arc[i64].new(202)],
        empty: [],
    }
    assert(atomic_load_i64(counter_addr, .SeqCst) == 0)
    assert(batch.arcs[0].strong_count() == 1)
    assert(batch.arcs[1].strong_count() == 1)

    let cloned = batch.clone()
    // Must invoke TrackedItem.clone() exactly 3 times (once per array element)!
    assert(atomic_load_i64(counter_addr, .SeqCst) == 3)
    assert(cloned.items[0].id == 10 && cloned.items[0].gen == 1)
    assert(cloned.items[1].id == 20 && cloned.items[1].gen == 1)
    assert(cloned.items[2].id == 30 && cloned.items[2].gen == 1)
    assert(batch.items[0].gen == 0 && batch.items[1].gen == 0 && batch.items[2].gen == 0)

    // Each Arc element in `[2]Arc[i64]` must have bumped its refcount to 2.
    assert(batch.arcs[0].strong_count() == 2)
    assert(batch.arcs[1].strong_count() == 2)
    assert(cloned.arcs[0].strong_count() == 2)
    assert(cloned.arcs[1].strong_count() == 2)
    assert(cloned.arcs[0].read() == 101)
    assert(cloned.arcs[1].read() == 202)
}
"""
        self.assert_ok(
            self.run_test(runtime_src),
            "@derive(Clone) on [3]TrackedItem and [2]Arc[i64] invokes per-element .clone()",
        )

        # Oversized array (>64) with custom Clone element must be rejected cleanly, never silently shallow-copied.
        oversized_custom_src = """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct CustomClone { id: i64 }
impl Clone for CustomClone {
    fn clone(self) -> CustomClone { return CustomClone { id: self.id } }
}

@derive(Clone)
struct TooBigCustomArray {
    items: [65]CustomClone,
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(oversized_custom_src),
            "E0827",
            "[65]CustomClone must be rejected rather than silently skipping element .clone()",
        )

        # Oversized array (>64) of proven Copy elements still derives Clone cleanly.
        oversized_copy_src = """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
struct BigCopyArray {
    items: [128]i64,
}

fn main() -> void {
    let a = BigCopyArray { items: [0; 128] }
    let _ = a.clone()
}
"""
        self.assert_ok(
            self.run_check(oversized_copy_src),
            "[128]i64 (proven Copy) derives Clone without unroll cap",
        )

    # ── 9. R1-P2: Respect Actual Declared Bounds of Generic `impl Clone` ──

    def test_derive_clone_respects_declared_bounds_of_generic_impl_clone(self):
        unconditional_runtime_src = """\
package main
import std.derive.{Clone, derive_clone}
import std.mem.{__alloc_state, __free_state}
import rt.atomic.{atomic_load_i64, atomic_store_i64, atomic_fetch_add_i64_ordered}

@unique
struct MoveOnly { id: i64 }

struct EmptyWrap[T] {
    counter_addr: usize,
    val: Option[T],
}

// Unconditional generic Clone impl (no `T: Clone` bound): resets payload to None.
impl[T] Clone for EmptyWrap[T] {
    fn clone(self) -> EmptyWrap[T] {
        let _ = atomic_fetch_add_i64_ordered(self.counter_addr, 1, .SeqCst)
        return EmptyWrap[T] { counter_addr: self.counter_addr, val: None }
    }
}

@derive(Clone)
struct Holder {
    w: EmptyWrap[MoveOnly],
    tag: i64,
}

@test
fn test_unconditional_generic_impl_clone_in_derive() -> void {
    let raw = __alloc_state(8)
    defer __free_state(raw)
    let counter_addr = builtin.lossy_to[usize](raw)
    atomic_store_i64(counter_addr, 0, .SeqCst)

    let h = Holder {
        w: EmptyWrap[MoveOnly] { counter_addr: counter_addr, val: Some(MoveOnly { id: 9 }) },
        tag: 7,
    }
    let h2 = h.clone()
    assert(atomic_load_i64(counter_addr, .SeqCst) == 1)
    assert(h2.w.val.is_none())
    assert(h2.tag == 7)
}
"""
        self.assert_ok(
            self.run_test(unconditional_runtime_src),
            "unconditional impl[T] Clone for EmptyWrap[T] inside @derive(Clone) succeeds & invokes clone()",
        )

        bounded_neg_src = """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct MoveOnly { id: i64 }

struct BoundedWrap[T] {
    val: Option[T],
}

impl[T: Clone] Clone for BoundedWrap[T] {
    fn clone(self) -> BoundedWrap[T] {
        match self.val {
            Some(v) => { return BoundedWrap[T] { val: Some(v.clone()) } }
            None => { return BoundedWrap[T] { val: None } }
        }
    }
}

@derive(Clone)
struct BadHolder {
    w: BoundedWrap[MoveOnly],
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(bounded_neg_src),
            "E0827",
            "bounded impl[T: Clone] Clone for BoundedWrap[MoveOnly] inside @derive(Clone) must still be rejected",
        )


if __name__ == "__main__":
    unittest.main()
