"""Cross-domain acceptance CLI tests for KOV-1890 (RFC 0037 / RFC 0030 / RFC 0012):

Production Resource Profile (KOV-1814 `kova.obs-profile.v1`)
  -> Deterministic Controlled Simulation Scenario Importer (`kova obs profile-to-sim` & `std.testing.sim.profile_import`)
  -> Controlled `SimWorld` Replay & Predicate-Preserving Failure Shrinking (KOV-1823)
  -> RFC 0012 4-Tier Evidence Honesty (`measured`, `estimated`, `simulated`, `proved=NOT_PROVED`)
     across CLI text, JSON (`kova.sim.profile_acceptance.v1`), and Agent summary outputs.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
UNIT_SUITE = ROOT / "tests/std_units/sim/prod_profile_to_sim_acceptance_test.kova"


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


def host_obs_platform() -> tuple[str, str, str]:
    sys_name = platform.system().lower()
    os_name = "macos" if sys_name == "darwin" else ("windows" if sys_name.startswith("win") else "linux")
    mach = platform.machine().lower()
    arch_name = "arm64" if mach in ("arm64", "aarch64") else "x86_64"
    return f"{os_name}-{arch_name}", os_name, arch_name


def make_obs_profile(
    *,
    schema: str = "kova.obs-profile.v1",
    schema_version: int = 1,
    build_id: str = "build-prod-1890",
    plat: str | None = None,
    os_name: str | None = None,
    arch_name: str | None = None,
    total_events: int = 120,
    dropped_events: int = 0,
    lat_counts: tuple[int, int, int, int, int] = (60, 20, 12, 8, 0),
    lat_sum: int = 145000,
    lat_max: int = 28500,
    mem_counts: tuple[int, int, int, int, int] = (10, 8, 2, 0, 0),
    mem_sum: int = 250000,
    peak_alloc: int = 65536,
    peak_retained: int = 65536,
    arena_escapes: int = 0,
    quota_crossings: int = 0,
    watermark: int = 128,
    observed_premises: list[str] | None = None,
    uncovered_premises: list[dict[str, str]] | None = None,
) -> dict:
    h_plat, h_os, h_arch = host_obs_platform()
    plat = h_plat if plat is None else plat
    os_name = h_os if os_name is None else os_name
    arch_name = h_arch if arch_name is None else arch_name
    if observed_premises is None:
        observed_premises = [
            "build_identity",
            "platform_identity",
            "lossless_capture",
            "latency_distribution",
            "memory_allocation_envelope",
            "trusted_premise:order_size_bound",
        ]
    if uncovered_premises is None:
        uncovered_premises = []
    lat_n = sum(lat_counts)
    mem_n = sum(mem_counts)
    return {
        "schema": schema,
        "schema_version": schema_version,
        "metadata": {
            "build_id": build_id,
            "build_id_kind": 2,
            "platform": plat,
            "os": os_name,
            "arch": arch_name,
            "source_kind": "kova-capsule",
            "event_schema": "rfc-0031.v1",
            "run_id": "[REDACTED]",
            "scenario": "checkout_spike",
        },
        "sample_counts": {
            "total_events": total_events,
            "dropped_events": dropped_events,
            "span_events": lat_n,
            "wait_wake_events": 0,
            "mem_events": mem_n,
            "boundary_events": 2,
            "latency_samples": lat_n,
            "mem_samples": mem_n,
            "wait_samples": 0,
        },
        "coverage": {
            "status": "complete" if dropped_events == 0 and total_events > 0 else ("empty" if total_events == 0 else "partial"),
            "window_us": 60000,
        },
        "peaks": {
            "peak_alloc_bytes": peak_alloc,
            "total_alloc_bytes": mem_sum,
            "total_reclaim_bytes": mem_sum,
            "peak_retained_bytes": peak_retained,
            "arena_escapes": arena_escapes,
            "quota_crossings": quota_crossings,
            "pool_misses": 0,
            "peak_latency_us": lat_max,
            "peak_wait_us": 0,
            "max_boundary_watermark": watermark,
        },
        "histograms": [
            {
                "name": "latency_us",
                "unit": "us",
                "sample_count": lat_n,
                "sum": lat_sum,
                "min": 20 if lat_n else 0,
                "max": lat_max if lat_n else 0,
                "bucket_le": [100, 1000, 10000, 100000],
                "bucket_counts": list(lat_counts),
            },
            {
                "name": "alloc_bytes",
                "unit": "bytes",
                "sample_count": mem_n,
                "sum": mem_sum,
                "min": 512 if mem_n else 0,
                "max": peak_alloc if mem_n else 0,
                "bucket_le": [1024, 16384, 262144, 1048576],
                "bucket_counts": list(mem_counts),
            },
        ],
        "premises": {
            "observed": list(observed_premises),
            "uncovered": list(uncovered_premises),
        },
        "baseline_gate": {
            "enabled": False,
            "status": "NOT_CHECKED",
            "reason": "BASELINE_GATE_DISABLED",
        },
    }


SIM_RUNNER_SOURCE = """\
import std.fs.{read_to_string, write_string}
import std.io.{println}
import std.process.{env_get}
import std.testing.sim.profile_import.{
    default_scenario_config,
    default_sim_options,
    parse_prod_profile_json,
    run_profile_acceptance,
}

fn main() -> i64 {
    let prof_path = env_get("KOV1890_PROFILE_PATH") ?? { return 2 }
    let env_out_path = env_get("KOV1890_ENVELOPE_OUT") ?? { return 2 }
    let uncontrolled_mode = (env_get("KOV1890_UNCONTROLLED") ?? { "0" }) == "1"

    let text = read_to_string(prof_path) catch { return 3 }
    let Ok(move prof) = parse_prod_profile_json(text) else { return 4 }
    defer prof.destroy()

    let cfg = default_scenario_config()
    let mut opts = default_sim_options()
    if uncontrolled_mode {
        opts.inject_unmanaged_ffi = true
        opts.ffi_symbol = "libc::getpid"
        opts.ffi_site = "checkout_worker.kova:88"
        opts.inject_wall_clock = true
    }

    let rep = run_profile_acceptance(prof, None, cfg, opts)
    defer rep.destroy()

    write_string(env_out_path, rep.replay_envelope_json()) catch { return 5 }
    println("REPORT_JSON=" + rep.to_json())
    println("REPLAY_TOKEN=" + rep.replay_token)
    println("WORLD_HASH=" + f"{rep.sim_world_hash()}")
    println("REPEAT_VERIFIED=" + f"{rep.repeat_replay_verified}")
    return 0
}
"""


REPLAY_ROUNDTRIP_TEST_SOURCE = """\
import std.fs.{read_to_string}
import std.process.{env_get}
import std.testing.sim.{DecisionLog}
import std.testing.sim.contract_bridge.{PredicateIdentity, shrink_verified_schedule}
import std.testing.sim.profile_import.{
    INV_PROFILE_RESOURCE_SLA,
    SITE_PROFILE_RESOURCE_SLA,
    default_scenario_config,
    parse_prod_profile_json,
    profile_scenario_replay_cb,
    synthesize_sim_scenario,
}

@repr(.c)
struct Ctx {
    seed: u64,
    latency_sla_us: i64,
    mem_budget_bytes: i64,
    max_quota_traps: i64,
    last_world_hash: u64,
    last_peak_lat_us: i64,
    last_mem_bytes: i64,
    last_quota_traps: i64,
    last_triggered: u32,
    _pad: u32,
}

@test("kov1890 profile-derived controlled replay roundtrip")
fn kov1890_replay_roundtrip() -> void {
    let prof_path = env_get("KOV1890_PROFILE_PATH") ?? { assert(false); return }
    let text = read_to_string(prof_path) catch { assert(false); return }
    let Ok(move prof) = parse_prod_profile_json(text) else { assert(false); return }
    defer prof.destroy()

    let sc = synthesize_sim_scenario(prof, None, default_scenario_config())
    defer sc.destroy()
    let view = sc.decision_log_view()
    let log = DecisionLog.new()
    defer log.destroy()
    for i in 0..view.len() {
        if let Some(d) = view.get(i) {
            assert(log.push(d.kind, d.subject, d.value))
        }
    }

    let mut ctx = Ctx {
        seed: sc.envelope.derived_seed,
        latency_sla_us: 10000,
        mem_budget_bytes: 131072,
        max_quota_traps: 0,
        last_world_hash: 0,
        last_peak_lat_us: 0,
        last_mem_bytes: 0,
        last_quota_traps: 0,
        last_triggered: 0,
        _pad: 0,
    }
    let ctx_addr = builtin.lossy_to[i64](unsafe { builtin.addr(&ctx) })
    let expected = PredicateIdentity.contract(
        INV_PROFILE_RESOURCE_SLA,
        SITE_PROFILE_RESOURCE_SLA,
        "profile_resource_pressure_or_latency_sla",
    )
    let res = shrink_verified_schedule(log, sc.envelope.derived_seed, expected, ctx_addr, profile_scenario_replay_cb)
    if let Ok(move verified) = move res {
        assert(verified.predicate_identity_preserved)
        assert(verified.shrunk_steps() < verified.original_steps())
        assert_eq(verified.shrunk_steps(), 5)
        verified.destroy()
        assert(false)
    }
}
"""


class ProdProfileToSimKov1890Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.kova = resolve_kova()
        self._tmp = tempfile.TemporaryDirectory(prefix="kov1890_prof_to_sim_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.env = {
            **os.environ,
            "KOVA_DAEMON": "0",
            "KOVA_NO_CACHE": "1",
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KOVA_SOURCE_ROOT": str(ROOT),
        }

    def run_cli(
        self,
        *args: str,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [self.kova, *map(str, args)],
            cwd=cwd or ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )

    def write_json(self, name: str, payload: dict) -> Path:
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_native_unit_suite_normal_and_mem_sanitizer(self) -> None:
        expected_tests = [
            "test_clean_profile_import_shrink_and_identical_repeat_replay",
            "test_input_sequence_shrink_from_synthesized_profile_scenario",
            "test_drifted_and_lossy_degraded_profiles_downgrade_honestly",
            "test_schema_version_mismatch_rejected_honestly",
            "test_uncontrolled_external_inputs_downgrade_honestly",
            "test_within_envelope_passing_sim_never_claims_formal_proof",
            "test_malformed_profile_and_corrupted_histogram_rejected",
            "test_review_blockers_native_regressions",
        ]
        for extra in ([], ["--sanitize=mem"]):
            with self.subTest(extra=extra):
                res = self.run_cli("test", *extra, str(UNIT_SUITE))
                self.assertEqual(res.returncode, 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")
                for tname in expected_tests:
                    self.assertIn(f"[PASS] {tname}", res.stdout, res.stdout)

    def test_e2e_prod_profile_to_sim_shrink_replay_and_cli_formats(self) -> None:
        prof_path = self.write_json("prod_spike.json", make_obs_profile())

        # 1. CLI scenario synthesis before simulation run: simulated MUST be NOT_RUN, proved MUST be NOT_PROVED.
        pre = self.run_cli("obs", "profile-to-sim", str(prof_path), "--format", "json")
        self.assertEqual(pre.returncode, 0, f"stdout:\n{pre.stdout}\nstderr:\n{pre.stderr}")
        pre_doc = json.loads(pre.stdout)
        self.assertEqual(pre_doc["schema"], "kova.sim.profile_acceptance.v1")
        self.assertEqual(pre_doc["verdict"], "SCENARIO_SYNTHESIZED_NOT_RUN")
        self.assertIs(pre_doc["compatible"], True)
        self.assertIs(pre_doc["degraded"], False)
        self.assertIs(pre_doc["full_production_replay_guaranteed"], False)
        self.assertIs(pre_doc["formal_proof_claimed"], False)
        self.assertEqual(pre_doc["evidence_tiers"]["measured"]["status"], "MEASURED")
        self.assertEqual(pre_doc["evidence_tiers"]["estimated"]["status"], "ESTIMATED")
        self.assertEqual(pre_doc["evidence_tiers"]["simulated"]["status"], "NOT_RUN")
        self.assertEqual(pre_doc["evidence_tiers"]["proved"]["status"], "NOT_PROVED")
        self.assertGreaterEqual(pre_doc["evidence_tiers"]["estimated"]["synthesized_steps"], 9)

        # 2. Run controlled SimWorld + predicate-preserving shrink twice independently on the exact profile.
        runner_src = self.root / "sim_runner.kova"
        runner_src.write_text(SIM_RUNNER_SOURCE, encoding="utf-8")
        env_path_1 = self.root / "envelope_1.json"
        env_path_2 = self.root / "envelope_2.json"

        run1 = self.run_cli(
            "run",
            str(runner_src),
            cwd=self.root,
            extra_env={"KOV1890_PROFILE_PATH": str(prof_path), "KOV1890_ENVELOPE_OUT": str(env_path_1)},
        )
        self.assertEqual(run1.returncode, 0, f"stdout:\n{run1.stdout}\nstderr:\n{run1.stderr}")
        run2 = self.run_cli(
            "run",
            str(runner_src),
            cwd=self.root,
            extra_env={"KOV1890_PROFILE_PATH": str(prof_path), "KOV1890_ENVELOPE_OUT": str(env_path_2)},
        )
        self.assertEqual(run2.returncode, 0, f"stdout:\n{run2.stdout}\nstderr:\n{run2.stderr}")

        def parse_kv(stdout: str) -> dict[str, str]:
            out: dict[str, str] = {}
            for line in stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    out[k] = v
            return out

        kv1 = parse_kv(run1.stdout)
        kv2 = parse_kv(run2.stdout)
        self.assertEqual(kv1["REPEAT_VERIFIED"], "true")
        self.assertEqual(kv1["REPLAY_TOKEN"], kv2["REPLAY_TOKEN"])
        self.assertEqual(kv1["WORLD_HASH"], kv2["WORLD_HASH"])
        self.assertEqual(kv1["REPORT_JSON"], kv2["REPORT_JSON"])
        self.assertEqual(
            env_path_1.read_text(encoding="utf-8"),
            env_path_2.read_text(encoding="utf-8"),
        )
        token = kv1["REPLAY_TOKEN"]
        self.assertTrue(token.startswith("sim-v1:189002:189102:"), token)

        # 3. Combine production profile + real ReplayEnvelope via `kova obs profile-to-sim --envelope` in json, text, agent.
        res_json = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(env_path_1), "--json")
        self.assertEqual(res_json.returncode, 0, f"stdout:\n{res_json.stdout}\nstderr:\n{res_json.stderr}")
        doc = json.loads(res_json.stdout)
        self.assertEqual(doc["verdict"], "SIMULATED_COUNTEREXAMPLE_VERIFIED")
        self.assertEqual(doc["evidence_tiers"]["measured"]["status"], "MEASURED")
        self.assertEqual(doc["evidence_tiers"]["estimated"]["status"], "ESTIMATED")
        self.assertEqual(doc["evidence_tiers"]["simulated"]["status"], "SIMULATED_REPRODUCED")
        self.assertEqual(doc["evidence_tiers"]["simulated"]["replay_fidelity"], "controlled_sim_only")
        self.assertIs(doc["evidence_tiers"]["simulated"]["shrink_verified"], True)
        self.assertEqual(doc["evidence_tiers"]["simulated"]["replay_token"], token)
        self.assertLess(
            doc["evidence_tiers"]["simulated"]["predicate"]["shrunk_steps"],
            doc["evidence_tiers"]["simulated"]["predicate"]["original_steps"],
        )
        self.assertEqual(doc["evidence_tiers"]["simulated"]["predicate"]["shrunk_steps"], 5)
        self.assertIn("11,1,10001", token)
        self.assertIn("10,1,1", token)
        self.assertGreater(doc["evidence_tiers"]["simulated"]["predicate"]["rejected_different_predicate"], 0)
        self.assertEqual(doc["evidence_tiers"]["proved"]["status"], "NOT_PROVED")
        self.assertIs(doc["evidence_tiers"]["proved"]["formal_proof_claimed"], False)
        self.assertIs(doc["full_production_replay_guaranteed"], False)
        self.assertEqual(
            doc["evidence_tiers"]["estimated"]["derived_seed"],
            pre_doc["evidence_tiers"]["estimated"]["derived_seed"],
        )

        res_text = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(env_path_1), "--format", "text")
        self.assertEqual(res_text.returncode, 0, res_text.stderr)
        self.assertIn("[MEASURED production_profile]", res_text.stdout)
        self.assertIn("[ESTIMATED scenario_envelope]", res_text.stdout)
        self.assertIn("[SIMULATED controlled_replay]", res_text.stdout)
        self.assertIn("[PROVED formal_verification] status=NOT_PROVED", res_text.stdout)
        self.assertIn(token, res_text.stdout)

        res_agent = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(env_path_1), "--format", "agent")
        self.assertEqual(res_agent.returncode, 0, res_agent.stderr)
        self.assertIn("AGENT_SUMMARY", res_agent.stdout)
        self.assertIn("MEASURED(production_profile):", res_agent.stdout)
        self.assertIn("ESTIMATED(scenario_envelope):", res_agent.stdout)
        self.assertIn("SIMULATED(controlled_replay):", res_agent.stdout)
        self.assertIn("PROVED(formal_verification): status=NOT_PROVED", res_agent.stdout)
        self.assertIn("HONESTY_SIGNALS:", res_agent.stdout)
        self.assertIn(token, res_agent.stdout)

        # 4. CLI `kova test --replay sim-v1:...` round-trip reproducing the exact failure on a passing default profile!
        rt_src = self.root / "kov1890_replay_test.kova"
        rt_src.write_text(REPLAY_ROUNDTRIP_TEST_SOURCE, encoding="utf-8")

        # First confirm the failing profile emits the exact same token via `kova test`.
        fail_run = self.run_cli("test", str(rt_src), cwd=self.root, extra_env={"KOV1890_PROFILE_PATH": str(prof_path)})
        self.assertNotEqual(fail_run.returncode, 0)
        m = re.search(r"--replay (sim-v1:\S+)", fail_run.stderr)
        self.assertIsNotNone(m, fail_run.stderr)
        self.assertEqual(m.group(1), token)

        # On a passing default profile (low latency 900us), normal `kova test` passes,
        # `--replay <token>` reproduces the exact failing predicate, and a spurious token
        # (dropping NODE_REBOOT 10,1,1) is rejected!
        ok_prof_path = self.write_json(
            "prod_ok.json",
            make_obs_profile(lat_counts=(60, 20, 0, 0, 0), lat_sum=16000, lat_max=900, peak_alloc=16384, peak_retained=16384),
        )
        normal_pass = self.run_cli("test", str(rt_src), cwd=self.root, extra_env={"KOV1890_PROFILE_PATH": str(ok_prof_path)})
        self.assertEqual(normal_pass.returncode, 0, f"stdout:\n{normal_pass.stdout}\nstderr:\n{normal_pass.stderr}")

        replay_hit = self.run_cli(
            "test",
            "--replay",
            token,
            str(rt_src),
            cwd=self.root,
            extra_env={"KOV1890_PROFILE_PATH": str(ok_prof_path)},
        )
        self.assertNotEqual(replay_hit.returncode, 0)
        self.assertIn(f"[replay] {token}", replay_hit.stderr)

        spurious_token = "sim-v1:189002:189102:11,1,28500.6,1,28500"
        replay_spurious = self.run_cli(
            "test",
            "--replay",
            spurious_token,
            str(rt_src),
            cwd=self.root,
            extra_env={"KOV1890_PROFILE_PATH": str(ok_prof_path)},
        )
        self.assertNotEqual(replay_spurious.returncode, 0)
        self.assertNotIn(f"[replay] {spurious_token}", replay_spurious.stderr)

    def test_cli_drift_drops_missing_samples_and_version_mismatch(self) -> None:
        # 1. Baseline-vs-candidate drift (mean drift + bucket shift + watermark drift + premise drop).
        base_path = self.write_json(
            "base.json",
            make_obs_profile(lat_counts=(80, 15, 4, 1, 0), lat_sum=12000, lat_max=25000, watermark=100),
        )
        drifted_path = self.write_json(
            "drifted.json",
            make_obs_profile(
                lat_counts=(40, 20, 25, 15, 0),
                lat_sum=38000,
                lat_max=28500,
                watermark=180,
                observed_premises=["build_identity", "platform_identity", "lossless_capture", "latency_distribution", "memory_allocation_envelope"],
                uncovered_premises=[{"premise": "trusted_premise:order_size_bound", "reason": "SCENARIO_PREMISE_UNCOVERED"}],
            ),
        )
        res_drift = self.run_cli("obs", "profile-to-sim", str(drifted_path), "--baseline", str(base_path), "--format", "agent")
        self.assertEqual(res_drift.returncode, 0, res_drift.stderr)
        self.assertIn("verdict=DOWNGRADED_DEGRADED_PROFILE", res_drift.stdout)
        self.assertIn("profile_drift=true", res_drift.stdout)
        self.assertIn("MEAN_DRIFT", res_drift.stdout)
        self.assertIn("BUCKET_SHIFT_REGRESSION", res_drift.stdout)
        self.assertIn("BOUNDARY_WATERMARK_DRIFT", res_drift.stdout)
        self.assertIn("PREMISE_COVERAGE_DRIFT", res_drift.stdout)
        self.assertIn("PROVED(formal_verification): status=NOT_PROVED", res_drift.stdout)

        # --strict exits 1 on drifted profile.
        res_drift_strict = self.run_cli("obs", "profile-to-sim", str(drifted_path), "--baseline", str(base_path), "--strict", "--json")
        self.assertEqual(res_drift_strict.returncode, 1, res_drift_strict.stdout)

        # 2. Companion #947 kova.obs-profile-diff.v1 JSON via --diff.
        diff_path = self.write_json(
            "diff.json",
            {
                "schema": "kova.obs-profile-diff.v1",
                "schema_version": 1,
                "verdict": "DRIFT_DETECTED",
                "compatible": True,
                "delta_valid": True,
                "findings": ["DRIFT_DETECTED", "PEAK_REGRESSION"],
                "mismatch_reasons": [],
                "drift": {
                    "detected": True,
                    "reasons": ["DISTRIBUTION_DRIFT"],
                    "dropped_premises": ["trusted_premise:order_size_bound"],
                    "new_uncovered_premises": ["trusted_premise:order_size_bound"],
                },
            },
        )
        clean_path = self.write_json("clean_for_diff.json", make_obs_profile())
        res_diff = self.run_cli("obs", "profile-to-sim", str(clean_path), "--diff", str(diff_path), "--json")
        self.assertEqual(res_diff.returncode, 0, res_diff.stderr)
        doc_diff = json.loads(res_diff.stdout)
        self.assertTrue(doc_diff["profile_drift"]["detected"])
        self.assertIn("DISTRIBUTION_DRIFT", doc_diff["profile_drift"]["reasons"])
        self.assertIn("PEAK_REGRESSION", doc_diff["profile_drift"]["reasons"])

        # 3. Dropped events + missing samples.
        lossy_path = self.write_json(
            "lossy.json",
            make_obs_profile(total_events=20, dropped_events=9, lat_counts=(0, 0, 0, 0, 0), lat_sum=0, lat_max=0),
        )
        res_lossy = self.run_cli("obs", "profile-to-sim", str(lossy_path), "--format", "agent")
        self.assertEqual(res_lossy.returncode, 0, res_lossy.stderr)
        self.assertIn("dropped_events=9", res_lossy.stdout)
        self.assertIn("missing_samples=true", res_lossy.stdout)
        self.assertIn("DROPPED_EVENTS", res_lossy.stdout)
        self.assertIn("MISSING_LATENCY_SAMPLES", res_lossy.stdout)

        # 4. Platform mismatch.
        other_plat_path = self.write_json(
            "other_plat.json",
            make_obs_profile(plat="linux-x86_64", os_name="linux", arch_name="x86_64"),
        )
        res_plat = self.run_cli(
            "obs", "profile-to-sim", str(other_plat_path), "--host-platform", "macos-aarch64", "--json"
        )
        self.assertEqual(res_plat.returncode, 0, res_plat.stderr)
        doc_plat = json.loads(res_plat.stdout)
        self.assertIn("PLATFORM_MISMATCH", doc_plat["degradation_reasons"])
        self.assertEqual(doc_plat["verdict"], "DOWNGRADED_DEGRADED_PROFILE")

        # 5. Schema version mismatch -> rejected with exit code 1 and suppressed estimate.
        v2_path = self.write_json("v2.json", make_obs_profile(schema_version=2))
        res_v2 = self.run_cli("obs", "profile-to-sim", str(v2_path), "--json")
        self.assertEqual(res_v2.returncode, 1, res_v2.stdout)
        doc_v2 = json.loads(res_v2.stdout)
        self.assertFalse(doc_v2["compatible"])
        self.assertEqual(doc_v2["verdict"], "REJECTED_INCOMPATIBLE_PROFILE")
        self.assertEqual(doc_v2["evidence_tiers"]["measured"]["status"], "INCOMPATIBLE")
        self.assertEqual(doc_v2["evidence_tiers"]["estimated"]["status"], "SUPPRESSED")
        self.assertEqual(doc_v2["evidence_tiers"]["simulated"]["status"], "NOT_RUN")
        self.assertEqual(doc_v2["evidence_tiers"]["proved"]["status"], "NOT_PROVED")
        self.assertIn("SCHEMA_VERSION_MISMATCH", doc_v2["degradation_reasons"])

    def test_cli_uncontrolled_inputs_and_forged_envelope_honesty(self) -> None:
        prof_path = self.write_json("prof_unctrl.json", make_obs_profile())
        runner_src = self.root / "sim_runner_unctrl.kova"
        runner_src.write_text(SIM_RUNNER_SOURCE, encoding="utf-8")
        env_out = self.root / "unctrl_env.json"

        run = self.run_cli(
            "run",
            str(runner_src),
            cwd=self.root,
            extra_env={
                "KOV1890_PROFILE_PATH": str(prof_path),
                "KOV1890_ENVELOPE_OUT": str(env_out),
                "KOV1890_UNCONTROLLED": "1",
            },
        )
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")

        ag = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(env_out), "--format", "agent")
        self.assertEqual(ag.returncode, 0, ag.stderr)
        self.assertIn("verdict=DOWNGRADED_UNCONTROLLED_INPUTS", ag.stdout)
        self.assertIn("fidelity=unreproducible_external", ag.stdout)
        self.assertIn("uncontrolled_inputs=2", ag.stdout)
        self.assertIn("UNCONTROLLED_EXTERNAL_INPUTS:", ag.stdout)
        self.assertIn("unmanaged_ffi:libc::getpid@checkout_worker.kova:88", ag.stdout)
        self.assertIn("PROVED(formal_verification): status=NOT_PROVED", ag.stdout)

        # --strict exits 1 on uncontrolled inputs.
        strict_res = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(env_out), "--strict", "--json")
        self.assertEqual(strict_res.returncode, 1, strict_res.stdout)

        # Tampered envelope falsely claiming full_production_replay_guaranteed=true MUST be rejected!
        forged_env = json.loads(env_out.read_text(encoding="utf-8"))
        forged_env["full_production_replay_guaranteed"] = True
        forged_path = self.write_json("forged_env.json", forged_env)
        forged_res = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(forged_path), "--json")
        self.assertEqual(forged_res.returncode, 1, forged_res.stdout)
        forged_doc = json.loads(forged_res.stdout)
        self.assertIn("FORGED_FULL_PRODUCTION_REPLAY_CLAIM", forged_doc["degradation_reasons"])
        self.assertIs(forged_doc["full_production_replay_guaranteed"], False)

    def test_cli_malformed_inputs_exit_2(self) -> None:
        bad_json = self.root / "bad.json"
        bad_json.write_text('{"schema": "kova.obs-profile.v1"', encoding="utf-8")
        res_bad = self.run_cli("obs", "profile-to-sim", str(bad_json), "--json")
        self.assertEqual(res_bad.returncode, 2)

        broken = copy.deepcopy(make_obs_profile())
        broken["histograms"][0]["bucket_counts"] = [1, 1, 1, 1, 1]
        broken_path = self.write_json("broken_hist.json", broken)
        res_broken = self.run_cli("obs", "profile-to-sim", str(broken_path), "--json")
        self.assertEqual(res_broken.returncode, 2)
        self.assertIn("bucket_counts sum", res_broken.stderr)

        good = self.write_json("good.json", make_obs_profile())
        res_both = self.run_cli("obs", "profile-to-sim", str(good), "--diff", str(good), "--baseline", str(good))
        self.assertEqual(res_both.returncode, 2)

        res_fmt = self.run_cli("obs", "profile-to-sim", str(good), "--format", "xml")
        self.assertEqual(res_fmt.returncode, 2)

        # Extreme i64::MAX peak_retained_bytes must NOT overflow-trap, and --out must write cleanly.
        huge_peak = make_obs_profile(peak_retained=9223372036854775807, peak_alloc=9223372036854775807)
        huge_path = self.write_json("huge_peak.json", huge_peak)
        out_file = self.root / "huge_out.json"
        res_huge = self.run_cli("obs", "profile-to-sim", str(huge_path), "--json", "--out", str(out_file))
        self.assertEqual(res_huge.returncode, 0, res_huge.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8"), res_huge.stdout.strip())
        huge_doc = json.loads(res_huge.stdout)
        self.assertEqual(huge_doc["evidence_tiers"]["proved"]["status"], "NOT_PROVED")

    def test_review_blockers_1_to_7_adversarial_regressions(self) -> None:
        h_plat, h_os, h_arch = host_obs_platform()
        prof = make_obs_profile()
        prof_path = self.write_json("r2_prof.json", prof)

        # Get derived seed first.
        pre = self.run_cli("obs", "profile-to-sim", str(prof_path), "--json")
        self.assertEqual(pre.returncode, 0, pre.stderr)
        derived_seed = json.loads(pre.stdout)["evidence_tiers"]["estimated"]["derived_seed"]

        def make_valid_env(**overrides) -> dict:
            base = {
                "schema": "kova.sim.replay_envelope.v1",
                "seed": derived_seed,
                "platform": {"os": h_os, "arch": "aarch64" if h_arch == "arm64" else h_arch, "target": f"{h_os}-{'aarch64' if h_arch == 'arm64' else h_arch}"},
                "replay_fidelity": "controlled_sim_only",
                "full_production_replay_guaranteed": False,
                "capabilities": {"clock_managed": True, "rng_managed": True, "obs_managed": True},
                "schedule_trace": {"steps": 5, "transcript_hash": 123, "sim_world_hash": 456, "replay_token": "sim-v1:189002:189102:10,1,1"},
                "predicate": {
                    "kind": "contract",
                    "invariant_id": 189002,
                    "fail_site": 189102,
                    "label": "profile_resource_pressure_or_latency_sla",
                    "fingerprint": 999,
                    "pre_shrink_verified": True,
                    "post_shrink_verified": True,
                    "identity_preserved": True,
                    "original_steps": 10,
                    "shrunk_steps": 5,
                    "candidates_tested": 20,
                    "rejected_different_predicate": 2,
                    "rejected_passing_candidates": 5,
                },
                "uncontrolled_inputs": [],
                "replay_limitations": ["Scoped replay boundary"],
            }
            base.update(overrides)
            return base

        # Blocker 1: Unverified failing-predicate shrink in --envelope -> SIMULATED_SHRINK_FAILED, rc=1!
        unver_env = make_valid_env()
        unver_env["predicate"]["post_shrink_verified"] = False
        unver_env["predicate"]["identity_preserved"] = False
        unver_path = self.write_json("r2_unver_env.json", unver_env)
        r_b1 = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(unver_path), "--strict", "--json")
        self.assertEqual(r_b1.returncode, 1, r_b1.stdout)
        d_b1 = json.loads(r_b1.stdout)
        self.assertEqual(d_b1["verdict"], "SIMULATED_SHRINK_FAILED")
        self.assertTrue(d_b1["degraded"])
        self.assertIn("UNVERIFIED_SHRINK_PREDICATE", d_b1["degradation_reasons"])

        # Blocker 2: Duplicate JSON keys in profile AND envelope -> exit 2!
        dup_prof_path = self.root / "r2_dup_prof.json"
        dup_prof_text = json.dumps(prof).replace('"dropped_events": 0', '"dropped_events": 99, "dropped_events": 0', 1)
        dup_prof_path.write_text(dup_prof_text, encoding="utf-8")
        r_b2_prof = self.run_cli("obs", "profile-to-sim", str(dup_prof_path), "--strict", "--json")
        self.assertEqual(r_b2_prof.returncode, 2, r_b2_prof.stdout)
        self.assertIn("duplicate JSON key", r_b2_prof.stderr)

        dup_env_path = self.root / "r2_dup_env.json"
        dup_env_text = json.dumps(make_valid_env()).replace(
            '"replay_fidelity": "controlled_sim_only"',
            '"replay_fidelity": "unreproducible_external", "replay_fidelity": "controlled_sim_only"',
            1,
        )
        dup_env_path.write_text(dup_env_text, encoding="utf-8")
        r_b2_env = self.run_cli("obs", "profile-to-sim", str(prof_path), "--envelope", str(dup_env_path), "--strict", "--json")
        self.assertEqual(r_b2_env.returncode, 2, r_b2_env.stdout)
        self.assertIn("duplicate JSON key", r_b2_env.stderr)

        # Blocker 3: Forged full_production_replay_guaranteed / formal_proof_claimed in profile JSON -> rc=1!
        forged_prof = copy.deepcopy(prof)
        forged_prof["full_production_replay_guaranteed"] = True
        forged_prof["formal_proof_claimed"] = True
        forged_prof_path = self.write_json("r2_forged_prof.json", forged_prof)
        r_b3 = self.run_cli("obs", "profile-to-sim", str(forged_prof_path), "--json")
        self.assertEqual(r_b3.returncode, 1, r_b3.stdout)
        d_b3 = json.loads(r_b3.stdout)
        self.assertEqual(d_b3["verdict"], "REJECTED_FORGED_EVIDENCE_CLAIM")
        self.assertIn("FORGED_FULL_PRODUCTION_REPLAY_CLAIM", d_b3["degradation_reasons"])
        self.assertIn("FORGED_FORMAL_PROOF_CLAIM", d_b3["degradation_reasons"])
        self.assertIs(d_b3["full_production_replay_guaranteed"], False)
        self.assertIs(d_b3["formal_proof_claimed"], False)

        # Blocker 4: Missing required sections, empty coverage.status, negative window_us, histogram mismatch,
        # envelope platform mismatch, envelope seed==0 mismatch, missing schedule_trace!
        missing_sec = copy.deepcopy(prof)
        del missing_sec["peaks"]
        del missing_sec["histograms"]
        del missing_sec["premises"]
        r_b4_sec = self.run_cli("obs", "profile-to-sim", str(self.write_json("r2_miss_sec.json", missing_sec)), "--json")
        self.assertEqual(r_b4_sec.returncode, 2, r_b4_sec.stdout)

        empty_cov = copy.deepcopy(prof)
        empty_cov["coverage"]["status"] = ""
        r_b4_cov = self.run_cli("obs", "profile-to-sim", str(self.write_json("r2_empty_cov.json", empty_cov)), "--json")
        self.assertEqual(r_b4_cov.returncode, 2, r_b4_cov.stdout)

        neg_win = copy.deepcopy(prof)
        neg_win["coverage"]["window_us"] = -500
        r_b4_win = self.run_cli("obs", "profile-to-sim", str(self.write_json("r2_neg_win.json", neg_win)), "--json")
        self.assertEqual(r_b4_win.returncode, 2, r_b4_win.stdout)

        # Envelope platform mismatch & seed==0 mismatch.
        other_os, other_arch = ("linux", "x86_64") if h_os != "linux" else ("macos", "aarch64")
        wrong_plat_env = make_valid_env(platform={"os": other_os, "arch": other_arch, "target": f"{other_os}-{other_arch}"})
        r_b4_eplat = self.run_cli(
            "obs", "profile-to-sim", str(prof_path),
            "--envelope", str(self.write_json("r2_eplat.json", wrong_plat_env)),
            "--strict", "--json",
        )
        self.assertEqual(r_b4_eplat.returncode, 1, r_b4_eplat.stdout)
        self.assertIn("ENVELOPE_PLATFORM_MISMATCH", json.loads(r_b4_eplat.stdout)["degradation_reasons"])

        zero_seed_env = make_valid_env(seed=0)
        r_b4_zseed = self.run_cli(
            "obs", "profile-to-sim", str(prof_path),
            "--envelope", str(self.write_json("r2_zseed.json", zero_seed_env)),
            "--strict", "--json",
        )
        self.assertEqual(r_b4_zseed.returncode, 1, r_b4_zseed.stdout)
        self.assertIn("ENVELOPE_SEED_MISMATCH", json.loads(r_b4_zseed.stdout)["degradation_reasons"])

        no_sched_env = make_valid_env()
        del no_sched_env["schedule_trace"]
        r_b4_nosched = self.run_cli(
            "obs", "profile-to-sim", str(prof_path),
            "--envelope", str(self.write_json("r2_nosched.json", no_sched_env)),
            "--json",
        )
        self.assertEqual(r_b4_nosched.returncode, 2, r_b4_nosched.stdout)

        # Blocker 5: Unsorted/negative bucket_le, --baseline peak+wait_us regression, incompatible --diff with empty findings, baseline_gate FAIL.
        bad_le = copy.deepcopy(prof)
        bad_le["histograms"][0]["bucket_le"] = [10000, -50, 500, 10]
        r_b5_le = self.run_cli("obs", "profile-to-sim", str(self.write_json("r2_bad_le.json", bad_le)), "--json")
        self.assertEqual(r_b5_le.returncode, 2, r_b5_le.stdout)

        base_p5 = make_obs_profile(lat_max=500, arena_escapes=0, quota_crossings=0)
        base_p5["histograms"].append({
            "name": "wait_us", "unit": "us", "sample_count": 20, "sum": 200, "min": 5, "max": 20,
            "bucket_le": [100, 1000, 10000, 100000], "bucket_counts": [20, 0, 0, 0, 0],
        })
        base_p5["sample_counts"]["wait_samples"] = 20
        cand_p5 = copy.deepcopy(base_p5)
        cand_p5["peaks"]["peak_latency_us"] = 95000
        cand_p5["peaks"]["arena_escapes"] = 50
        cand_p5["peaks"]["quota_crossings"] = 25
        cand_p5["histograms"][2]["sum"] = 800000
        cand_p5["histograms"][2]["bucket_counts"] = [0, 0, 10, 10, 0]
        r_b5_base = self.run_cli(
            "obs", "profile-to-sim",
            str(self.write_json("r2_cand_p5.json", cand_p5)),
            "--baseline", str(self.write_json("r2_base_p5.json", base_p5)),
            "--strict", "--json",
        )
        self.assertEqual(r_b5_base.returncode, 1, r_b5_base.stdout)
        d_b5_base = json.loads(r_b5_base.stdout)
        self.assertIn("PEAK_REGRESSION", d_b5_base["degradation_reasons"])
        self.assertIn("MEAN_DRIFT", d_b5_base["profile_drift"]["reasons"])

        incomp_diff = {
            "schema": "kova.obs-profile-diff.v1",
            "schema_version": 1,
            "verdict": "INCOMPATIBLE",
            "compatible": False,
            "delta_valid": False,
            "findings": [],
            "mismatch_reasons": [],
        }
        r_b5_diff = self.run_cli(
            "obs", "profile-to-sim", str(prof_path),
            "--diff", str(self.write_json("r2_incomp_diff.json", incomp_diff)),
            "--json",
        )
        self.assertEqual(r_b5_diff.returncode, 1, r_b5_diff.stdout)
        d_b5_diff = json.loads(r_b5_diff.stdout)
        self.assertFalse(d_b5_diff["compatible"])
        self.assertIn("DIFF_INCOMPATIBLE", d_b5_diff["degradation_reasons"])

        fail_gate_prof = copy.deepcopy(prof)
        fail_gate_prof["baseline_gate"] = {"enabled": True, "status": "FAIL", "reason": "PEAK_REGRESSION"}
        r_b5_gate = self.run_cli("obs", "profile-to-sim", str(self.write_json("r2_fail_gate.json", fail_gate_prof)), "--strict", "--json")
        self.assertEqual(r_b5_gate.returncode, 1, r_b5_gate.stdout)
        self.assertIn("BASELINE_GATE_FAILED", json.loads(r_b5_gate.stdout)["degradation_reasons"])

        # Blocker 6: --host-platform macos-arm64 normalized cleanly & --seed 0 honored!
        r_b6_plat = self.run_cli(
            "obs", "profile-to-sim", str(prof_path),
            "--host-platform", h_plat, "--seed", "0", "--strict", "--json",
        )
        self.assertEqual(r_b6_plat.returncode, 0, f"stdout:\n{r_b6_plat.stdout}\nstderr:\n{r_b6_plat.stderr}")
        d_b6 = json.loads(r_b6_plat.stdout)
        self.assertNotIn("PLATFORM_MISMATCH", d_b6["degradation_reasons"])
        self.assertEqual(d_b6["evidence_tiers"]["estimated"]["derived_seed"], 0)


if __name__ == "__main__":
    unittest.main()
