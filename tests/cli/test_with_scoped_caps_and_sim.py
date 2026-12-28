"""CLI integration tests for RFC-0027 Part A (KOV-1807):

1. Unified `with (mem, clock, rng, obs)` RAII capability slots (host fast path,
   deterministic replay, nested shadowing, early `return`, `?`, panic isolation).
2. Contract violation -> `SimUniverse` / `ScheduleShrinker` automatic counterexample
   shrinking and deterministic `--replay` round-trip.
3. Lexical non-escaping zero-copy `std.core.slice.{view_at, view_mut_at}` verified
   with `@budget(max_heap_allocs: 0)` on 1,000,000 `NonCopy` accesses + `E0713`
   compile-fail guard against moving `NonCopy` elements out of indexed slices.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
UNIT_SUITE = ROOT / "tests/std_units/sim/rfc0027_scoped_caps_sim_slice_test.kova"


def resolve_kova() -> str:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin and Path(env_bin).exists():
        return str(Path(env_bin).resolve())
    found = shutil.which("kova")
    if found:
        return found
    exe_name = "kova.exe" if os.name == "nt" else "kova"
    fallback = ROOT / "build" / exe_name
    if fallback.exists():
        return str(fallback)
    raise AssertionError(f"kova compiler binary not found (set KOVA_BIN or build/{exe_name})")


NONCOPY_MOVE_NEG_SOURCE = """\
import std.collections.{Vec}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn bad_move(xs: []Bucket) -> Bucket {
    return xs[0]
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let _ = bad_move(v.as_slice())
}
"""

NONCOPY_VIEW_AT_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let _ = view_at(v.as_slice(), 0, |elem| { return elem })
}
"""

NONCOPY_VIEW_AT_TAIL_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let _ = view_at(v.as_slice(), 0, |elem| elem)
}
"""

NONCOPY_VIEW_MUT_AT_FIELD_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_mut_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let _ = view_mut_at(v.as_mut_slice(), 0, |mut elem| { return move elem.items })
}
"""

NONCOPY_VIEW_AT_NESTED_CLOSURE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let Some(f) = view_at(v.as_slice(), 0, |elem| { || -> i64 { elem.items.len() } }) else { return }
    v.clear()
    let _ = f()
}
"""

NONCOPY_VIEW_AT_NAMED_MOVE_FN_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn steal(move b: Bucket) -> Bucket {
    return move b
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let Some(stolen) = view_at(v.as_slice(), 0, steal) else { return }
    stolen.items.drop()
}
"""

NONCOPY_VIEW_AT_NAMED_MOVE_FN_ALIAS_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn steal(move b: Bucket) -> Bucket {
    return move b
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(42)
    v.push(Bucket { id: 1, items: move items })
    let f: sync fn(Bucket) -> Bucket = steal
    let Some(stolen) = view_at(v.as_slice(), 0, f) else { return }
    stolen.items.drop()
}
"""

NONCOPY_VIEW_AT_SPOOFED_WITH_DET_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn steal(move b: Bucket) -> Bucket {
    return move b
}

fn with_deterministic(_x: i64, f: sync fn(Bucket) -> Bucket) -> sync fn(Bucket) -> Bucket {
    return f
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(42)
    v.push(Bucket { id: 1, items: move items })
    let f = with_deterministic(0, steal)
    let Some(stolen) = view_at(v.as_slice(), 0, f) else { return }
    stolen.items.drop()
}
"""

NONCOPY_VIEW_AT_SUBSLICE_BORROW_CLOSURE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(42)
    v.push(Bucket { id: 1, items: move items })
    let Some(f) = view_at(v.as_slice(), 0, |elem| {
        let s = elem.items.as_slice()
        || -> i64 { return s[0] }
    }) else { return }
    v.clear()
    let _ = f()
}
"""

NONCOPY_VIEW_AT_SUBSLICE_MOVE_CLOSURE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(42)
    v.push(Bucket { id: 1, items: move items })
    let Some(f) = view_at(v.as_slice(), 0, |elem| {
        let s = elem.items.as_slice()
        return move || -> i64 { return s[0] }
    }) else { return }
    v.clear()
    let _ = f()
}
"""

NONCOPY_VIEW_MUT_AT_SUBSLICE_MOVE_CLOSURE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_mut_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(42)
    v.push(Bucket { id: 1, items: move items })
    let Some(mut f) = view_mut_at(v.as_mut_slice(), 0, |mut elem| {
        let s = elem.items.as_mut_slice()
        move || -> void { s[0] = 99 }
    }) else { return }
    v.clear()
    f()
}
"""

COMPOSITE_REF_CLOSURE_ESCAPE_NEG_SOURCE = """\
struct Row {
    pub x: i64,
}

fn make_dangling() -> fn() -> i64 {
    let row = Row { x: 42 }
    let r = field(Row.x).borrow(row)
    let pair = (r, 1)
    return move || -> i64 { return *pair.0 }
}

fn main() {
    let _ = make_dangling()
}
"""

UNSAFE_CELL_SLICE_CLOSURE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.mem.{UnsafeCell}

fn make_dangling() -> fn() -> i64 {
    let mut v = Vec[i64].new()
    defer v.drop()
    v.push(42)
    let cell = UnsafeCell[[]i64].new(v.as_slice())
    return move || -> i64 { return cell.get()[0] }
}

fn main() {
    let _ = make_dangling()
}
"""

TRANSITIVE_NESTED_CLOSURE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}

fn make_dangling() -> fn() -> i64 {
    let mut v = Vec[i64].new()
    defer v.drop()
    v.push(42)
    let s = v.as_slice()
    let inner = move || -> i64 { return s[0] }
    let outer = move || -> i64 { return inner() }
    return outer
}

fn main() {
    let _ = make_dangling()
}
"""

NAMED_VIEW_AT_SLICE_CLOSURE_LEAK_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn leak_cb(elem: Bucket) -> fn() -> i64 {
    let s = elem.items.as_slice()
    return move || -> i64 { return s[0] }
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(42)
    v.push(Bucket { id: 1, items: move items })
    let Some(f) = view_at(v.as_slice(), 0, leak_cb) else { return }
    v.clear()
    let _ = f()
}
"""

NONCOPY_VIEW_AT_REENTRANT_MUT_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let _ = view_at(v.as_slice(), 0, mut |elem| { v.clear(); return elem.items.len() })
}
"""

NONCOPY_VIEW_AT_TAIL_SLICE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let _ = view_at(v.as_slice(), 0, |elem| elem.items.as_slice())
}
"""

NONCOPY_VIEW_AT_STRUCT_SLICE_ESCAPE_NEG_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at}

struct Bucket {
    pub id: i64,
    pub items: Vec[i64],
}

struct View {
    pub s: []i64,
}

fn main() {
    let mut v = Vec[Bucket].new()
    defer v.drop()
    let mut items = Vec[i64].new()
    items.push(1)
    v.push(Bucket { id: 1, items: move items })
    let Some(w) = view_at(v.as_slice(), 0, |elem| View { s: elem.items.as_slice() }) else { return }
    v.clear()
    let _ = w.s[0]
}
"""

POSIX_BUDGET_ZERO_ALLOC_SOURCE = """\
import std.collections.{Vec}
import std.contracts.sim_caps.{active_clock, active_obs, active_rng, obs_record_active}
import std.core.slice.{view_at}
import std.rand.{next_u64}
import std.time.{now_mono, now_mono_ns}

struct NonCopyBucket {
    pub id: i64,
    pub total: i64,
    pub items: Vec[i64],
}

@test("host fast path under @budget(max_heap_allocs: 0)")
@budget(max_heap_allocs: 0)
fn test_host_fast_path_budget_zero_alloc() -> void {
    assert(!active_clock().is_sim())
    assert(!active_rng().is_sim())
    assert(!active_obs().is_sim())
    let t0 = now_mono_ns()
    let t1 = now_mono().as_ns()
    assert(t1 >= t0)
    let _ = next_u64()
    obs_record_active(1, 0, 0)
}

@test("slice view_at 1M accesses on NonCopy struct under @budget(max_heap_allocs: 0)")
@budget(max_heap_allocs: 0)
fn test_slice_view_at_noncopy_budget_zero_alloc() -> void {
    let mut b0 = NonCopyBucket { id: 0, total: 10, items: Vec[i64].new() }
    let mut b1 = NonCopyBucket { id: 1, total: 20, items: Vec[i64].new() }
    let mut b2 = NonCopyBucket { id: 2, total: 30, items: Vec[i64].new() }
    let mut b3 = NonCopyBucket { id: 3, total: 40, items: Vec[i64].new() }
    let buckets: [4]NonCopyBucket = [move b0, move b1, move b2, move b3]

    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < 1000000 {
        let idx = i & 3
        let cur = view_at(buckets[0..4], idx, |elem| { elem.total + elem.items.len() }) ?? -1
        sum += cur
        i += 1
    }
    assert_eq(sum, 25000000)
}
"""


REPLAY_BRIDGE_SOURCE = """\
import std.testing.sim.{
    CLOCK_ADVANCE,
    DecisionLog,
    DecisionLogView,
    NET_DELIVER,
    NODE_CRASH,
    NET_DROP,
}
import std.testing.sim.contract_bridge.{
    check_sim_contract,
    shrink_contract_counterexample,
}
import std.testing.sim.scoped.{
    SimWorld,
    clock_cap_slot,
    obs_cap_slot,
    rng_cap_slot,
}
import std.time.{now_mono_ns}

const INV_ID: u64 = 7001
const SITE_ID: u64 = 9001

fn replay_cb(candidate_handle: i64, seed_ctx: i64, outcome: i64) -> i32 {
    let view = DecisionLogView.from_replay(candidate_handle)
    let sim = SimWorld.seeded(builtin.bitcast[u64](seed_ctx))
    defer sim.destroy()
    let clock = clock_cap_slot()
    let rng = rng_cap_slot()
    let obs = obs_cap_slot()
    with (mem: sim.fault_alloc, clock: sim.clock, rng: sim.rng, obs: sim.ledger) {
        let mut crashed = false
        for i in 0..view.len() {
            let Some(step) = view.get(i) else { return 0 }
            let _ = now_mono_ns()
            if step.kind == NODE_CRASH && step.subject == 7 {
                crashed = true
            } else if step.kind == NET_DELIVER && step.subject == 7 && step.value == 99 {
                let viol = check_sim_contract(!crashed, outcome, INV_ID, SITE_ID, step.value, 0)
                if viol.violated { return 1 }
            }
        }
    }
    return 1
}

@test("shrink and replay contract violation")
fn contract_shrink_cli() -> void {
    let log = DecisionLog.new()
    defer log.destroy()
    assert(log.push(NET_DROP, 1, 10))
    assert(log.push(CLOCK_ADVANCE, 0, 500))
    assert(log.push(NODE_CRASH, 7, 1))
    assert(log.push(NET_DROP, 2, 20))
    assert(log.push(NET_DELIVER, 7, 99))
    assert(log.push(CLOCK_ADVANCE, 0, 1000))
    let res = shrink_contract_counterexample(log, INV_ID, SITE_ID, replay_cb, 777)
    if let Some(move shrunk) = move res {
        assert_eq(shrunk.shrunk_steps(), 2)
        shrunk.destroy()
        assert(false)
    }
}
"""


class WithScopedCapsAndSimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kova = resolve_kova()
        self.env = {
            **os.environ,
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
        }

    def run_cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.kova, *args],
            cwd=cwd or ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def test_rfc0027_unit_suite_passes_all_pillars(self) -> None:
        run = self.run_cli("test", str(UNIT_SUITE))
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        expected_tests = [
            "test_host_fast_path_zero_alloc",
            "test_unified_four_slot_deterministic_replay",
            "test_nested_early_return_qmark_and_panic_recovery",
            "test_sim_world_child_inheritance_post_drop_and_concurrent_access",
            "test_contract_to_sim_universe_auto_shrink",
            "test_slice_view_at_noncopy_budget_zero_alloc",
            "test_slice_view_mut_at_populated_noncopy_zero_alloc",
            "test_on_event_reentrant_clock_and_rng_no_deadlock",
        ]
        for name in expected_tests:
            self.assertIn(f"[PASS] {name}", run.stdout, run.stdout)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "native allocator hooks")
    def test_posix_budget_max_heap_allocs_zero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rfc0027-budget-") as tmpdir:
            src = Path(tmpdir) / "budget_zero_alloc_test.kova"
            src.write_text(POSIX_BUDGET_ZERO_ALLOC_SOURCE, encoding="utf-8")
            run = self.run_cli("test", str(src), cwd=Path(tmpdir))
            self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
            self.assertIn("[PASS] test_host_fast_path_budget_zero_alloc", run.stdout)
            self.assertIn("[PASS] test_slice_view_at_noncopy_budget_zero_alloc", run.stdout)

    def test_contract_shrink_emits_deterministic_replay_token(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rfc0027-shrink-") as tmpdir:
            src = Path(tmpdir) / "shrink_replay_test.kova"
            src.write_text(REPLAY_BRIDGE_SOURCE, encoding="utf-8")

            first = self.run_cli("test", str(src), cwd=Path(tmpdir))
            self.assertNotEqual(first.returncode, 0)
            match1 = re.search(r"trace_hash=([0-9a-f]+) --replay (sim-v1:\S+)", first.stderr)
            self.assertIsNotNone(match1, first.stderr)
            token1 = match1.group(2)
            self.assertEqual(token1, "sim-v1:7001:9001:9,7,1.6,7,99")

            second = self.run_cli("test", str(src), cwd=Path(tmpdir))
            self.assertNotEqual(second.returncode, 0)
            match2 = re.search(r"trace_hash=([0-9a-f]+) --replay (sim-v1:\S+)", second.stderr)
            self.assertIsNotNone(match2, second.stderr)
            self.assertEqual(match1.group(0), match2.group(0))

            replay = self.run_cli("test", "--replay", token1, str(src), cwd=Path(tmpdir))
            self.assertNotEqual(replay.returncode, 0)
            self.assertIn(f"[replay] {token1}", replay.stderr)

    def _assert_check_rejects_with_codes(self, filename: str, source: str, expected_codes: set[str]) -> None:
        with tempfile.TemporaryDirectory(prefix="rfc0027-neg-") as tmpdir:
            src = Path(tmpdir) / filename
            src.write_text(source, encoding="utf-8")
            run = self.run_cli("check", str(src), "--format=json", cwd=Path(tmpdir))
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            report = json.loads(run.stdout)
            diags = report.get("diagnostics", [])
            for target in report.get("targets", []):
                diags.extend(target.get("diagnostics", []))
            self.assertTrue(any(d.get("code") in expected_codes for d in diags), diags)

    def _assert_check_rejects_with_e0713(self, filename: str, source: str) -> None:
        self._assert_check_rejects_with_codes(filename, source, {"E0713"})

    def test_noncopy_slice_value_move_rejected_with_e0713(self) -> None:
        self._assert_check_rejects_with_e0713("noncopy_move_neg.kova", NONCOPY_MOVE_NEG_SOURCE)

    def test_noncopy_view_at_closure_escape_rejected_with_e0713(self) -> None:
        self._assert_check_rejects_with_e0713(
            "noncopy_view_at_escape_neg.kova", NONCOPY_VIEW_AT_ESCAPE_NEG_SOURCE
        )
        self._assert_check_rejects_with_e0713(
            "noncopy_view_at_tail_escape_neg.kova", NONCOPY_VIEW_AT_TAIL_ESCAPE_NEG_SOURCE
        )

    def test_noncopy_view_mut_at_field_move_escape_rejected_with_e0713(self) -> None:
        self._assert_check_rejects_with_e0713(
            "noncopy_view_mut_at_field_escape_neg.kova",
            NONCOPY_VIEW_MUT_AT_FIELD_ESCAPE_NEG_SOURCE,
        )

    def test_noncopy_view_at_nested_closure_escape_rejected(self) -> None:
        self._assert_check_rejects_with_codes(
            "noncopy_view_at_nested_closure_escape_neg.kova",
            NONCOPY_VIEW_AT_NESTED_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0933", "E0713"},
        )

    def test_noncopy_view_at_named_move_fn_rejected_with_e0713(self) -> None:
        self._assert_check_rejects_with_e0713(
            "noncopy_view_at_named_move_fn_neg.kova",
            NONCOPY_VIEW_AT_NAMED_MOVE_FN_NEG_SOURCE,
        )
        self._assert_check_rejects_with_e0713(
            "noncopy_view_at_named_move_fn_alias_neg.kova",
            NONCOPY_VIEW_AT_NAMED_MOVE_FN_ALIAS_NEG_SOURCE,
        )
        self._assert_check_rejects_with_e0713(
            "noncopy_view_at_spoofed_with_det_neg.kova",
            NONCOPY_VIEW_AT_SPOOFED_WITH_DET_NEG_SOURCE,
        )

    def test_noncopy_view_at_subslice_capturing_closure_escape_rejected(self) -> None:
        self._assert_check_rejects_with_codes(
            "noncopy_view_at_subslice_borrow_closure_neg.kova",
            NONCOPY_VIEW_AT_SUBSLICE_BORROW_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0933", "E0712"},
        )
        self._assert_check_rejects_with_codes(
            "noncopy_view_at_subslice_move_closure_neg.kova",
            NONCOPY_VIEW_AT_SUBSLICE_MOVE_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0933", "E0712"},
        )
        self._assert_check_rejects_with_codes(
            "noncopy_view_mut_at_subslice_move_closure_neg.kova",
            NONCOPY_VIEW_MUT_AT_SUBSLICE_MOVE_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0933", "E0712"},
        )
        self._assert_check_rejects_with_codes(
            "composite_ref_closure_escape_neg.kova",
            COMPOSITE_REF_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0712"},
        )
        self._assert_check_rejects_with_codes(
            "unsafe_cell_slice_closure_escape_neg.kova",
            UNSAFE_CELL_SLICE_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0712"},
        )
        self._assert_check_rejects_with_codes(
            "transitive_nested_closure_escape_neg.kova",
            TRANSITIVE_NESTED_CLOSURE_ESCAPE_NEG_SOURCE,
            {"E0712"},
        )
        self._assert_check_rejects_with_codes(
            "named_view_at_slice_closure_leak_neg.kova",
            NAMED_VIEW_AT_SLICE_CLOSURE_LEAK_NEG_SOURCE,
            {"E0712"},
        )

    def test_noncopy_view_at_reentrant_container_mut_rejected_with_e0944(self) -> None:
        self._assert_check_rejects_with_codes(
            "noncopy_view_at_reentrant_mut_neg.kova",
            NONCOPY_VIEW_AT_REENTRANT_MUT_NEG_SOURCE,
            {"E0944"},
        )

    def test_noncopy_view_at_subslice_and_struct_escape_rejected_with_e0712(self) -> None:
        self._assert_check_rejects_with_codes(
            "noncopy_view_at_tail_slice_escape_neg.kova",
            NONCOPY_VIEW_AT_TAIL_SLICE_ESCAPE_NEG_SOURCE,
            {"E0712"},
        )
        self._assert_check_rejects_with_codes(
            "noncopy_view_at_struct_slice_escape_neg.kova",
            NONCOPY_VIEW_AT_STRUCT_SLICE_ESCAPE_NEG_SOURCE,
            {"E0712"},
        )


    def test_panic_inside_with_scope_traps_cleanly(self) -> None:
        panic_source = """\
import std.contracts.sim_caps.{active_clock}
import std.testing.sim.scoped.{SimWorld, clock_cap_slot, obs_cap_slot, rng_cap_slot}
import std.time.{now_mono_ns}

@test("panic inside unified with")
fn panic_in_with() -> void {
    let sim = SimWorld.seeded(909)
    defer sim.destroy()
    let clock = clock_cap_slot()
    let rng = rng_cap_slot()
    let obs = obs_cap_slot()
    with (mem: sim.fault_alloc, clock: sim.clock, rng: sim.rng, obs: sim.ledger) {
        assert_eq(now_mono_ns(), 1000001000)
        assert(active_clock().is_sim())
        assert_msg(false, "rfc0027-forced-panic-in-with")
    }
}
"""
        with tempfile.TemporaryDirectory(prefix="rfc0027-panic-") as tmpdir:
            src = Path(tmpdir) / "panic_with_test.kova"
            src.write_text(panic_source, encoding="utf-8")
            run = self.run_cli("test", str(src), cwd=Path(tmpdir))
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("rfc0027-forced-panic-in-with", run.stderr)


if __name__ == "__main__":
    unittest.main()
