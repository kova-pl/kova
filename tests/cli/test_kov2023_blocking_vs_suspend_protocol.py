#!/usr/bin/env python3
"""End-to-end compiler, analysis, diff, and runtime contrast tests for KOV-2023
(RFC 0035 / R27): Distinguishing Blocking OS/FFI, Cooperative Suspension,
CPU-Heavy Synchronous Drop, Pure Function Allocation, and Repeated Same-Effect Calls
WITHOUT adding a 6th core effect bit or stuffing call-count predicates into EffectMask.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def resolve_compiler() -> str:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return env_bin
    for candidate in (
        ROOT / "build" / "mega-proto-replay" / "kova.exe",
        ROOT / "build" / "mega-proto-replay" / "kova",
        ROOT / "build" / "kova.exe",
        ROOT / "build" / "kova",
    ):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("KOVA_BIN is not set and no built kova binary was found")


class Kov2023BlockingVsSuspendProtocolTests(unittest.TestCase):
    compiler: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.compiler = resolve_compiler()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-kov2023-")
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        return p

    def run_kova(self, *args: object, check_status: int | None = None) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [self.compiler, *[str(a) for a in args]],
            cwd=self.dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        if check_status is not None:
            self.assertEqual(
                res.returncode,
                check_status,
                f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}",
            )
        return res

    def emit_analysis(self, path: Path) -> dict:
        out = self.dir / f"{path.stem}.analysis.json"
        self.run_kova("check", str(path), "--emit-analysis", str(out), check_status=0)
        return json.loads(out.read_text(encoding="utf-8"))

    def fn_entry(self, analysis: dict, short_name: str) -> dict:
        matches = [
            f for f in analysis["functions"]
            if f["name"] == short_name or f["qualified_name"] == short_name or f["qualified_name"].endswith("." + short_name)
        ]
        self.assertTrue(matches, f"symbol {short_name!r} not in {[f['qualified_name'] for f in analysis['functions']]}")
        return matches[0]

    def test_scenario_a_blocking_and_unknown_ffi_never_auto_pass(self) -> None:
        # (a.1) Blocking-but-non-suspending FFI and unknown FFI PASS `@no_suspend` (direct ABI)
        #       while exposing explicit wait_reason, isolation_hint, and `unknown_ffi_auto_admitted: false`.
        ok_src = self.write(
            "ffi_blocking_and_unknown.kova",
            """\
package ffi_proto_a

extern "C" fn c_blocking_poll(fd: i32, timeout_ms: i32) -> i32
extern "C" fn vendor_unknown_native_op(x: i64) -> i64

@no_suspend
pub fn poll_blocking_os(fd: i32) -> i32 {
    return unsafe { c_blocking_poll(fd, 50) }
}

@no_suspend
pub fn call_unknown_ffi(x: i64) -> i64 {
    return unsafe { vendor_unknown_native_op(x) }
}

fn main() {}
""",
        )
        analysis = self.emit_analysis(ok_src)
        poll_fn = self.fn_entry(analysis, "poll_blocking_os")
        unk_fn = self.fn_entry(analysis, "call_unknown_ffi")

        self.assertEqual(poll_fn["effects"]["l3_entry_abi"], "direct")
        self.assertEqual(poll_fn["call_protocol"]["wait_reason"], "blocking_os_ffi")
        self.assertEqual(poll_fn["call_protocol"]["isolation_hint"], "offload_to_blocking_pool")
        self.assertFalse(poll_fn["call_protocol"]["unknown_ffi_auto_admitted"])
        self.assertFalse(poll_fn["call_protocol"]["no_suspend_promises_short_or_nonblocking"])
        self.assertEqual(poll_fn["call_protocol"]["effect_mask_dimensions"], 5)
        self.assertFalse(poll_fn["call_protocol"]["call_count_in_effect_mask"])
        self.assertIn("c_blocking_poll", poll_fn["call_protocol"]["call_chain"])

        self.assertEqual(unk_fn["effects"]["l3_entry_abi"], "direct")
        self.assertEqual(unk_fn["call_protocol"]["wait_reason"], "unknown_unmodeled_ffi")
        self.assertEqual(unk_fn["call_protocol"]["isolation_hint"], "require_explicit_ffi_summary_or_offload")
        self.assertFalse(unk_fn["call_protocol"]["unknown_ffi_auto_admitted"])
        self.assertIn("vendor_unknown_native_op", unk_fn["call_protocol"]["call_chain"])

        # (a.2) `kova diff effects --top-unknowns` classifies blocking & unknown FFI blockers and never auto-admits.
        analysis_path = self.dir / "ffi_blocking_and_unknown.analysis.json"
        diff_res = self.run_kova(
            "diff", "effects", str(analysis_path), str(analysis_path), "--top-unknowns",
            check_status=0,
        )
        diff_json = json.loads(diff_res.stdout)
        top = diff_json.get("top_unknowns", [])
        self.assertTrue(top, f"expected top_unknowns entries in {diff_json}")
        for item in top:
            self.assertIs(item["unknown_ffi_auto_admitted"], False, item)
            self.assertIn(item["wait_reason"], ("blocking_os_ffi", "unknown_unmodeled_ffi"), item)
            self.assertIn(
                item["isolation_hint"],
                ("offload_to_blocking_pool", "require_explicit_ffi_summary_or_offload"),
                item,
            )

        # (a.3) Unknown FFI MUST NOT auto-pass `@no_io`, `@pure`, `@no_alloc`, or `@no_panic` (with call-chain attribution).
        for attr, expected_code in (
            ("@no_io", "E0238"),
            ("@pure", "E0209"),
            ("@no_alloc", "E0219"),
            ("@no_panic", "E0239"),
        ):
            bad = self.write(
                f"reject_unknown_{attr[1:]}.kova",
                f"""\
package ffi_reject
extern "C" fn vendor_unknown_native_op(x: i64) -> i64
fn leaf_ffi(x: i64) -> i64 {{ return unsafe {{ vendor_unknown_native_op(x) }} }}
{attr}
pub fn guarded_entry(x: i64) -> i64 {{ return leaf_ffi(x) }}
fn main() {{}}
""",
            )
            res = self.run_kova("check", str(bad))
            combined = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, f"{attr} unexpectedly accepted unknown FFI!\n{combined}")
            self.assertIn(expected_code, combined, combined)
            self.assertIn("leaf_ffi", combined, combined)

    def test_scenario_b_suspending_nonblocking_wait_and_runtime_yield(self) -> None:
        # (b.1) True cooperative suspension is classified as `cooperative_suspend` with `resumable_l1_anchored` ABI.
        susp_src = self.write(
            "coop_suspend.kova",
            """\
package coop_proto_b
import std.sched.{yield}

fn yield_step() -> i64 {
    yield()
    return 42
}

pub fn cooperative_waiter() -> i64 {
    return yield_step()
}

fn main() {
    let v = cooperative_waiter()
    assert_eq(v, 42)
}
""",
        )
        analysis = self.emit_analysis(susp_src)
        waiter = self.fn_entry(analysis, "cooperative_waiter")
        self.assertEqual(waiter["effects"]["l3_entry_abi"], "resumable_l1_anchored")
        self.assertEqual(waiter["call_protocol"]["wait_reason"], "cooperative_suspend")
        self.assertEqual(
            waiter["call_protocol"]["isolation_hint"],
            "cooperative_yield_avoid_lock_across_suspend",
        )
        self.assertEqual(waiter["call_protocol"]["effect_mask_dimensions"], 5)

        # Runtime execution verifies true cooperative yield succeeds cleanly.
        self.run_kova("run", str(susp_src), check_status=0)

        # (b.2) `@no_suspend` rejects cooperative suspension with E0971 and full call-chain attribution.
        bad_susp = self.write(
            "reject_suspend.kova",
            """\
package coop_reject
import std.sched.{yield}

fn yield_step() -> i64 {
    yield()
    return 1
}

@no_suspend
pub fn must_not_suspend() -> i64 {
    return yield_step()
}

fn main() {}
""",
        )
        res = self.run_kova("check", str(bad_susp))
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("E0971", combined, combined)
        self.assertIn("yield_step", combined, combined)

    def test_scenario_c_cpu_heavy_sync_drop_passes_no_suspend_with_isolation_hint(self) -> None:
        # (c.1) Non-suspending CPU-heavy synchronous `Drop` PASSES `@no_suspend` (`direct` ABI),
        #       proving `@no_suspend` does NOT promise short or non-blocking execution,
        #       while `--emit-analysis` classifies `sync_cpu_heavy_drop` + `isolate_heavy_sync_drop_off_carrier`.
        heavy_drop_src = self.write(
            "heavy_sync_drop.kova",
            """\
package drop_proto_c

@unique
pub struct HeavyDrop {
    pub iterations: i64,
    pub acc: i64,
}

impl Drop for HeavyDrop {
    fn drop(mut self) {
        let mut i: i64 = 0
        let mut s: i64 = 0
        while i < self.iterations {
            s = s + (i * 3)
            i += 1
        }
        self.acc = s
    }
}

@no_suspend
pub fn run_with_heavy_drop(n: i64) -> i64 {
    let g = HeavyDrop { iterations: n, acc: 0 }
    return g.iterations
}

fn main() {
    let r = run_with_heavy_drop(128)
    assert_eq(r, 128)
}
""",
        )
        analysis = self.emit_analysis(heavy_drop_src)
        caller = self.fn_entry(analysis, "run_with_heavy_drop")
        drop_fn = self.fn_entry(analysis, "HeavyDrop.drop")

        self.assertEqual(caller["effects"]["l3_entry_abi"], "direct")
        self.assertEqual(caller["call_protocol"]["wait_reason"], "sync_cpu_heavy_drop")
        self.assertEqual(
            caller["call_protocol"]["isolation_hint"],
            "isolate_heavy_sync_drop_off_carrier",
        )
        self.assertFalse(caller["call_protocol"]["no_suspend_promises_short_or_nonblocking"])
        self.assertTrue(
            any(edge.endswith("HeavyDrop.drop") for edge in caller["call_protocol"]["sync_drop_edges"]),
            caller["call_protocol"],
        )
        self.assertEqual(drop_fn["effects"]["l3_entry_abi"], "direct")
        self.assertEqual(drop_fn["call_protocol"]["wait_reason"], "sync_cpu_heavy_drop")

        # Runtime execution verifies deterministic CPU-heavy sync Drop completes cleanly.
        self.run_kova("run", str(heavy_drop_src), check_status=0)

        # (c.2) Negative contrast: suspending `Drop` IS rejected under `@no_suspend` with E0971 & call-chain attribution.
        susp_drop = self.write(
            "reject_susp_drop.kova",
            """\
package drop_reject
import std.sched.{yield}

@unique
pub struct SuspDrop {
    pub x: i64,
}

impl Drop for SuspDrop {
    fn drop(mut self) {
        yield()
    }
}

@no_suspend
pub fn caller_with_susp_drop() -> i64 {
    let g = SuspDrop { x: 1 }
    return g.x
}

fn main() {}
""",
        )
        res = self.run_kova("check", str(susp_drop))
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("E0971", combined, combined)

    def test_scenario_d_pure_allocation_and_repeated_same_effect_calls(self) -> None:
        # (d.1) `@pure` allows allocation (`may_alloc` set, orthogonal to `PURE = NO_IO ∩ NO_GLOBAL_MUT`),
        #       while repeated same-effect calls (`emit_once` vs `emit_twice`) share IDENTICAL 5D `EffectMask`
        #       bits (`effect_flags` identical, `call_count_in_effect_mask: false`) and differ in `call_site_count`!
        src = self.write(
            "pure_alloc_and_repeat.kova",
            """\
package proto_d

@pure
pub fn pure_with_alloc(a: String, b: String) -> String {
    return a + b
}

pub fn io_commit(tag: String) -> i64 {
    println(tag)
    return 1
}

pub fn emit_once() -> i64 {
    return io_commit("commit-1")
}

pub fn emit_twice() -> i64 {
    let a = io_commit("commit-1")
    let b = io_commit("commit-2")
    return a + b
}

fn main() {
    let s = pure_with_alloc("ko", "va")
    assert_eq(s, "kova")
    let c1 = emit_once()
    let c2 = emit_twice()
    assert_eq(c1, 1)
    assert_eq(c2, 2)
}
""",
        )
        analysis = self.emit_analysis(src)
        pure_fn = self.fn_entry(analysis, "pure_with_alloc")
        once_fn = self.fn_entry(analysis, "emit_once")
        twice_fn = self.fn_entry(analysis, "emit_twice")

        # Pure allows allocation without needing a 6th effect bit.
        self.assertTrue(pure_fn["effects"]["may_alloc"])
        self.assertFalse(pure_fn["effects"]["may_io"])
        self.assertFalse(pure_fn["effects"]["impure"])
        self.assertTrue(pure_fn["call_protocol"]["pure_allows_allocation"])
        self.assertEqual(pure_fn["call_protocol"]["effect_mask_dimensions"], 5)

        # Repeated same-effect calls have IDENTICAL 5D `EffectMask` (`inferred_effects` & `effect_flags`),
        # ZERO call-count bits in `EffectMask`, while `call_protocol` attributes call counts separately!
        self.assertEqual(once_fn["effects"]["inferred_effects"], twice_fn["effects"]["inferred_effects"])
        self.assertEqual(once_fn["effects"]["effect_flags"], twice_fn["effects"]["effect_flags"])
        self.assertEqual(once_fn["effects"]["l3_entry_abi"], twice_fn["effects"]["l3_entry_abi"])
        self.assertEqual(once_fn["call_protocol"]["effect_mask_dimensions"], 5)
        self.assertFalse(once_fn["call_protocol"]["call_count_in_effect_mask"])
        self.assertFalse(twice_fn["call_protocol"]["call_count_in_effect_mask"])
        self.assertEqual(once_fn["call_protocol"]["call_site_count"], 1)
        self.assertEqual(twice_fn["call_protocol"]["call_site_count"], 2)
        self.assertEqual(twice_fn["call_protocol"]["max_repeated_same_callee"], 2)
        self.assertEqual(
            twice_fn["call_protocol"]["isolation_hint"],
            "enforce_call_count_in_protocol_layer",
        )

        # Runtime confirms both pure allocation and distinct protocol commit counts (1 vs 2).
        run_res = self.run_kova("run", str(src), check_status=0)
        self.assertEqual(run_res.stdout.splitlines().count("commit-1"), 2)
        self.assertEqual(run_res.stdout.splitlines().count("commit-2"), 1)

        # (d.2) Adding `@no_alloc` to `@pure` rejects the exact same allocation with E0219 + call-chain attribution.
        reject_alloc = self.write(
            "reject_pure_no_alloc.kova",
            """\
package proto_d_reject

fn concat_helper(a: String, b: String) -> String {
    return a + b
}

@pure
@no_alloc
pub fn pure_no_alloc_entry(a: String, b: String) -> String {
    return concat_helper(a, b)
}

fn main() {}
""",
        )
        res = self.run_kova("check", str(reject_alloc))
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("E0219", combined, combined)
        self.assertIn("concat_helper", combined, combined)

        # (d.3) `kova diff effects --check-compat` verifies that changing a function from 1 same-effect call to 2
        #       same-effect calls does NOT expand the 5D EffectMask (proving call count is NOT in EffectMask).
        v1 = self.write(
            "repeat_v1.kova",
            """\
package repeat_compat
pub fn io_commit(x: i64) -> i64 { println("c"); return x }
pub fn workflow(x: i64) -> i64 { return io_commit(x) }
fn main() {}
""",
        )
        v2 = self.write(
            "repeat_v2.kova",
            """\
package repeat_compat
pub fn io_commit(x: i64) -> i64 { println("c"); return x }
pub fn workflow(x: i64) -> i64 { let a = io_commit(x); return a + io_commit(x) }
fn main() {}
""",
        )
        a1 = self.dir / "v1.analysis.json"
        a2 = self.dir / "v2.analysis.json"
        self.run_kova("check", str(v1), "--emit-analysis", str(a1), check_status=0)
        self.run_kova("check", str(v2), "--emit-analysis", str(a2), check_status=0)
        diff = self.run_kova("diff", "effects", str(a1), str(a2), "--check-compat", check_status=0)
        dj = json.loads(diff.stdout)
        self.assertTrue(dj["compatible"], dj)

    def test_r1_mixed_blocking_suspend_transitive_ffi_and_non_drop_trait_method(self) -> None:
        # Findings #15, #16, #17:
        # - #15: Function calling BOTH `yield()` and blocking `c_blocking_poll` preserves blocking
        #        wait_reason + offload isolation hint alongside `resumable_l1_anchored` ABI!
        # - #16: Wrapper `outer_blocking_caller` -> `inner_blocking_wrapper` -> `c_blocking_poll`
        #        propagates `blocking_os_ffi` and witness call chain transitively (and same for unknown FFI).
        # - #17: Inherent `impl Plain { pub fn drop(self) -> i64 { while ... } }` with NO `impl Drop for Plain`
        #        is NOT misclassified as a `sync_cpu_heavy_drop` or implicit `sync_drop_edges`.
        src = self.write(
            "r1_protocol_regressions.kova",
            """\
package r1_proto
import std.sched.{yield}

extern "C" fn c_blocking_poll(fd: i32, timeout_ms: i32) -> i32
extern "C" fn vendor_unmodeled_c(x: i64) -> i64

fn inner_blocking_wrapper(fd: i32) -> i32 {
    return unsafe { c_blocking_poll(fd, 10) }
}

pub fn outer_blocking_caller(fd: i32) -> i32 {
    return inner_blocking_wrapper(fd)
}

fn inner_unknown_wrapper(x: i64) -> i64 {
    return unsafe { vendor_unmodeled_c(x) }
}

pub fn outer_unknown_caller(x: i64) -> i64 {
    return inner_unknown_wrapper(x)
}

pub fn yield_then_block(fd: i32) -> i32 {
    yield()
    return inner_blocking_wrapper(fd)
}

pub struct Plain {
    pub count: i64,
}

impl Plain {
    pub fn drop(self) -> i64 {
        let mut i: i64 = 0
        let mut acc: i64 = 0
        while i < self.count {
            acc = acc + i
            i += 1
        }
        return acc
    }
}

@no_suspend
pub fn use_plain_without_drop_trait(n: i64) -> i64 {
    let p = Plain { count: n }
    return p.count
}

fn main() {}
""",
        )
        analysis = self.emit_analysis(src)

        # #15: mixed cooperative suspend + blocking OS FFI.
        mixed = self.fn_entry(analysis, "yield_then_block")
        self.assertEqual(mixed["effects"]["l3_entry_abi"], "resumable_l1_anchored")
        self.assertTrue(mixed["call_protocol"]["has_blocking_os_ffi"])
        self.assertTrue(mixed["call_protocol"]["has_cooperative_suspend"])
        self.assertEqual(mixed["call_protocol"]["wait_reason"], "blocking_os_ffi")
        self.assertEqual(mixed["call_protocol"]["isolation_hint"], "offload_to_blocking_pool")
        self.assertIn("cooperative_suspend", mixed["call_protocol"]["secondary_wait_reasons"])

        # #16: transitive propagation through wrapper functions + witness call chains.
        outer_blk = self.fn_entry(analysis, "outer_blocking_caller")
        self.assertEqual(outer_blk["call_protocol"]["wait_reason"], "blocking_os_ffi")
        self.assertEqual(outer_blk["call_protocol"]["isolation_hint"], "offload_to_blocking_pool")
        self.assertIn("inner_blocking_wrapper", outer_blk["call_protocol"]["call_chain"])
        self.assertIn("c_blocking_poll", outer_blk["call_protocol"]["call_chain"])

        outer_unk = self.fn_entry(analysis, "outer_unknown_caller")
        self.assertEqual(outer_unk["call_protocol"]["wait_reason"], "unknown_unmodeled_ffi")
        self.assertEqual(outer_unk["call_protocol"]["isolation_hint"], "require_explicit_ffi_summary_or_offload")
        self.assertIn("inner_unknown_wrapper", outer_unk["call_protocol"]["call_chain"])
        self.assertIn("vendor_unmodeled_c", outer_unk["call_protocol"]["call_chain"])

        # #17: ordinary inherent `Plain.drop` without `impl Drop for Plain` is NOT a Drop trait impl.
        plain_drop = self.fn_entry(analysis, "Plain.drop")
        self.assertNotEqual(plain_drop["call_protocol"]["wait_reason"], "sync_cpu_heavy_drop")
        self.assertFalse(plain_drop["call_protocol"]["has_sync_cpu_heavy_drop"])
        use_plain = self.fn_entry(analysis, "use_plain_without_drop_trait")
        self.assertEqual(use_plain["call_protocol"]["sync_drop_edges"], [])
        self.assertNotEqual(use_plain["call_protocol"]["wait_reason"], "sync_cpu_heavy_drop")


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        os.environ.setdefault("KOVA_BIN", sys.argv.pop(1))
    unittest.main()
