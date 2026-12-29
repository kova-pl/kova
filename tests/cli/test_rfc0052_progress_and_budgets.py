"""RFC 0052 consolidated CLI & negative-check regression suite (KOV-1902, KOV-1917, KOV-2021).

Verifies:
1. Static `@no_suspend` rejection of `TaskMgr.drain_until()` (ensuring the
   `pir_coro_frame.kova` fix for `keel_vthread_join_cleanup` preserves
   `rt_suspend_contracts.kova` suspend effect checking).
2. Stackless & stackful parity of `TaskMgr.drain_until()` (`Pending`, `Drained`,
   `Canceled`, `Failed(code)`, `Invalid`) so timeout is NEVER inverted into `Drained`.
3. Full `TaskMgr.drain_until()` / `destroy_checked()` contract passes under `--sanitize=mem`.
4. All 3 RFC 0052 conformance suites (`kov1902_cleanup_progress.kova`,
   `kov1917_combined_stress.kova`, `kov2021_combined_budget.kova`) pass under
   `--sanitize=mem`.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve(strict=True)
    for rel in (
        "build/mega-rfc0052/kova.exe",
        "build/mega-rfc0052/kova",
        "build/kova.exe",
        "build/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand.resolve()
    raise RuntimeError("KOVA_BIN is not set and no built kova binary was found")


def kova_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["KOVA_NO_CACHE"] = "1"
    env["KEEL_FRONTEND_CACHE"] = "0"
    env["KEEL_CGU_CACHE"] = "0"
    return env


class Rfc0052ProgressAndBudgetsCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.env = kova_env()

    def run_kova(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.kova), *args],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def test_no_suspend_rejects_drain_until(self) -> None:
        source = """package rfc0052.neg_drain_check

import std.task.{TaskMgr}
import std.time.{Deadline}

@no_suspend
fn illegal_drain(mgr: TaskMgr) -> void {
    let _ = mgr.drain_until(Deadline.none())
}

fn main() -> void {
    let mgr = TaskMgr.local(1)
    defer mgr.destroy()
    illegal_drain(mgr)
}
"""
        with tempfile.TemporaryDirectory(prefix="kov1902-e0971-") as td:
            src = Path(td) / "neg_drain_check.kova"
            src.write_text(source, encoding="utf-8", newline="\n")
            res = self.run_kova("check", str(src))
            combined = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0, f"expected check failure:\n{combined}")
            self.assertIn("E0971", combined, f"expected exact E0971 diagnostic:\n{combined}")
            self.assertIn("illegal_drain", combined, f"expected illegal_drain in E0971:\n{combined}")
            self.assertIn("drain_until", combined, f"expected call chain reaching drain_until:\n{combined}")

    def test_drain_until_stackless_and_stackful_parity(self) -> None:
        source = """package rfc0052.drain_parity

import rt.atomic.{atomic_load_i64, atomic_store_i64}
import std.mem.{__alloc_state, __free_state}
import std.sync.{Channel}
import std.task.{TaskMgr, CleanupDrain, DrainErr, monotonic_now_ns}
import std.time.{Deadline}

fn drain_matches(actual: Result[CleanupDrain, DrainErr], expected: CleanupDrain) -> bool {
    return match actual {
        Ok(actual_drain) => match (actual_drain, expected) {
            (CleanupDrain.Drained, CleanupDrain.Drained) => true,
            (CleanupDrain.Pending, CleanupDrain.Pending) => true,
            _ => false,
        },
        Err(_) => false,
    }
}

fn drain_error_matches(actual: Result[CleanupDrain, DrainErr], expected: DrainErr) -> bool {
    return match actual {
        Err(actual_error) => match (actual_error, expected) {
            (DrainErr.Invalid, DrainErr.Invalid) => true,
            (DrainErr.Canceled, DrainErr.Canceled) => true,
            (DrainErr.Failed(actual_code), DrainErr.Failed(expected_code)) => actual_code == expected_code,
            _ => false,
        },
        Ok(_) => false,
    }
}

fn destroy_matches(actual: Result[void, DrainErr], expected: DrainErr) -> bool {
    return match actual {
        Err(actual_error) => match (actual_error, expected) {
            (DrainErr.Invalid, DrainErr.Invalid) => true,
            (DrainErr.Canceled, DrainErr.Canceled) => true,
            (DrainErr.Failed(actual_code), DrainErr.Failed(expected_code)) => actual_code == expected_code,
            _ => false,
        },
        Ok(_) => false,
    }
}

extern "C" fn keel_coro_yield()
@no_suspend
extern "C" fn kova_carrier_yield_once() -> void

fn work(mgr: TaskMgr) -> void {
    unsafe { keel_coro_yield() }
    defer {
        assert(mgr.report_cleanup_failure(52).is_ok())
    }
}

fn main() -> void {
    // 1. Local status parity (Pending, Failed(52), Invalid).
    let mgr = TaskMgr.local(1)
    assert(mgr.spawn(move || { work(mgr) }).is_ok())
    let expired = Deadline.at_ns(monotonic_now_ns() - 1000)
    // Timeout MUST return Pending (never falsely inverted to Drained!).
    assert(drain_matches(mgr.drain_until(expired), CleanupDrain.Pending))
    assert_eq(mgr.active(), 1)
    // Subsequent unbounded drain runs work + defer and surfaces cleanup failure 52.
    assert(drain_error_matches(mgr.drain_until(Deadline.none()), DrainErr.Failed(52)))
    assert_eq(mgr.active(), 0)
    assert(destroy_matches(mgr.destroy_checked(), DrainErr.Failed(52)))
    assert(drain_error_matches(mgr.drain_until(Deadline.none()), DrainErr.Invalid))

    // 2. Cooperative drain_until on a 1-worker isolated caller manager:
    //    queued sibling on the SAME worker unblocks the target manager without carrier stall!
    let dl = Deadline.at_ns(monotonic_now_ns() + 3_000_000_000)
    let t_in_box = __alloc_state(8)
    let d_in_box = __alloc_state(8)
    let d_ok_box = __alloc_state(8)
    defer { __free_state(t_in_box); __free_state(d_in_box); __free_state(d_ok_box) }
    let t_in = builtin.lossy_to[usize](t_in_box)
    let d_in = builtin.lossy_to[usize](d_in_box)
    let d_ok = builtin.lossy_to[usize](d_ok_box)
    atomic_store_i64(t_in, 0, .Relaxed)
    atomic_store_i64(d_in, 0, .Relaxed)
    atomic_store_i64(d_ok, 0, .Relaxed)

    let gate = Channel[i64].new(1)
    defer gate.destroy()
    let target = TaskMgr.isolated(1, 2)
    let caller = TaskMgr.isolated(1, 4)
    assert(target.spawn(move || {
        atomic_store_i64(t_in, 1, .Release)
        let _ = gate.recv()
    }).is_ok())
    while atomic_load_i64(t_in, .Acquire) == 0 {
        assert(!dl.expired())
        unsafe { kova_carrier_yield_once() }
    }
    assert(caller.spawn(move || {
        atomic_store_i64(d_in, 1, .Release)
        if drain_matches(target.drain_until(Deadline.none()), CleanupDrain.Drained) {
            atomic_store_i64(d_ok, 1, .Release)
        }
    }).is_ok())
    while atomic_load_i64(d_in, .Acquire) == 0 {
        assert(!dl.expired())
        unsafe { kova_carrier_yield_once() }
    }
    assert(caller.spawn(move || {
        assert(gate.send(1).is_ok())
    }).is_ok())
    assert(caller.join(dl))
    assert_eq(atomic_load_i64(d_ok, .Acquire), 1)
    assert(target.destroy_checked().is_ok())
    assert(caller.destroy_checked().is_ok())
    println("DRAIN_PARITY_OK")
}
"""
        with tempfile.TemporaryDirectory(prefix="kov1902-parity-") as td:
            src = Path(td) / "drain_parity.kova"
            src.write_text(source, encoding="utf-8", newline="\n")
            for mode in ("stackless", "stackful"):
                res = self.run_kova("run", str(src), f"--coro-mode={mode}", "--opt=2")
                self.assertEqual(
                    res.returncode,
                    0,
                    f"mode={mode} failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
                )
                self.assertIn("DRAIN_PARITY_OK", res.stdout)
                self.assertNotIn("carrier stalled", res.stderr, f"mode={mode} stalled carrier:\n{res.stderr}")

    def test_drain_until_full_contract_sanitize_mem(self) -> None:
        source = """package rfc0052.drain_full_contract

import std.task.{TaskMgr, CleanupDrain, DrainErr, SpawnErr, cancel_current}
import std.time.{Deadline, Duration}

fn spawn_error_matches(actual: Result[void, SpawnErr], expected: SpawnErr) -> bool {
    return match actual {
        Err(actual_error) => match (actual_error, expected) {
            (SpawnErr.Other, SpawnErr.Other) => true,
            (SpawnErr.Overloaded, SpawnErr.Overloaded) => true,
            (SpawnErr.ShuttingDown, SpawnErr.ShuttingDown) => true,
            (SpawnErr.TimedOut, SpawnErr.TimedOut) => true,
            (SpawnErr.Canceled, SpawnErr.Canceled) => true,
            (SpawnErr.UnresolvedPermit, SpawnErr.UnresolvedPermit) => true,
            _ => false,
        },
        Ok(_) => false,
    }
}

fn drain_matches(actual: Result[CleanupDrain, DrainErr], expected: CleanupDrain) -> bool {
    return match actual {
        Ok(actual_drain) => match (actual_drain, expected) {
            (CleanupDrain.Drained, CleanupDrain.Drained) => true,
            (CleanupDrain.Pending, CleanupDrain.Pending) => true,
            _ => false,
        },
        Err(_) => false,
    }
}

fn drain_error_matches(actual: Result[CleanupDrain, DrainErr], expected: DrainErr) -> bool {
    return match actual {
        Err(actual_error) => match (actual_error, expected) {
            (DrainErr.Invalid, DrainErr.Invalid) => true,
            (DrainErr.Canceled, DrainErr.Canceled) => true,
            (DrainErr.Failed(actual_code), DrainErr.Failed(expected_code)) => actual_code == expected_code,
            _ => false,
        },
        Ok(_) => false,
    }
}

fn destroy_matches(actual: Result[void, DrainErr], expected: DrainErr) -> bool {
    return match actual {
        Err(actual_error) => match (actual_error, expected) {
            (DrainErr.Invalid, DrainErr.Invalid) => true,
            (DrainErr.Canceled, DrainErr.Canceled) => true,
            (DrainErr.Failed(actual_code), DrainErr.Failed(expected_code)) => actual_code == expected_code,
            _ => false,
        },
        Ok(_) => false,
    }
}

@test
fn cleanup_stays_owned_after_timeout() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || {
        defer {
            assert(manager.report_cleanup_failure(42).is_ok())
            assert(manager.report_cleanup_failure(43) == Err(43))
        }
        assert(drain_error_matches(manager.drain_until(Deadline.none()), DrainErr.Invalid))
    }).is_ok())
    let expired = Deadline.after(Duration.zero())
    assert(drain_matches(manager.drain_until(expired), CleanupDrain.Pending))
    assert_eq(manager.active(), 1)
    assert(spawn_error_matches(manager.spawn(move || { assert(false) }), SpawnErr.ShuttingDown))
    assert(drain_error_matches(manager.drain_until(Deadline.none()), DrainErr.Failed(42)))
    assert_eq(manager.completed(), 1)
    assert(drain_error_matches(manager.drain_until(expired), DrainErr.Failed(42)))
    assert(destroy_matches(manager.destroy_checked(), DrainErr.Failed(42)))
    assert(drain_error_matches(manager.drain_until(Deadline.none()), DrainErr.Invalid))
}

@test
fn destructor_waits_for_cleanup() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || {
        defer { assert(manager.report_cleanup_failure(17).is_ok()) }
    }).is_ok())
    assert(destroy_matches(manager.destroy_checked(), DrainErr.Failed(17)))
    assert(destroy_matches(manager.destroy_checked(), DrainErr.Invalid))
}

@test
fn caller_cancel_does_not_claim_child_completion() {
    let caller = TaskMgr.local(1)
    defer caller.destroy()
    let children = TaskMgr.local(1)
    assert(children.spawn(move || {}).is_ok())
    assert(caller.spawn(move || {
        cancel_current()
        assert(drain_error_matches(children.drain_until(Deadline.none()), DrainErr.Canceled))
    }).is_ok())
    assert(caller.join(Deadline.none()))
    assert_eq(children.active(), 1)
    assert(drain_matches(children.drain_until(Deadline.none()), CleanupDrain.Drained))
    assert(children.destroy_checked().is_ok())
}
"""
        with tempfile.TemporaryDirectory(prefix="kov1902-drain-") as td:
            src = Path(td) / "drain_full_contract.kova"
            src.write_text(source, encoding="utf-8", newline="\n")
            res = self.run_kova("test", str(src), "--sanitize=mem")
            self.assertEqual(
                res.returncode,
                0,
                f"drain_full_contract failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
            )
            self.assertIn("[PASS] cleanup_stays_owned_after_timeout", res.stdout)
            self.assertIn("[PASS] destructor_waits_for_cleanup", res.stdout)
            self.assertIn("[PASS] caller_cancel_does_not_claim_child_completion", res.stdout)

    def test_rfc0052_conformance_suites_sanitize_mem(self) -> None:
        suites = (
            ("tests/conformance/kov1902_cleanup_progress.kova", 7),
            ("tests/conformance/kov1917_combined_stress.kova", 2),
            ("tests/conformance/kov2021_combined_budget.kova", 5),
        )
        for path, expected_passes in suites:
            with self.subTest(suite=path):
                res = self.run_kova("test", path, "--sanitize=mem", timeout=180)
                self.assertEqual(
                    res.returncode,
                    0,
                    f"{path} failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
                )
                passes = [line for line in res.stdout.splitlines() if line.startswith("[PASS] ")]
                self.assertEqual(
                    len(passes),
                    expected_passes,
                    f"{path}: expected {expected_passes} passes, got {passes}\n{res.stdout}",
                )


if __name__ == "__main__":
    unittest.main()
