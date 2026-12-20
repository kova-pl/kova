"""M16 Track C2 (M14.5-M14.7): Suspend inference, @effects_of, and @no_suspend impl."""

import copy
import json
import pytest


def check_errors(kova, filename, text, expected_codes):
    source = kova.source(filename, text)
    diagnostics = kova.diagnostics(source)
    codes = [d["code"] for d in diagnostics]
    assert set(codes) == set(expected_codes), diagnostics
    return diagnostics


# ---------------------------------------------------------------------------
# M14.5: Suspend Inference & Call-Chain Diagnostics
# ---------------------------------------------------------------------------

def test_m145_strict_pub_fn_e0220_direct_and_chain(kova):
    # Direct call to unannotated non-suspending pub fn still fails E0220.
    diags = check_errors(kova, "direct_clean.kova", """\
pub fn pub_clean() -> i64 { return 1 }

@no_suspend
pub fn caller() -> i64 { return pub_clean() }
""", ["E0220"])
    assert "pub_clean" in diags[0]["message"], diags

    # Direct call to unannotated suspending pub fn reports E0220 with full suspend chain.
    diags = check_errors(kova, "direct_chain.kova", """\
fn inner_wait() -> i64 { return select { tick_ns(0) => 1 } }
pub fn pub_wait() -> i64 { return inner_wait() }

@no_suspend
pub fn caller() -> i64 { return pub_wait() }
""", ["E0220"])
    assert "pub_wait -> inner_wait -> select" in diags[0]["message"], diags

    # Indirect call through private bridge to unannotated non-suspending pub fn MUST NOT bypass E0220.
    diags = check_errors(kova, "bridge_clean.kova", """\
pub fn pub_clean() -> i64 { return 1 }
fn bridge() -> i64 { return pub_clean() }

@no_suspend
pub fn caller() -> i64 { return bridge() }
""", ["E0220"])
    assert "bridge -> pub_clean" in diags[0]["message"], diags
    assert "missing @no_suspend" in diags[0]["message"], diags

    # Indirect call through private bridge to suspending pub fn reports full chain.
    diags = check_errors(kova, "bridge_chain.kova", """\
fn inner_wait() -> i64 { return select { tick_ns(0) => 1 } }
pub fn pub_wait() -> i64 { return inner_wait() }
fn bridge() -> i64 { return pub_wait() }

@no_suspend
pub fn caller() -> i64 { return bridge() }
""", ["E0220"])
    assert "bridge -> pub_wait -> inner_wait -> select" in diags[0]["message"], diags


def test_m145_internal_scc_suspend_inference(kova):
    # Mutually recursive private SCC without suspension is inferred non-suspending.
    source = kova.source("scc_ok.kova", """\
fn step_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return step_b(n - 1) + 1
}
fn step_b(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return step_c(n - 1) + 1
}
fn step_c(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return step_a(n - 1) + 1
}

@no_suspend
pub fn count(n: i64) -> i64 { return step_a(n) }

fn main() -> i64 {
    assert_eq(count(9), 9)
    return 0
}
""")
    kova.run("check", source)
    kova.run("run", source)

    # Mutually recursive private SCC with a suspension leaf reports call-chain E0220.
    diags = check_errors(kova, "scc_bad.kova", """\
fn step_a(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return step_b(n - 1) + 1
}
fn step_b(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return step_c(n - 1) + 1
}
fn step_c(n: i64) -> i64 {
    if n <= 0 { return select { tick_ns(0) => 0 } }
    return step_a(n - 1) + 1
}

@no_suspend
pub fn count(n: i64) -> i64 { return step_a(n) }
""", ["E0220"])
    assert "step_a -> step_b -> step_c -> select" in diags[0]["message"], diags

    # Drop calling a non-suspending same-package pub fn still works inside a private helper called by @no_suspend.
    source_drop = kova.source("drop_via_helper.kova", """\
pub fn pub_cleanup() { let _x = 1 }

@unique
struct Guard { id: i64 }

impl Drop for Guard {
    fn drop(move self) { pub_cleanup() }
}

fn use_guard() -> i64 {
    let g = Guard { id: 7 }
    return g.id
}

@no_suspend
pub fn caller() -> i64 { return use_guard() }

fn main() -> i64 {
    assert_eq(caller(), 7)
    return 0
}
""")
    kova.run("check", source_drop)
    kova.run("run", source_drop)


# ---------------------------------------------------------------------------
# M14.6: Un-retire & Generalize @effects_of(param...)
# ---------------------------------------------------------------------------

def test_m146_effects_of_unretired_in_user_package(kova):
    # Ordinary user package (not std/x) uses single- and multi-param @effects_of without E0920.
    source = kova.source("user_effects_of.kova", """\
package myapp

@no_suspend
@effects_of(cb)
pub fn apply_sync(x: i64, cb: @no_suspend fn(i64) -> i64) -> i64 {
    return cb(x)
}

@no_suspend
@effects_of(first, second)
pub fn combine_sync(x: i64, first: @no_suspend fn(i64) -> i64, second: @no_suspend fn(i64) -> i64) -> i64 {
    return first(x) + second(x)
}

@effects_of(first, second)
pub fn combine_any(x: i64, first: fn(i64) -> i64, second: fn(i64) -> i64) -> i64 {
    return first(x) + second(x)
}

@no_suspend
pub fn sync_caller() -> i64 {
    return combine_sync(10, |v| v + 1, |v| apply_sync(v, |n| n * 2))
}

pub fn pure_async_caller() -> i64 {
    return combine_any(5, |v| v + 1, |v| { return select { tick_ns(0) => v + 2 } })
}

@io
pub fn io_and_async_caller() -> i64 {
    return combine_any(
        5,
        |v| { println("tick"); return v },
        |v| { return select { tick_ns(0) => v + 3 } },
    )
}

fn main() -> i64 {
    assert_eq(sync_caller(), 31)
    assert_eq(pure_async_caller(), 13)
    assert_eq(io_and_async_caller(), 13)
    return 0
}
""")
    kova.run("check", source)
    res = kova.run("run", source)
    assert res.stdout == b"tick\n"

    # Passing a suspending closure to @effects_of from a @no_suspend caller fails with E0914.
    check_errors(kova, "user_effects_of_suspend_bad.kova", """\
package myapp

@no_suspend
@effects_of(first, second)
pub fn combine(x: i64, first: fn(i64) -> i64, second: fn(i64) -> i64) -> i64 {
    return first(x) + second(x)
}

@no_suspend
pub fn bad_caller() -> i64 {
    return combine(1, |v| v, |v| { return select { tick_ns(0) => v } })
}
""", ["E0914"])

    # Passing an IO closure to @effects_of from a non-@io pub fn fails with E0238.
    check_errors(kova, "user_effects_of_io_bad.kova", """\
package myapp

@effects_of(cb)
pub fn apply(x: i64, cb: fn(i64) -> i64) -> i64 {
    return cb(x)
}

pub fn bad_io_caller() -> i64 {
    return apply(1, |v| { println("oops"); return v })
}
""", ["E0238"])


def test_m146_effects_of_private_helper_inference_and_body_checks(kova):
    # Private @effects_of helper without explicit @no_suspend infers its own non-suspending body.
    source = kova.source("priv_effects_of_ok.kova", """\
package myapp

@effects_of(cb)
fn apply_priv(x: i64, cb: @no_suspend fn(i64) -> i64) -> i64 {
    return cb(x) + 1
}

@no_suspend
pub fn caller() -> i64 {
    return apply_priv(41, |v| v)
}

fn main() -> i64 {
    assert_eq(caller(), 42)
    return 0
}
""")
    kova.run("check", source)
    kova.run("run", source)

    # Private @effects_of helper whose OWN body suspends still fails E0220 in @no_suspend caller.
    diags = check_errors(kova, "priv_effects_of_body_bad.kova", """\
package myapp

@effects_of(cb)
fn apply_priv_wait(x: i64, cb: @no_suspend fn(i64) -> i64) -> i64 {
    let extra = select { tick_ns(0) => 1 }
    return cb(x) + extra
}

@no_suspend
pub fn caller() -> i64 {
    return apply_priv_wait(41, |v| v)
}
""", ["E0220"])
    assert "apply_priv_wait -> select" in diags[0]["message"], diags

    # Enclosing @no_suspend @effects_of body cannot suspend directly.
    check_errors(kova, "body_violates_no_suspend.kova", """\
package myapp

@no_suspend
@effects_of(cb)
pub fn bad_wrapper(cb: fn() -> i64) -> i64 {
    let _ = select { tick_ns(0) => 0 }
    return cb()
}
""", ["E0220"])

    # Enclosing non-@io @effects_of pub fn cannot perform IO directly.
    check_errors(kova, "body_violates_io.kova", """\
package myapp

@effects_of(cb)
pub fn leaky_io(cb: fn() -> i64) -> i64 {
    println("sneaky")
    return cb()
}
""", ["E0238"])

    # Duplicate or malformed parameter list in @effects_of fails E0914.
    check_errors(kova, "dup_effects_of.kova", """\
package myapp

@effects_of(cb, cb)
pub fn dup(cb: fn() -> i64) -> i64 { return cb() }
""", ["E0914"])


def test_m146_stored_vs_immediate_callback_no_taint(kova):
    # Storing a callback (e.g. button("Save", cb)) must NOT taint @no_suspend non-@io view construction.
    # Meanwhile an immediately invoked @effects_of(render) callback DOES propagate its effects.
    source = kova.source("stored_vs_immediate.kova", """\
package myapp

pub struct Button {
    pub label: String,
    pub on_click: fn() -> i64,
}

@no_suspend
pub fn button(label: String, on_click: fn() -> i64) -> Button {
    return Button { label: label, on_click: on_click }
}

@no_suspend
@effects_of(render)
pub fn panel(on_click: fn() -> i64, render: @no_suspend fn() -> i64) -> (Button, i64) {
    let btn = button("Save", on_click)
    let height = render()
    return (btn, height)
}

@io
fn save_async() -> i64 {
    println("saved")
    return select { tick_ns(0) => 99 }
}

@no_suspend
pub fn build_view() -> (Button, i64) {
    // on_click performs IO + suspend when clicked later, NOT during build_view!
    return panel(|| { return save_async() }, || 24)
}

fn main() -> i64 {
    let (btn, h) = build_view()
    assert_eq(h, 24)
    let cb = btn.on_click
    assert_eq(cb(), 99)
    return 0
}
""")
    kova.run("check", source)
    res = kova.run("run", source)
    assert res.stdout == b"saved\n"

    # Immediate render callback with IO MUST taint non-@io build_view (E0238).
    check_errors(kova, "immediate_io_taints.kova", """\
package myapp

pub struct Button { pub on_click: fn() -> i64 }

@no_suspend
@effects_of(render)
pub fn panel(on_click: fn() -> i64, render: fn() -> i64) -> (Button, i64) {
    return (Button { on_click: on_click }, render())
}

@no_suspend
pub fn build_view() -> (Button, i64) {
    return panel(|| 0, || { println("render io"); return 1 })
}
""", ["E0238"])

    # Immediate render callback that suspends MUST taint @no_suspend build_view (E0914).
    check_errors(kova, "immediate_suspend_taints.kova", """\
package myapp

pub struct Button { pub on_click: fn() -> i64 }

@no_suspend
@effects_of(render)
pub fn panel(on_click: fn() -> i64, render: fn() -> i64) -> (Button, i64) {
    return (Button { on_click: on_click }, render())
}

@no_suspend
pub fn build_view() -> (Button, i64) {
    return panel(|| 0, || { return select { tick_ns(0) => 1 } })
}
""", ["E0914"])


def test_m146_bmeta_and_hir_facts_roundtrip(kova):
    provider = kova.source("provider.kova", """\
package provider

pub struct Runner {
    pub base: i64,
}

@no_suspend
@effects_of(first, second)
pub fn run_both(x: i64, first: fn(i64) -> i64, second: fn(i64) -> i64) -> i64 {
    return first(x) + second(x)
}

impl Runner {
    @no_suspend
    @effects_of(first, second)
    pub fn apply_both(self, first: fn(i64) -> i64, second: fn(i64) -> i64) -> i64 {
        return first(self.base) + second(self.base)
    }
}
""")
    raw = kova.run("check", provider, "--emit-bmeta").stdout
    doc = json.loads(raw)
    summary = doc["summary"]

    # Check bmeta function and method records preserve multi-param effects_of and resumable ABI.
    fn_rec = next(f for f in summary["fns"] if f["name"] == "run_both")
    assert fn_rec["effects_of"] == ["first", "second"], fn_rec
    assert fn_rec["no_suspend"] is True, fn_rec
    assert fn_rec["l3_entry_abi"] == "resumable_l1_anchored", fn_rec

    method_rec = next(m for m in summary["methods"] if m["name"].endswith(".apply_both"))
    assert method_rec["effects_of"] == ["first", "second"], method_rec
    assert method_rec["no_suspend"] is True, method_rec
    assert method_rec["l3_entry_abi"] == "resumable_l1_anchored", method_rec

    # Check semantic_facts does NOT claim unconditional may_suspend=false for @effects_of functions.
    rows = summary["semantic_facts"][3]
    fn_fact = next(r for r in rows if r[0] == "fn" and r[1] == "run_both")
    assert fn_fact[4][0] is None, fn_fact  # allocation_upper_bound
    assert fn_fact[4][2] is None, fn_fact  # may_suspend is conditional, not unconditional false

    # Round-trip strictly via provider.bmeta (delete source).
    bmeta_path = kova.directory / "provider.bmeta"
    bmeta_path.write_bytes(raw)
    (kova.directory / provider).unlink()

    # Clean consumer compiles against provider.bmeta (both free fn and method with multi-param @effects_of).
    ok_consumer = kova.source("consumer_ok.kova", """\
package consumer
import provider.{Runner, run_both}

@no_suspend
pub fn use_both(r: Runner) -> i64 {
    let a = run_both(10, |v| v + 1, |v| v * 2)
    let b = r.apply_both(|v| v + 3, |v| v - 1)
    return a + b
}
""")
    kova.run("check", ok_consumer)

    # Suspending second callback in cross-package @effects_of call fails E0914.
    check_errors(kova, "consumer_suspend_bad.kova", """\
package consumer
import provider.{run_both}

@no_suspend
pub fn bad() -> i64 {
    return run_both(10, |v| v + 1, |v| { return select { tick_ns(0) => v } })
}
""", ["E0914"])

    # IO second callback in cross-package method @effects_of call fails E0238.
    check_errors(kova, "consumer_io_bad.kova", """\
package consumer
import provider.{Runner}

pub fn bad(r: Runner) -> i64 {
    return r.apply_both(|v| v + 1, |v| { println("io"); return v })
}
""", ["E0238"])

    # Corrupted bmeta claiming unconditional may_suspend=false on @effects_of must fail KFCT0003.
    tampered = copy.deepcopy(doc)
    for row in tampered["summary"]["semantic_facts"][3]:
        if row[0] == "fn" and row[1] == "run_both":
            row[4][2] = False
    bmeta_path.write_text(json.dumps(tampered), encoding="utf-8")
    diags = kova.diagnostics(ok_consumer)
    assert "KFCT0003" in {d["code"] for d in diags}, diags


# ---------------------------------------------------------------------------
# M14.7: impl-Level Effect Declarations (@no_suspend impl[T] Type[T])
# ---------------------------------------------------------------------------

def test_m147_no_suspend_impl_concrete_and_generic(kova):
    source = kova.source("impl_no_suspend.kova", """\
package myapp

pub struct Counter {
    pub value: i64,
}

@no_suspend
impl Counter {
    pub fn get(self) -> i64 { return self.value }
    pub fn add(self, delta: i64) -> i64 { return self.get() + delta }
}

pub struct Box[T] {
    pub item: T,
}

@no_suspend
impl[T] Box[T] {
    pub fn get(self) -> T { return self.item }

    @effects_of(cb)
    pub fn map[U](self, cb: @no_suspend fn(T) -> U) -> U {
        return cb(self.item)
    }
}

@no_suspend
pub fn compute() -> i64 {
    let c = Counter { value: 10 }
    let b = Box[i64] { item: c.add(5) }
    return b.get() + b.map[i64](|x| x * 2)
}

@io
@no_suspend
pub fn compute_with_io() -> i64 {
    let b = Box[i64] { item: 20 }
    return b.map[i64](|x| { println("mapped"); return x + 1 })
}

fn main() -> i64 {
    assert_eq(compute(), 45)
    assert_eq(compute_with_io(), 21)
    return 0
}
""")
    kova.run("check", source)
    assert kova.run("run", source).stdout == b"mapped\n"

    # Verify bmeta exports no_suspend=true on methods from @no_suspend impl blocks.
    doc = json.loads(kova.run("check", source, "--emit-bmeta").stdout)
    methods = {m["name"]: m for m in doc["summary"]["methods"]}
    assert methods["Counter.get"]["no_suspend"] is True, methods
    assert methods["Counter.add"]["no_suspend"] is True, methods
    assert methods["Box[T].get"]["no_suspend"] is True, methods
    assert methods["Box[T].map"]["no_suspend"] is True, methods
    assert methods["Box[T].map"]["effects_of"] == ["cb"], methods


def test_m147_no_suspend_impl_catches_violating_bodies(kova):
    # Concrete @no_suspend impl catches a method body that suspends directly.
    check_errors(kova, "impl_concrete_bad.kova", """\
package myapp

struct Counter { value: i64 }

@no_suspend
impl Counter {
    pub fn ok(self) -> i64 { return self.value }
    pub fn bad(self) -> i64 { return select { tick_ns(0) => self.value } }
}
""", ["E0220"])

    # Concrete @no_suspend impl catches a method calling an unannotated pub fn.
    check_errors(kova, "impl_concrete_pub_bad.kova", """\
package myapp

pub fn unannotated() -> i64 { return 1 }
struct Counter { value: i64 }

@no_suspend
impl Counter {
    pub fn bad(self) -> i64 { return unannotated() }
}
""", ["E0220"])

    # Generic @no_suspend impl[T] catches a violating body EVEN when never instantiated!
    check_errors(kova, "impl_generic_unused_bad.kova", """\
package myapp

struct Box[T] { item: T }

@no_suspend
impl[T] Box[T] {
    pub fn bad(self) -> T {
        let _ = select { tick_ns(0) => 0 }
        return self.item
    }
}
""", ["E0220"])

    # @no_suspend impl[T] composed with @effects_of rejects suspending callback in @no_suspend caller.
    check_errors(kova, "impl_effects_of_bad.kova", """\
package myapp

struct Box[T] { item: T }

@no_suspend
impl[T] Box[T] {
    @effects_of(cb)
    pub fn map[U](self, cb: fn(T) -> U) -> U { return cb(self.item) }
}

@no_suspend
pub fn bad() -> i64 {
    let b = Box[i64] { item: 1 }
    return b.map[i64](|x| { return select { tick_ns(0) => x } })
}
""", ["E0914"])

    # Trait impl with @no_suspend satisfies @no_suspend trait contract and rejects suspending body.
    source_trait_ok = kova.source("impl_trait_ok.kova", """\
package myapp

trait Tick {
    @no_suspend
    fn step(self) -> i64
}

struct Clock { t: i64 }

@no_suspend
impl Tick for Clock {
    fn step(self) -> i64 { return self.t + 1 }
}

@no_suspend
pub fn run_tick(c: Clock) -> i64 { return c.step() }

fn main() -> i64 {
    assert_eq(run_tick(Clock { t: 41 }), 42)
    return 0
}
""")
    kova.run("check", source_trait_ok)
    kova.run("run", source_trait_ok)

    check_errors(kova, "impl_trait_bad.kova", """\
package myapp

trait Tick {
    fn step(self) -> i64
}

struct Clock { t: i64 }

@no_suspend
impl Tick for Clock {
    fn step(self) -> i64 { return select { tick_ns(0) => self.t } }
}
""", ["E0220"])


def test_m147_impl_annotation_validation(kova):
    check_errors(kova, "impl_dup.kova", """\
struct S { x: i64 }
@no_suspend
@no_suspend
impl S { fn get(self) -> i64 { return self.x } }
""", ["E0802"])

    check_errors(kova, "impl_args.kova", """\
struct S { x: i64 }
@no_suspend(bad)
impl S { fn get(self) -> i64 { return self.x } }
""", ["E0803"])

    check_errors(kova, "struct_target.kova", """\
@no_suspend
struct S { x: i64 }
""", ["E0801"])
