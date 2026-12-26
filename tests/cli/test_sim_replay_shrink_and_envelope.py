"""CLI integration tests for KOV-1823 (RFC-0027 Sim + RFC-0037):

1. Full `tests/std_units/sim/sim_replay_shrink_envelope_test.kova` execution (normal + `--sanitize=mem`).
2. Predicate-preserving CLI `--replay` round-trip with a spurious-shrink trap
   (verifying the emitted `sim-v1:...` token preserves the exact target predicate
   and rejects spurious shrinks that trigger a different failure).
3. Replay envelope JSON schema verification for both controlled simulation runs
   (`controlled_sim_only`, `full_production_replay_guaranteed=false`) and runs with
   unmanaged FFI / wall-clock / unbound OS-RNG (`unreproducible_external` /
   `partial_with_limitations`, explicit `uncontrolled_inputs` & `replay_limitations`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
UNIT_SUITE = ROOT / "tests/std_units/sim/sim_replay_shrink_envelope_test.kova"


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


SPURIOUS_TRAP_REPLAY_SOURCE = """\
import std.testing.sim.{
    CLOCK_ADVANCE,
    DecisionLog,
    DecisionLogView,
    NET_DELIVER,
    NET_DROP,
    NODE_CRASH,
    NODE_REBOOT,
}
import std.testing.sim.contract_bridge.{
    PredicateGuardHandle,
    PredicateIdentity,
    shrink_verified_schedule,
}
import std.testing.sim.scoped.{
    SimWorld,
    clock_cap_slot,
    obs_cap_slot,
    rng_cap_slot,
}
import std.time.{now_mono_ns}

const INV_TARGET: u64 = 8301
const SITE_TARGET: u64 = 9301
const INV_SPURIOUS: u64 = 8302
const SITE_SPURIOUS: u64 = 9302

fn replay_cb(candidate_handle: i64, ctx: i64, outcome: i64) -> i32 {
    let guard = PredicateGuardHandle.from_ctx(ctx)
    guard.begin_replay()
    let view = DecisionLogView.from_replay(candidate_handle)
    let sim = SimWorld.seeded(builtin.bitcast[u64](guard.user_ctx()))
    defer sim.destroy()
    let clock = clock_cap_slot()
    let rng = rng_cap_slot()
    let obs = obs_cap_slot()
    with (mem: sim.fault_alloc, clock: sim.clock, rng: sim.rng, obs: sim.ledger) {
        let mut init = false
        let mut crashed = false
        for i in 0..view.len() {
            let Some(step) = view.get(i) else { return guard.finish_replay(false) }
            let _ = now_mono_ns()
            if step.kind == NODE_REBOOT && step.subject == 7 {
                init = true
            } else if step.kind == NODE_CRASH && step.subject == 7 {
                crashed = true
            } else if step.kind == NET_DELIVER && step.subject == 7 && step.value == 99 {
                let s = guard.check_assert(init, outcome, INV_SPURIOUS, SITE_SPURIOUS, "init_first", 0, 1)
                let t = guard.check_contract(!crashed, outcome, INV_TARGET, SITE_TARGET, "no_commit_after_crash", 99, 0)
                if s.violated || t.violated {
                    return guard.finish_replay(true)
                }
            }
        }
    }
    return guard.finish_replay(true)
}

@test("spurious-trap predicate-preserving shrink cli replay")
fn shrink_spurious_trap_cli() -> void {
    let log = DecisionLog.new()
    defer log.destroy()
    assert(log.push(CLOCK_ADVANCE, 0, 100))
    assert(log.push(NET_DROP, 1, 10))
    assert(log.push(NODE_REBOOT, 7, 1))
    assert(log.push(NET_DROP, 2, 20))
    assert(log.push(NODE_CRASH, 7, 1))
    assert(log.push(NET_DELIVER, 7, 99))
    assert(log.push(CLOCK_ADVANCE, 0, 200))
    let expected = PredicateIdentity.contract(INV_TARGET, SITE_TARGET, "no_commit_after_crash")
    let res = shrink_verified_schedule(log, 777, expected, 777, replay_cb)
    if let Ok(move verified) = move res {
        assert_eq(verified.shrunk_steps(), 3)
        assert(verified.predicate_identity_preserved)
        verified.destroy()
        assert(false)
    }
}
"""


ENVELOPE_JSON_DUMP_SOURCE = """\
import std.io.{println}
import std.testing.sim.{CLOCK_ADVANCE, DecisionLog, NET_DELIVER, NODE_CRASH}
import std.testing.sim.replay.{ReplayEnvelope}
import std.testing.sim.scoped.{SimWorld, clock_cap_slot, obs_cap_slot, rng_cap_slot}

fn main() -> void {
    let clock = clock_cap_slot()
    let rng = rng_cap_slot()
    let obs = obs_cap_slot()

    // 1. Controlled simulation envelope.
    let sim_a = SimWorld.seeded(2026)
    defer sim_a.destroy()
    with (mem: sim_a.fault_alloc, clock: sim_a.clock, rng: sim_a.rng, obs: sim_a.ledger) {
        let mut env = ReplayEnvelope.new(2026)
        defer env.destroy()
        let _ = env.record_clock_tick("step0")
        let _ = env.record_rng_draw("draw0")
        let _ = env.record_input("rpc", 1, 42, "append_entries")
        let log = DecisionLog.new()
        defer log.destroy()
        assert(log.push(NODE_CRASH, 1, 1))
        assert(log.push(NET_DELIVER, 1, 42))
        env.attach_decision_log(log.view())
        env.attach_sim_world_hash(sim_a.transcript_hash())
        println("CONTROLLED_JSON=" + env.to_json())
    }

    // 2. Unmanaged FFI + wall-clock envelope.
    let sim_b = SimWorld.seeded(2027)
    defer sim_b.destroy()
    with (mem: sim_b.fault_alloc, clock: sim_b.clock, rng: sim_b.rng, obs: sim_b.ledger) {
        let mut env = ReplayEnvelope.new(2027)
        defer env.destroy()
        let _ = env.record_clock_tick("before_ffi")
        env.record_wall_clock_access("std.time.unix_now_secs", "handler.kova:12", "wall clock timestamp")
        env.record_unmanaged_ffi("libc::getpid", "handler.kova:15", "unmanaged FFI bypasses sim")
        let log = DecisionLog.new()
        defer log.destroy()
        assert(log.push(CLOCK_ADVANCE, 0, 500))
        env.attach_decision_log(log.view())
        println("UNCONTROLLED_JSON=" + env.to_json())
    }
}
"""


class SimReplayShrinkAndEnvelopeTests(unittest.TestCase):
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
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )

    def test_unit_suite_passes_all_cases(self) -> None:
        run = self.run_cli("test", str(UNIT_SUITE))
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        expected_tests = [
            "test_predicate_preserving_shrink_and_spurious_rejection",
            "test_post_shrink_clears_stale_guard_state",
            "test_input_sequence_shrink_preserves_predicate",
            "test_replay_envelope_completeness_and_determinism",
            "test_uncontrolled_inputs_and_unmanaged_ffi_honesty",
            "test_nested_with_restoration_normal_error_panic_and_partial",
            "test_task_scope_cancellation_restores_nested_capabilities",
        ]
        for name in expected_tests:
            self.assertIn(f"[PASS] {name}", run.stdout, run.stdout)

    def test_unit_suite_passes_with_mem_sanitizer(self) -> None:
        run = self.run_cli("test", "--sanitize=mem", str(UNIT_SUITE))
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        self.assertIn("[PASS] test_predicate_preserving_shrink_and_spurious_rejection", run.stdout)
        self.assertIn("[PASS] test_task_scope_cancellation_restores_nested_capabilities", run.stdout)

    def test_spurious_trap_cli_replay_round_trip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1823-replay-") as tmpdir:
            src = Path(tmpdir) / "spurious_trap_test.kova"
            src.write_text(SPURIOUS_TRAP_REPLAY_SOURCE, encoding="utf-8")

            first = self.run_cli("test", str(src), cwd=Path(tmpdir))
            self.assertNotEqual(first.returncode, 0)
            match = re.search(r"trace_hash=([0-9a-f]+) --replay (sim-v1:\S+)", first.stderr)
            self.assertIsNotNone(match, first.stderr)
            token = match.group(2)
            # Must preserve NODE_REBOOT(10,7,1) + NODE_CRASH(9,7,1) + NET_DELIVER(6,7,99).
            self.assertEqual(token, "sim-v1:8301:9301:10,7,1.9,7,1.6,7,99")

            replay = self.run_cli("test", "--replay", token, str(src), cwd=Path(tmpdir))
            self.assertNotEqual(replay.returncode, 0)
            self.assertIn(f"[replay] {token}", replay.stderr)

            # Passing default log (without NODE_CRASH): normal `kova test` passes,
            # `--replay <valid_token>` reproduces `[replay] <token>`, and
            # `--replay <spurious_token>` (missing NODE_REBOOT -> hits INV_SPURIOUS) is rejected.
            passing_src = Path(tmpdir) / "spurious_trap_passing_default_test.kova"
            passing_src.write_text(
                SPURIOUS_TRAP_REPLAY_SOURCE.replace(
                    "    assert(log.push(NODE_CRASH, 7, 1))\n",
                    "",
                ),
                encoding="utf-8",
            )
            normal_pass = self.run_cli("test", str(passing_src), cwd=Path(tmpdir))
            self.assertEqual(
                normal_pass.returncode,
                0,
                f"stdout:\n{normal_pass.stdout}\nstderr:\n{normal_pass.stderr}",
            )

            replay_valid = self.run_cli("test", "--replay", token, str(passing_src), cwd=Path(tmpdir))
            self.assertNotEqual(replay_valid.returncode, 0)
            self.assertIn(f"[replay] {token}", replay_valid.stderr)

            spurious_token = "sim-v1:8301:9301:9,7,1.6,7,99"
            replay_spurious = self.run_cli(
                "test", "--replay", spurious_token, str(passing_src), cwd=Path(tmpdir)
            )
            self.assertNotEqual(replay_spurious.returncode, 0)
            self.assertNotIn(f"[replay] {spurious_token}", replay_spurious.stderr)

    def test_replay_envelope_json_schema_and_honesty(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1823-envelope-") as tmpdir:
            src = Path(tmpdir) / "envelope_dump.kova"
            src.write_text(ENVELOPE_JSON_DUMP_SOURCE, encoding="utf-8")
            run = self.run_cli("run", str(src), cwd=Path(tmpdir))
            self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")

            controlled_line = None
            uncontrolled_line = None
            for line in run.stdout.splitlines():
                if line.startswith("CONTROLLED_JSON="):
                    controlled_line = line.split("=", 1)[1]
                elif line.startswith("UNCONTROLLED_JSON="):
                    uncontrolled_line = line.split("=", 1)[1]
            self.assertIsNotNone(controlled_line, run.stdout)
            self.assertIsNotNone(uncontrolled_line, run.stdout)

            controlled = json.loads(controlled_line)
            self.assertEqual(controlled["schema"], "kova.sim.replay_envelope.v1")
            self.assertEqual(controlled["seed"], 2026)
            self.assertIn(controlled["platform"]["os"], {"macos", "linux", "windows"})
            self.assertIn(controlled["platform"]["arch"], {"aarch64", "x86_64"})
            self.assertEqual(
                controlled["platform"]["target"],
                f"{controlled['platform']['os']}-{controlled['platform']['arch']}",
            )
            self.assertEqual(controlled["replay_fidelity"], "controlled_sim_only")
            self.assertIs(controlled["full_production_replay_guaranteed"], False)
            self.assertEqual(controlled["uncontrolled_inputs"], [])
            self.assertEqual(len(controlled["virtual_clock_trace"]), 1)
            self.assertEqual(len(controlled["input_sequence"]), 1)
            self.assertEqual(controlled["schedule_trace"]["steps"], 2)
            self.assertTrue(any("NOT guaranteed" in lim for lim in controlled["replay_limitations"]))

            uncontrolled = json.loads(uncontrolled_line)
            self.assertEqual(uncontrolled["seed"], 2027)
            self.assertEqual(uncontrolled["replay_fidelity"], "unreproducible_external")
            self.assertIs(uncontrolled["full_production_replay_guaranteed"], False)
            kinds = [entry["kind"] for entry in uncontrolled["uncontrolled_inputs"]]
            self.assertEqual(kinds, ["host_wall_clock", "unmanaged_ffi"])
            symbols = [entry["symbol"] for entry in uncontrolled["uncontrolled_inputs"]]
            self.assertEqual(symbols, ["std.time.unix_now_secs", "libc::getpid"])
            self.assertTrue(any("unmanaged_ffi" in lim for lim in uncontrolled["replay_limitations"]))
            self.assertTrue(any("host_wall_clock" in lim for lim in uncontrolled["replay_limitations"]))


if __name__ == "__main__":
    unittest.main()
