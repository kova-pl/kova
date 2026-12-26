"""CLI integration tests for KOV-1876 (RFC-0037 / RFC-0023 Bounded Concurrency & Cancellation):

1. Full `tests/std_units/sim/bounded_conc_cancel_test.kova` execution (normal + `--sanitize=mem`).
2. JSON schema & honesty verification for bounded concurrency exploration:
   - Preserved reproducible traces for all 3 classes (`clean_completion`,
     `reordered_race_violation`, `cancellation_resource_leak`).
   - Explicit separation of `shared_invariant` vs `per_task_ownership` domains.
   - Honest bounded-exploration metadata (`exploration_depth`, `fairness_policy`,
     `fairness_bound`, `unexplored_schedule_count`, `is_bounded_exploration=true`,
     `is_universal_proof=false`, `uses_external_certificates=false`).
3. CLI `--replay` round-trip for shrunken race & cancellation-leak schedule tokens.
4. RFC-0023 built-in Z3 static verification fixtures (`conc_cancel_bounded_v2.kova` proved;
   `conc_cancel_disproved_v2.kova` disproved with exit 10; no `#938` external certificates).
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
UNIT_SUITE = ROOT / "tests/std_units/sim/bounded_conc_cancel_test.kova"
VERIFY_PROVED = ROOT / "tests/verify/conc_cancel_bounded_v2.kova"
VERIFY_DISPROVED = ROOT / "tests/verify/conc_cancel_disproved_v2.kova"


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


def find_z3() -> str | None:
    env_z3 = os.environ.get("Z3_BIN")
    if env_z3 and shutil.which(env_z3):
        return shutil.which(env_z3)
    return shutil.which("z3")


BOUNDED_JSON_DUMP_SOURCE = """\
import std.io.{println}
import std.testing.sim.concurrency.{
    ConcurrencyFixtureConfig,
    FairnessPolicy,
    explore_bounded_concurrency,
}

fn main() -> void {
    let combined = ConcurrencyFixtureConfig.combined_all_three_classes(187650)
    let rep_all = explore_bounded_concurrency(combined)
    println("COMBINED_JSON=" + rep_all.to_json())

    let mut depth_limited = ConcurrencyFixtureConfig.clean_release_before_suspend(187651)
    depth_limited.max_depth = 4
    let rep_depth = explore_bounded_concurrency(depth_limited)
    println("DEPTH_LIMITED_JSON=" + rep_depth.to_json())

    let mut fair_limited = ConcurrencyFixtureConfig.racy_reordered(187652)
    fair_limited.fairness_policy = FairnessPolicy.PreemptionBounded
    fair_limited.fairness_bound = 1
    let rep_fair = explore_bounded_concurrency(fair_limited)
    println("FAIR_LIMITED_JSON=" + rep_fair.to_json())
}
"""


RACE_CLI_REPLAY_SOURCE = """\
import std.testing.sim.{DecisionLog, STEP_TASK, YIELD_JITTER}
import std.testing.sim.concurrency.{
    ConcurrencyFixtureConfig,
    TASK_A_ID,
    TASK_B_ID,
    shared_race_predicate,
    shrink_concurrency_counterexample,
}

@test("shrink and replay concurrency race violation")
fn race_shrink_cli() -> void {
    let cfg = ConcurrencyFixtureConfig.racy_reordered(187660)
    let log = DecisionLog.new()
    defer log.destroy()
    assert(log.push(STEP_TASK, TASK_A_ID, 1))
    assert(log.push(STEP_TASK, TASK_A_ID, 2))
    assert(log.push(STEP_TASK, TASK_A_ID, 3))
    assert(log.push(YIELD_JITTER, TASK_A_ID, 1))
    assert(log.push(STEP_TASK, TASK_B_ID, 1))
    assert(log.push(STEP_TASK, TASK_B_ID, 2))
    let res = shrink_concurrency_counterexample(cfg, log, shared_race_predicate())
    if let Ok(move verified) = move res {
        assert_eq(verified.shrunk_steps(), 5)
        assert(verified.predicate_identity_preserved)
        verified.destroy()
        assert(false)
    }
}
"""

CANCEL_LEAK_CLI_REPLAY_SOURCE = """\
import std.testing.sim.{DecisionLog, INJECT_CANCEL, INJECT_LOCK_CONTEND, STEP_TASK, YIELD_JITTER}
import std.testing.sim.concurrency.{
    ConcurrencyFixtureConfig,
    TASK_A_ID,
    TASK_B_ID,
    ownership_cancel_leak_predicate,
    shrink_concurrency_counterexample,
}

@test("shrink and replay cancellation lock leak")
fn cancel_leak_shrink_cli() -> void {
    let cfg = ConcurrencyFixtureConfig.leaky_cancel_after_suspend(187661)
    let log = DecisionLog.new()
    defer log.destroy()
    assert(log.push(STEP_TASK, TASK_A_ID, 1))
    assert(log.push(STEP_TASK, TASK_A_ID, 2))
    assert(log.push(STEP_TASK, TASK_A_ID, 3))
    assert(log.push(INJECT_LOCK_CONTEND, TASK_B_ID, 1))
    assert(log.push(YIELD_JITTER, TASK_A_ID, 1))
    assert(log.push(INJECT_CANCEL, TASK_A_ID, 1))
    let res = shrink_concurrency_counterexample(cfg, log, ownership_cancel_leak_predicate())
    if let Ok(move verified) = move res {
        assert_eq(verified.shrunk_steps(), 4)
        assert(verified.predicate_identity_preserved)
        verified.destroy()
        assert(false)
    }
}
"""


class SimBoundedConcCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kova = resolve_kova()
        self.env = {
            **os.environ,
            "KOVA_SOURCE_ROOT": str(ROOT),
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
        expected = [
            "test_clean_release_before_suspend_all_schedules",
            "test_release_after_suspend_modes",
            "test_all_three_outcome_classes_and_domain_separation",
            "test_migration_aliasing_isolated_to_per_task_ownership",
            "test_shrink_preserves_exact_concurrency_predicates",
            "test_bounded_metadata_honesty_depth_fairness_and_budget",
            "test_runtime_two_task_mutex_cancel_clean_unwind",
        ]
        for name in expected:
            self.assertIn(f"[PASS] {name}", run.stdout, run.stdout)

    def test_unit_suite_passes_with_mem_sanitizer(self) -> None:
        run = self.run_cli("test", "--sanitize=mem", str(UNIT_SUITE))
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        self.assertIn("[PASS] test_all_three_outcome_classes_and_domain_separation", run.stdout)
        self.assertIn("[PASS] test_runtime_two_task_mutex_cancel_clean_unwind", run.stdout)

    def test_bounded_exploration_json_schema_honesty_and_three_trace_classes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1876-json-") as tmpdir:
            src = Path(tmpdir) / "bounded_dump.kova"
            src.write_text(BOUNDED_JSON_DUMP_SOURCE, encoding="utf-8")
            run = self.run_cli("run", str(src), cwd=Path(tmpdir))
            self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")

            payloads: dict[str, dict] = {}
            for line in run.stdout.splitlines():
                for key in ("COMBINED_JSON", "DEPTH_LIMITED_JSON", "FAIR_LIMITED_JSON"):
                    if line.startswith(f"{key}="):
                        payloads[key] = json.loads(line.split("=", 1)[1])

            self.assertEqual(set(payloads.keys()), {"COMBINED_JSON", "DEPTH_LIMITED_JSON", "FAIR_LIMITED_JSON"})

            comb = payloads["COMBINED_JSON"]
            self.assertEqual(comb["schema"], "kova.sim.bounded_concurrency.v1")
            self.assertEqual(comb["fixture"]["tasks"], 2)
            self.assertEqual(comb["fixture"]["locks"], 1)
            self.assertEqual(comb["fixture"]["cancellable_await_points"], 1)

            meta = comb["bounded_exploration"]
            self.assertIs(meta["is_bounded_exploration"], True)
            self.assertIs(meta["is_universal_proof"], False)
            self.assertIs(meta["uses_external_certificates"], False)
            self.assertIn("KOV-1815", meta["honesty_notice"])
            self.assertEqual(meta["exploration_depth"], 16)
            self.assertEqual(meta["fairness_policy"], "depth_bounded_exhaustive")

            traces = comb["preserved_traces"]
            self.assertIsNotNone(traces["clean_completion"])
            self.assertIsNotNone(traces["reordered_race_violation"])
            self.assertIsNotNone(traces["cancellation_resource_leak"])

            self.assertEqual(traces["clean_completion"]["check_domain"], "none")
            self.assertEqual(traces["reordered_race_violation"]["check_domain"], "shared_invariant")
            self.assertEqual(traces["cancellation_resource_leak"]["check_domain"], "per_task_ownership")
            self.assertTrue(traces["cancellation_resource_leak"]["cancel_injected_at_await"])

            for cls_name in ("clean_completion", "reordered_race_violation", "cancellation_resource_leak"):
                tr = traces[cls_name]
                self.assertTrue(tr["replay_token"].startswith("sim-v1:"), tr)
                env = tr["replay_envelope"]
                self.assertEqual(env["schema"], "kova.sim.replay_envelope.v1")
                self.assertEqual(env["replay_fidelity"], "controlled_sim_only")
                self.assertIs(env["full_production_replay_guaranteed"], False)

            depth_meta = payloads["DEPTH_LIMITED_JSON"]["bounded_exploration"]
            self.assertEqual(depth_meta["exploration_depth"], 4)
            self.assertGreater(depth_meta["truncated_schedules"], 0)
            self.assertGreater(depth_meta["unexplored_by_depth_bound"], 0)
            self.assertGreater(depth_meta["unexplored_schedule_count"], 0)
            self.assertEqual(payloads["DEPTH_LIMITED_JSON"]["outcomes"]["clean_completion"], 0)
            self.assertIs(depth_meta["is_universal_proof"], False)

            fair_meta = payloads["FAIR_LIMITED_JSON"]["bounded_exploration"]
            self.assertEqual(fair_meta["fairness_policy"], "preemption_bounded")
            self.assertEqual(fair_meta["fairness_bound"], 1)
            self.assertGreater(fair_meta["unexplored_by_fairness_bound"], 0)
            self.assertGreater(fair_meta["unexplored_schedule_count"], 0)
            self.assertIs(fair_meta["is_universal_proof"], False)

    def test_cli_replay_round_trip_for_race_and_cancel_leak_tokens(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1876-replay-") as tmpdir:
            race_src = Path(tmpdir) / "race_replay_test.kova"
            race_src.write_text(RACE_CLI_REPLAY_SOURCE, encoding="utf-8")
            race_first = self.run_cli("test", str(race_src), cwd=Path(tmpdir))
            self.assertNotEqual(race_first.returncode, 0)
            race_match = re.search(r"--replay (sim-v1:8761:9761:\S+)", race_first.stderr)
            self.assertIsNotNone(race_match, race_first.stderr)
            race_tok = race_match.group(1)
            # Race token shrank out YIELD_JITTER (6 -> 5 steps) and minimized step values.
            self.assertEqual(race_tok, "sim-v1:8761:9761:1,1,1.1,1,1.1,1,1.1,2,1.1,2,1")

            race_replay = self.run_cli("test", "--replay", race_tok, str(race_src), cwd=Path(tmpdir))
            self.assertNotEqual(race_replay.returncode, 0)
            self.assertIn(f"[replay] {race_tok}", race_replay.stderr)

            leak_src = Path(tmpdir) / "cancel_leak_replay_test.kova"
            leak_src.write_text(CANCEL_LEAK_CLI_REPLAY_SOURCE, encoding="utf-8")
            leak_first = self.run_cli("test", str(leak_src), cwd=Path(tmpdir))
            self.assertNotEqual(leak_first.returncode, 0)
            leak_match = re.search(r"--replay (sim-v1:8763:9763:\S+)", leak_first.stderr)
            self.assertIsNotNone(leak_match, leak_first.stderr)
            leak_tok = leak_match.group(1)
            # Cancel-leak token shrank out YIELD_JITTER + trailing step (6 -> 4 steps).
            self.assertEqual(leak_tok, "sim-v1:8763:9763:1,1,1.1,1,1.1,1,1.3,1,1")

            leak_replay = self.run_cli("test", "--replay", leak_tok, str(leak_src), cwd=Path(tmpdir))
            self.assertNotEqual(leak_replay.returncode, 0)
            self.assertIn(f"[replay] {leak_tok}", leak_replay.stderr)

    def test_rfc0023_static_verify_fixtures_without_external_certificates(self) -> None:
        z3 = find_z3()
        if not z3:
            self.skipTest("z3 not installed in environment")

        proved = self.run_cli("verify", "--json", "--solver", z3, str(VERIFY_PROVED))
        self.assertEqual(proved.returncode, 0, f"stdout:\n{proved.stdout}\nstderr:\n{proved.stderr}")
        payload = json.loads(proved.stdout)
        self.assertEqual(payload["schema"], "kova.verify.v1")
        self.assertEqual(payload["status"], "proved")
        self.assertEqual(payload["summary"]["goals_failed"], 0)
        self.assertEqual(payload["summary"]["goals_unknown"], 0)
        self.assertEqual(payload["summary"]["trusted_premise_count"], 0)

        for fn_name in (
            "buggy_hold_lock_across_suspend",
            "buggy_cancel_leaks_lock_and_token",
            "buggy_racy_unlock_mid_transfer",
            "buggy_migration_aliases_token",
        ):
            with self.subTest(fn=fn_name):
                disproved = self.run_cli(
                    "verify", "--json", "--solver", z3, "--fn", fn_name, str(VERIFY_DISPROVED)
                )
                self.assertEqual(
                    disproved.returncode,
                    10,
                    f"expected Z3 disproof (exit 10) for {fn_name}, got {disproved.returncode}\n"
                    f"stdout:\n{disproved.stdout}\nstderr:\n{disproved.stderr}",
                )
                dp = json.loads(disproved.stdout)
                self.assertEqual(dp["status"], "failed")
                self.assertGreaterEqual(dp["summary"]["goals_failed"], 1)


if __name__ == "__main__":
    unittest.main()
