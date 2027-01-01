"""End-to-end CLI tests for `kova obs export-profile` and `kova obs profile-diff` (KOV-1814)."""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()

# Real Kova program using RFC-0031 (#939) unified causal graph & SliceSink to emit a .kova-capsule.
RFC31_CAPSULE_PRODUCER = """
import std.obs.causal_graph.{
    BoundaryOp, DomainId, MemOp, ObsEventRecord, ObsMapSnapshot, TaskId,
}
import std.obs.exporter.{ObsPipeline}
import std.obs.sinks.slice_sink.{SliceSink}

fn main() -> i64 {
    let sink = SliceSink.new()
    let mut pipe = ObsPipeline.new(128).add(sink.clone_handle().into_exporter())
    let task = TaskId.from_parts(7, 1)
    let dom = DomainId.new(3)
    let mut i: u64 = 0
    while i < 12 {
        let base_ns: u64 = 1000000 + i * 500000
        let _e1 = pipe.emit(ObsEventRecord.span_exit(10, task, 1, 2, 100 + i, 0, "checkout", 60000, base_ns))
        let _e2 = pipe.emit(ObsEventRecord.mem_event(11, task, dom, MemOp.Alloc, 4096, 65536, "req_arena", base_ns + 1000))
        let _e3 = pipe.emit(ObsEventRecord.mem_event(11, task, dom, MemOp.Reclaim, 4096, 65536, "req_arena", base_ns + 2000))
        let _e4 = pipe.emit(ObsEventRecord.wake_edge(12, task, TaskId.from_parts(8, 1), 9, 15000, "pool_chan", base_ns + 3000))
        i += 1
    }
    let _b1 = pipe.emit(ObsEventRecord.boundary_event(13, task, BoundaryOp.TrustedPremise, "order_size_bound", "checked", 0, 0, 0, 9000000))
    let _b2 = pipe.emit(ObsEventRecord.boundary_event(14, task, BoundaryOp.BudgetWatermark, "arena_cap", "ok", 256, 0, 256, 9001000))
    let bounds: [4]u64 = [100, 1000, 10000, 100000]
    let counts: [5]u64 = [10, 2, 0, 0, 0]
    pipe.record_map_snapshot(ObsMapSnapshot.histogram(1, "custom_queue_us", 12, 1200, 50, 400, bounds, counts, 9002000))
    let _frozen = pipe.trigger_hindsight_freeze("profile_capture", 10, task, 9003000)
    let _flushed = pipe.flush_all(9004000)
    println(sink.last_capsule())
    return 0
}
"""

# Real Kova program using native flight recorder ring to emit a .kobs file.
NATIVE_KOBS_PRODUCER = """
extern "C" fn kova_obs_ring_acquire_worker(id: u32) -> usize
extern "C" fn kova_obs_emit(kind: u16, flags: u16, task_id: u32, loc_id: u32, arg0: u64, arg1: u64)
extern "C" fn kova_obs_ring_freeze(kind: u32, task: u64, out: usize) -> bool
extern "C" fn kova_obs_ring_shutdown()

fn main() -> i64 {
    if unsafe { kova_obs_ring_acquire_worker(3) } == 0 { return 3 }
    defer { unsafe { kova_obs_ring_shutdown() } }
    let owner_tag: u64 = 4294967303
    unsafe {
        kova_obs_emit(0x2001, 0, 42, 101, owner_tag, 16384)
        kova_obs_emit(0x2001, 0, 42, 101, owner_tag, 32768)
        kova_obs_emit(0x2004, 0, 42, 101, owner_tag, 16384)
    }
    if !unsafe { kova_obs_ring_freeze(0x2003, 99, 0) } { return 6 }
    return 0
}
"""


def make_profile_dict(
    *,
    schema="kova.obs-profile.v1",
    schema_version=1,
    build_id="build-sha-001",
    platform="macos-arm64",
    os_name="macos",
    arch="arm64",
    total_events=100,
    dropped_events=0,
    lat_counts=(80, 15, 4, 1, 0),
    lat_sum=12000,
    lat_max=25000,
    mem_counts=(70, 25, 5, 0, 0),
    mem_sum=250000,
    peak_alloc=32768,
    peak_retained=32768,
    arena_escapes=0,
    quota_crossings=0,
    watermark=100,
    observed_premises=None,
    uncovered_premises=None,
):
    if observed_premises is None:
        observed_premises = [
            "build_identity",
            "platform_identity",
            "lossless_capture",
            "latency_distribution",
            "memory_allocation_envelope",
            "trusted_premise:order_size_bound",
            "budget_watermark:arena_cap",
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
            "platform": platform,
            "os": os_name,
            "arch": arch,
            "source_kind": "kova-capsule",
            "event_schema": "rfc-0031.v1",
            "run_id": "run-1",
            "scenario": "order_burst",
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
            "status": "complete" if dropped_events == 0 and total_events > 0 else "partial",
            "window_us": 50000,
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
                "min": 10 if lat_n else 0,
                "max": lat_max if lat_n else 0,
                "bucket_le": [100, 1000, 10000, 100000],
                "bucket_counts": list(lat_counts),
            },
            {
                "name": "alloc_bytes",
                "unit": "bytes",
                "sample_count": mem_n,
                "sum": mem_sum,
                "min": 256 if mem_n else 0,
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


class KovaObsProfileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="kova_obs_profile_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.env = dict(os.environ, KOVA_DAEMON="0")
        self.env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
        self.env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))

    def run_obs(self, *args):
        return subprocess.run(
            [str(KOVA_BIN), "obs", *map(str, args)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=240,
        )

    def write_json(self, name, payload):
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def assert_sim_import(self, profile_path, platform, measured_status):
        result = self.run_obs("profile-to-sim", profile_path, "--host-platform", platform, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema"], "kova.sim.profile_acceptance.v1")
        self.assertTrue(report["compatible"])
        tiers = report["evidence_tiers"]
        self.assertEqual(tiers["measured"]["status"], measured_status)
        self.assertGreater(tiers["estimated"]["synthesized_steps"], 0)
        self.assertEqual(tiers["simulated"]["status"], "NOT_RUN")
        self.assertEqual(tiers["proved"]["status"], "NOT_PROVED")

    def test_e2e_export_from_rfc31_capsule_and_scenario(self):
        src = self.root / "producer.kova"
        exe = self.root / "producer"
        src.write_text(RFC31_CAPSULE_PRODUCER, encoding="utf-8")
        build = subprocess.run(
            [str(KOVA_BIN), "build", str(src), "-o", str(exe)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(build.returncode, 0, build.stderr)
        run = subprocess.run([str(exe)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)

        capsule_path = self.root / "slice.kova-capsule"
        capsule_path.write_text(run.stdout.strip(), encoding="utf-8")
        scenario_path = self.write_json(
            "scenario.json",
            {
                "name": "checkout_load",
                "min_samples": 10,
                "required_premises": [
                    "trusted_premise:order_size_bound",
                    "trusted_premise:uncovered_cold_fallback",
                ],
            },
        )
        out_path = self.root / "exported.profile.json"
        res = self.run_obs(
            "export-profile",
            capsule_path,
            "--build-id",
            "build-rfc31-01",
            "--platform",
            "macos-arm64",
            "--scenario",
            scenario_path,
            "--out",
            out_path,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        prof = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(prof["schema"], "kova.obs-profile.v1")
        self.assertEqual(prof["schema_version"], 1)
        self.assertEqual(prof["metadata"]["build_id"], "build-rfc31-01")
        self.assertEqual(prof["metadata"]["platform"], "macos-arm64")
        self.assertEqual(prof["metadata"]["event_schema"], "rfc-0031.v1")
        self.assertEqual(prof["metadata"]["scenario"], "checkout_load")
        self.assertEqual(prof["sample_counts"]["latency_samples"], 12)
        self.assertEqual(prof["sample_counts"]["mem_samples"], 12)
        self.assertEqual(prof["peaks"]["peak_alloc_bytes"], 4096)
        self.assertEqual(prof["peaks"]["peak_latency_us"], 60)
        self.assertEqual(prof["peaks"]["max_boundary_watermark"], 256)

        hist_by_name = {h["name"]: h for h in prof["histograms"]}
        self.assertIn("latency_us", hist_by_name)
        self.assertIn("alloc_bytes", hist_by_name)
        self.assertIn("custom_queue_us", hist_by_name)
        self.assertEqual(hist_by_name["custom_queue_us"]["bucket_counts"], [10, 2, 0, 0, 0])
        self.assertEqual(sum(hist_by_name["latency_us"]["bucket_counts"]), 12)

        uncovered = {(u["premise"], u["reason"]) for u in prof["premises"]["uncovered"]}
        self.assertIn(("trusted_premise:uncovered_cold_fallback", "SCENARIO_PREMISE_UNCOVERED"), uncovered)
        self.assertEqual(prof["baseline_gate"]["enabled"], False)
        self.assertEqual(prof["baseline_gate"]["status"], "NOT_CHECKED")
        self.assertNotIn('"PASS"', res.stdout)

        self.assert_sim_import(out_path, "macos-arm64", "DEGRADED")

    def test_e2e_export_from_native_kobs(self):
        src = self.root / "kobs_main.kova"
        exe = self.root / "kobs_app"
        src.write_text(NATIVE_KOBS_PRODUCER, encoding="utf-8")
        build = subprocess.run(
            [str(KOVA_BIN), "build", "-O2", str(src), "-o", str(exe)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(build.returncode, 0, build.stderr)
        ring_dir = self.root / "rings"
        ring_dir.mkdir()
        run = subprocess.run(
            [str(exe)],
            env=dict(self.env, KOVA_OBS_RING_DIR=str(ring_dir), KOVA_OBS_RING_SLOTS="4096"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        ring_files = sorted(ring_dir.glob("kova_obs_*.kobs.kbnd")) or sorted(ring_dir.glob("kova_obs_*.kobs"))
        self.assertEqual(len(ring_files), 1, list(ring_dir.iterdir()))
        ring_file = ring_files[0]

        res = self.run_obs("export-profile", ring_file, "--format", "json")
        self.assertEqual(res.returncode, 0, res.stderr)
        prof = json.loads(res.stdout)
        self.assertEqual(prof["schema"], "kova.obs-profile.v1")
        self.assertEqual(prof["metadata"]["source_kind"], "kobs")
        # Check the native identity before any export overrides or fallbacks.
        raw_ring = ring_file.read_bytes()
        if raw_ring[:4] == b"KBND":
            import struct
            entry_count = struct.unpack_from("<I", raw_ring, 32)[0]
            header = b""
            for i in range(entry_count):
                kind_e, _, _, _, _, offset, _ = struct.unpack_from("<HHIIIQQ", raw_ring, 64 + i * 32)
                if kind_e == 1:
                    header = raw_ring[offset:offset + 56]
                    break
            self.assertEqual(len(header), 56)
        else:
            header = raw_ring[:56]
        kind, length = header[10:12]
        self.assertGreater(length, 0)
        self.assertLessEqual(length, 32)
        if os.name == "nt":
            self.assertEqual((kind, length), (3, 20))  # RSDS GUID + age
        self.assertEqual(prof["metadata"]["build_id_kind"], kind)
        self.assertEqual(prof["metadata"]["build_id"], header[24:24 + length].hex())
        self.assertGreaterEqual(prof["sample_counts"]["mem_samples"], 1)
        self.assertGreater(prof["peaks"]["peak_alloc_bytes"], 0)
        self.assertEqual(prof["baseline_gate"]["status"], "NOT_CHECKED")
        # Latency samples absent from memory-only trace must be explicitly uncovered!
        uncovered = {(u["premise"], u["reason"]) for u in prof["premises"]["uncovered"]}
        self.assertIn(("latency_distribution", "MISSING_SAMPLES"), uncovered)

        out_path = self.root / "native.profile.json"
        out_path.write_text(res.stdout, encoding="utf-8")
        self.assert_sim_import(out_path, prof["metadata"]["platform"], "MISSING_SAMPLES")

    def test_opt_in_baseline_gate_disabled_vs_enabled_clean(self):
        base = self.write_json("base.json", make_profile_dict())
        cand = self.write_json("cand.json", make_profile_dict(lat_sum=12400))

        # Gate disabled (default): MUST NOT claim PASS / safe; explicit NOT_CHECKED.
        for extra in ([], ["--baseline-gate=off"]):
            res = self.run_obs("profile-diff", base, cand, "--format", "json", *extra)
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["baseline_gate"]["enabled"], False)
            self.assertEqual(doc["baseline_gate"]["status"], "NOT_CHECKED")
            self.assertEqual(doc["verdict"], "NOT_CHECKED")
            self.assertNotIn('"PASS"', res.stdout)

            txt = self.run_obs("profile-diff", base, cand, "--format", "text", *extra)
            self.assertEqual(txt.returncode, 0, txt.stderr)
            self.assertIn("NOT_CHECKED", txt.stdout)
            self.assertNotIn("status=PASS", txt.stdout)
            self.assertNotIn("verdict=PASS", txt.stdout)

        # Gate enabled: clean same-build same-platform passes.
        for flag in (["--enable-baseline-gate"], ["--baseline-gate=on"]):
            res = self.run_obs("profile-diff", base, cand, "--json", *flag)
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["baseline_gate"]["enabled"], True)
            self.assertEqual(doc["baseline_gate"]["status"], "PASS")
            self.assertEqual(doc["verdict"], "PASS")
            self.assertEqual(doc["findings"], [])

    def test_bucket_shift_and_peak_regression(self):
        base = self.write_json("base.json", make_profile_dict())
        # Same max latency (25000us), but 35% of samples shifted from <=100us into upper buckets!
        shifted = self.write_json(
            "shifted.json",
            make_profile_dict(lat_counts=(45, 25, 20, 10, 0), lat_sum=13000, lat_max=25000),
        )
        res = self.run_obs("profile-diff", base, shifted, "--enable-baseline-gate", "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["baseline_gate"]["status"], "FAIL")
        self.assertEqual(doc["verdict"], "REGRESSION")
        self.assertIn("BUCKET_SHIFT_REGRESSION", doc["findings"])
        lat_diff = next(h for h in doc["deltas"]["histograms"] if h["name"] == "latency_us")
        self.assertTrue(lat_diff["shifted"])
        self.assertEqual(lat_diff["max_tail_shift_bps"], 3500)
        self.assertEqual(lat_diff["shift_bps"][0], -3500)

        # Peak regression (arena escape introduced).
        peak_bad = self.write_json("peak_bad.json", make_profile_dict(arena_escapes=2))
        res_peak = self.run_obs("profile-diff", base, peak_bad, "--enable-baseline-gate", "--json")
        self.assertEqual(res_peak.returncode, 1, res_peak.stdout)
        doc_peak = json.loads(res_peak.stdout)
        self.assertIn("PEAK_REGRESSION", doc_peak["findings"])

    def test_missing_and_insufficient_samples_never_silently_pass(self):
        base = self.write_json("base.json", make_profile_dict())
        # Missing latency samples completely.
        missing = self.write_json(
            "missing.json",
            make_profile_dict(lat_counts=(0, 0, 0, 0, 0), lat_sum=0, lat_max=0),
        )
        res_miss = self.run_obs("profile-diff", base, missing, "--enable-baseline-gate", "--json")
        self.assertEqual(res_miss.returncode, 1, res_miss.stdout)
        doc_miss = json.loads(res_miss.stdout)
        self.assertEqual(doc_miss["baseline_gate"]["status"], "FAIL")
        self.assertEqual(doc_miss["verdict"], "INSUFFICIENT_SAMPLES")
        self.assertIn("MISSING_SAMPLES", doc_miss["findings"])
        self.assertTrue(any(i["metric"] == "latency_us" and i["code"] == "MISSING_SAMPLES" for i in doc_miss["sample_issues"]))

        # Insufficient samples (3 < default min_samples 10).
        small = self.write_json(
            "small.json",
            make_profile_dict(total_events=6, lat_counts=(3, 0, 0, 0, 0), lat_sum=360, mem_counts=(3, 0, 0, 0, 0), mem_sum=7500),
        )
        res_small = self.run_obs("profile-diff", base, small, "--enable-baseline-gate", "--json")
        self.assertEqual(res_small.returncode, 1, res_small.stdout)
        doc_small = json.loads(res_small.stdout)
        self.assertEqual(doc_small["baseline_gate"]["status"], "FAIL")
        self.assertIn("INSUFFICIENT_SAMPLES", doc_small["findings"])

    def test_drift_detection_visible(self):
        base = self.write_json("base.json", make_profile_dict())
        # Mean drift + premise coverage drift + boundary watermark drift + dropped events.
        drifted = self.write_json(
            "drifted.json",
            make_profile_dict(
                lat_sum=24000,
                watermark=180,
                dropped_events=5,
                observed_premises=["build_identity", "platform_identity", "latency_distribution", "memory_allocation_envelope"],
                uncovered_premises=[{"premise": "trusted_premise:order_size_bound", "reason": "SCENARIO_PREMISE_UNCOVERED"}],
            ),
        )
        res = self.run_obs("profile-diff", base, drifted, "--enable-baseline-gate", "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["baseline_gate"]["status"], "FAIL")
        self.assertIn("DRIFT_DETECTED", doc["findings"])
        self.assertTrue(doc["drift"]["detected"])
        self.assertIn("MEAN_DRIFT", doc["drift"]["reasons"])
        self.assertIn("BOUNDARY_WATERMARK_DRIFT", doc["drift"]["reasons"])
        self.assertIn("PREMISE_COVERAGE_DRIFT", doc["drift"]["reasons"])
        self.assertIn("UNCOVERED_PREMISE_DRIFT", doc["drift"]["reasons"])
        self.assertIn("LOSSY_CAPTURE_COVERAGE", doc["drift"]["reasons"])
        self.assertIn("trusted_premise:order_size_bound", doc["drift"]["dropped_premises"])

    def test_version_platform_build_mismatch_suppresses_deltas(self):
        base = self.write_json("base.json", make_profile_dict())
        cases = (
            ("build_mismatch.json", make_profile_dict(build_id="build-sha-999"), "BUILD_MISMATCH"),
            ("platform_mismatch.json", make_profile_dict(platform="linux-x86_64", os_name="linux", arch="x86_64"), "PLATFORM_MISMATCH"),
            ("schema_mismatch.json", make_profile_dict(schema_version=2), "SCHEMA_VERSION_MISMATCH"),
        )
        for filename, payload, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                cand = self.write_json(filename, payload)
                res = self.run_obs("profile-diff", base, cand, "--enable-baseline-gate", "--json")
                self.assertEqual(res.returncode, 1, res.stdout)
                doc = json.loads(res.stdout)
                self.assertFalse(doc["compatible"])
                self.assertFalse(doc["delta_valid"])
                self.assertIsNone(doc["deltas"])
                self.assertEqual(doc["verdict"], "INCOMPATIBLE")
                self.assertEqual(doc["baseline_gate"]["status"], "FAIL")
                self.assertIn(expected_code, doc["findings"])
                self.assertIn(expected_code, doc["mismatch_reasons"])

                # With gate disabled: still flags incompatibility and suppresses deltas, never claims PASS.
                res_off = self.run_obs("profile-diff", base, cand, "--json")
                self.assertEqual(res_off.returncode, 0, res_off.stderr)
                doc_off = json.loads(res_off.stdout)
                self.assertFalse(doc_off["compatible"])
                self.assertIsNone(doc_off["deltas"])
                self.assertEqual(doc_off["baseline_gate"]["status"], "NOT_CHECKED")

        # Opt-in --allow-cross-build permits same-platform build diff while keeping platform/schema strict.
        cross_build = self.write_json("cross_build.json", make_profile_dict(build_id="build-sha-999"))
        res_allow = self.run_obs("profile-diff", base, cross_build, "--allow-cross-build", "--enable-baseline-gate", "--json")
        self.assertEqual(res_allow.returncode, 0, res_allow.stdout)
        doc_allow = json.loads(res_allow.stdout)
        self.assertTrue(doc_allow["compatible"])
        self.assertTrue(doc_allow["cross_build_allowed"])
        self.assertTrue(doc_allow["build_changed"])
        self.assertEqual(doc_allow["baseline_gate"]["status"], "PASS")

        # --allow-cross-build must NEVER bypass platform mismatch.
        plat_diff = self.write_json("plat_diff.json", make_profile_dict(build_id="build-sha-999", platform="linux-x86_64", os_name="linux", arch="x86_64"))
        res_still_bad = self.run_obs("profile-diff", base, plat_diff, "--allow-cross-build", "--enable-baseline-gate", "--json")
        self.assertEqual(res_still_bad.returncode, 1)
        doc_still_bad = json.loads(res_still_bad.stdout)
        self.assertFalse(doc_still_bad["compatible"])
        self.assertIn("PLATFORM_MISMATCH", doc_still_bad["findings"])

    def test_malformed_inputs_and_invalid_cli_usage(self):
        bad_json = self.root / "bad.json"
        bad_json.write_text('{"schema": "kova.obs-profile.v1"', encoding="utf-8")
        good = self.write_json("good.json", make_profile_dict())

        # Truncated JSON fails with usage/parse exit code 2.
        res = self.run_obs("profile-diff", good, bad_json, "--json")
        self.assertEqual(res.returncode, 2)

        # Inconsistent bucket_counts sum vs sample_count rejected.
        broken = copy.deepcopy(make_profile_dict())
        broken["histograms"][0]["bucket_counts"] = [1, 1, 1, 1, 1]
        broken_path = self.write_json("broken_sum.json", broken)
        res_sum = self.run_obs("profile-diff", good, broken_path, "--json")
        self.assertEqual(res_sum.returncode, 2)
        self.assertIn("bucket_counts sum", res_sum.stderr)

        # Invalid baseline-gate value rejected.
        res_arg = self.run_obs("profile-diff", good, good, "--baseline-gate=maybe")
        self.assertEqual(res_arg.returncode, 2)

        # Duplicate histogram names rejected.
        dup = copy.deepcopy(make_profile_dict())
        dup["histograms"].append(copy.deepcopy(dup["histograms"][0]))
        dup_path = self.write_json("dup_hist.json", dup)
        res_dup = self.run_obs("profile-diff", good, dup_path, "--json")
        self.assertEqual(res_dup.returncode, 2)
        self.assertIn("duplicate histogram name", res_dup.stderr)

        # Incompatible histogram bucket boundaries flagged without bogus shift math.
        bad_bounds = copy.deepcopy(make_profile_dict())
        bad_bounds["histograms"][0]["bucket_le"] = [50, 500, 5000, 50000]
        bad_bounds_path = self.write_json("bad_bounds.json", bad_bounds)
        res_bounds = self.run_obs("profile-diff", good, bad_bounds_path, "--enable-baseline-gate", "--json")
        self.assertEqual(res_bounds.returncode, 1, res_bounds.stdout)
        doc_bounds = json.loads(res_bounds.stdout)
        self.assertFalse(doc_bounds["delta_valid"])
        self.assertIn("HISTOGRAM_BUCKET_SCHEMA_MISMATCH", doc_bounds["findings"])

        # Overflowing bucket_counts sum rejected strictly (never bypassed via saturation).
        overflow_bc = copy.deepcopy(make_profile_dict())
        overflow_bc["histograms"][0]["sample_count"] = 9223372036854775807
        overflow_bc["histograms"][0]["bucket_counts"] = [9223372036854775807, 1, 0, 0, 0]
        overflow_path = self.write_json("overflow_bc.json", overflow_bc)
        res_ovf = self.run_obs("profile-diff", good, overflow_path, "--json")
        self.assertEqual(res_ovf.returncode, 2)
        self.assertIn("overflow", res_ovf.stderr)

    def test_review_edge_cases_and_profile_alias(self):
        # 1. All-zero histograms with total_events >= min_samples must NOT silently PASS.
        zero_hists_a = self.write_json(
            "zero_a.json",
            make_profile_dict(total_events=20, lat_counts=(0, 0, 0, 0, 0), lat_sum=0, lat_max=0, mem_counts=(0, 0, 0, 0, 0), mem_sum=0, peak_alloc=0, peak_retained=0),
        )
        zero_hists_b = self.write_json(
            "zero_b.json",
            make_profile_dict(total_events=20, lat_counts=(0, 0, 0, 0, 0), lat_sum=0, lat_max=0, mem_counts=(0, 0, 0, 0, 0), mem_sum=0, peak_alloc=0, peak_retained=0),
        )
        res_zero = self.run_obs("profile-diff", zero_hists_a, zero_hists_b, "--enable-baseline-gate", "--json")
        self.assertEqual(res_zero.returncode, 1, res_zero.stdout)
        doc_zero = json.loads(res_zero.stdout)
        self.assertEqual(doc_zero["baseline_gate"]["status"], "FAIL")
        self.assertFalse(doc_zero["delta_valid"])
        self.assertIn("MISSING_SAMPLES", doc_zero["findings"])

        # 2. Large peak growth (2e15 -> 3.5e15, +75%) must compute +7500 bps and flag PEAK_REGRESSION.
        big_base = self.write_json("big_base.json", make_profile_dict(peak_alloc=2_000_000_000_000_000))
        big_cand = self.write_json("big_cand.json", make_profile_dict(peak_alloc=3_500_000_000_000_000))
        res_big = self.run_obs("profile-diff", big_base, big_cand, "--enable-baseline-gate", "--json")
        self.assertEqual(res_big.returncode, 1, res_big.stdout)
        doc_big = json.loads(res_big.stdout)
        self.assertIn("PEAK_REGRESSION", doc_big["findings"])
        peak_alloc_diff = next(p for p in doc_big["deltas"]["peaks"] if p["name"] == "peak_alloc_bytes")
        self.assertEqual(peak_alloc_diff["growth_bps"], 7500)
        self.assertTrue(peak_alloc_diff["regressed"])

        # 3. Extreme signed i64 mean difference must NOT trap with arithmetic overflow.
        ext_base = self.write_json(
            "ext_base.json",
            make_profile_dict(lat_counts=(1, 0, 0, 0, 0), lat_sum=9223372036854775800),
        )
        ext_cand = self.write_json(
            "ext_cand.json",
            make_profile_dict(lat_counts=(1, 0, 0, 0, 0), lat_sum=-1000),
        )
        res_ext = self.run_obs("profile-diff", ext_base, ext_cand, "--min-samples", "1", "--enable-baseline-gate", "--json")
        self.assertEqual(res_ext.returncode, 1, res_ext.stderr)
        doc_ext = json.loads(res_ext.stdout)
        self.assertIn("DRIFT_DETECTED", doc_ext["findings"])

        # 4. Mixed HISTOGRAM_BUCKET_SCHEMA_MISMATCH + MISSING_SAMPLES must keep delta_valid=False.
        base = self.write_json("mix_base.json", make_profile_dict())
        mixed = copy.deepcopy(make_profile_dict())
        mixed["histograms"][0]["bucket_le"] = [50, 500, 5000, 50000]
        mixed["histograms"][1]["sample_count"] = 0
        mixed["histograms"][1]["bucket_counts"] = [0, 0, 0, 0, 0]
        mixed_path = self.write_json("mix_cand.json", mixed)
        res_mix = self.run_obs("profile-diff", base, mixed_path, "--enable-baseline-gate", "--json")
        self.assertEqual(res_mix.returncode, 1, res_mix.stdout)
        doc_mix = json.loads(res_mix.stdout)
        self.assertFalse(doc_mix["delta_valid"])
        self.assertIn("HISTOGRAM_BUCKET_SCHEMA_MISMATCH", doc_mix["findings"])
        self.assertIn("MISSING_SAMPLES", doc_mix["findings"])

        # 5. Lossy baseline (dropped_events > 0) must also flag PARTIAL_COVERAGE_DROPPED_EVENTS.
        lossy_base = self.write_json("lossy_base.json", make_profile_dict(dropped_events=3))
        clean_cand = self.write_json("clean_cand.json", make_profile_dict())
        res_lossy = self.run_obs("profile-diff", lossy_base, clean_cand, "--enable-baseline-gate", "--json")
        self.assertEqual(res_lossy.returncode, 1, res_lossy.stdout)
        doc_lossy = json.loads(res_lossy.stdout)
        self.assertIn("PARTIAL_COVERAGE_DROPPED_EVENTS", doc_lossy["findings"])

        # 6. `kova obs profile` alias exports canonical profile JSON identically to `export-profile`.
        cap_path = self.write_json(
            "alias.kova-capsule",
            {
                "schema": "kova.causal-slice/1",
                "header": {"slice_id": 1, "dropped_before_freeze": 0},
                "events": [
                    {"seq": 1, "mono_ns": 1000, "kind": "SPAN", "op": "exit", "arg0": 50000, "arg1": 0, "value_i64": 0, "label": "op"},
                ],
                "map_snapshots": [],
            },
        )
        res_alias = self.run_obs("profile", cap_path, "--build-id", "b-alias", "--platform", "macos-arm64")
        self.assertEqual(res_alias.returncode, 0, res_alias.stderr)
        prof_alias = json.loads(res_alias.stdout)
        self.assertEqual(prof_alias["schema"], "kova.obs-profile.v1")
        self.assertEqual(prof_alias["metadata"]["build_id"], "b-alias")
        self.assertEqual(prof_alias["baseline_gate"]["status"], "NOT_CHECKED")


if __name__ == "__main__":
    unittest.main()
