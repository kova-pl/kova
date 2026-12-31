"""End-to-end CLI tests for RFC-0031 OBS Phase 2 & Phase 3 (`@obs_probe` + `kova obs replay`)."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
TIMEOUT_SEC = 30


def make_causal_capsule(
    *,
    slice_id=7,
    trigger_reason="latency_spike",
    dropped=0,
    events=None,
    record_count=None,
    boundary_count=None,
    map_snapshots=None,
    map_snapshot_count=None,
    extra=None,
):
    if events is None:
        events = [
            {
                "seq": 1,
                "mono_ns": 1000,
                "kind": "SPAN",
                "op": "exit",
                "site_id": 10,
                "task_id": 42,
                "peer_task_id": 0,
                "domain_id": 1,
                "arg0": 50000,
                "arg1": 0,
                "value_i64": 0,
                "label": "order_match",
            },
            {
                "seq": 2,
                "mono_ns": 2000,
                "kind": "WAIT_WAKE",
                "op": "wake",
                "site_id": 11,
                "task_id": 42,
                "peer_task_id": 43,
                "domain_id": 0,
                "arg0": 0,
                "arg1": 12000,
                "value_i64": 0,
                "label": "pool_chan",
            },
            {
                "seq": 3,
                "mono_ns": 3000,
                "kind": "MEM",
                "op": "alloc",
                "site_id": 12,
                "task_id": 42,
                "peer_task_id": 0,
                "domain_id": 3,
                "arg0": 4096,
                "arg1": 65536,
                "value_i64": 0,
                "label": "req_arena",
            },
            {
                "seq": 4,
                "mono_ns": 4000,
                "kind": "BOUNDARY",
                "op": "trusted_premise",
                "site_id": 13,
                "task_id": 42,
                "peer_task_id": 0,
                "domain_id": 0,
                "arg0": 0,
                "arg1": 0,
                "value_i64": 1,
                "label": "order_size_bound",
                "detail": "checked",
            },
        ]
    if map_snapshots is None:
        map_snapshots = []
    actual_boundaries = sum(1 for e in events if e.get("kind") == "BOUNDARY")
    payload = {
        "schema": "kova.causal-slice/1",
        "artifact_ext": ".kova-capsule",
        "header": {
            "slice_id": slice_id,
            "trigger_reason": trigger_reason,
            "trigger_site_id": 10,
            "trigger_task_id": 42,
            "frozen_ns": 5000,
            "dropped_before_freeze": dropped,
            "record_count": len(events) if record_count is None else record_count,
            "map_snapshot_count": len(map_snapshots) if map_snapshot_count is None else map_snapshot_count,
        },
        "events": events,
        "replay_boundary_records": actual_boundaries if boundary_count is None else boundary_count,
        "map_snapshots": map_snapshots,
    }
    if extra:
        payload.update(extra)
    return payload


def make_v1_replay_capsule(
    *,
    status="replay_input_ready",
    replay_executable=True,
    missing_key_inputs=None,
    fields=None,
    writes_disabled=True,
):
    if missing_key_inputs is None:
        missing_key_inputs = []
    if fields is None:
        fields = [
            {
                "name": "events_payload",
                "value": '{"request_id":"req-9"}',
                "provenance": "captured",
                "source_ref": "component:ev-0",
                "redaction_applied": False,
                "required_for_replay": True,
                "note": "captured observed events",
            }
        ]
    return {
        "schema": "kov.replay-capsule.v1",
        "status": status,
        "replay_executable": replay_executable,
        "status_reason": "verified_offline_replay_input_ready",
        "source_provenance": {
            "incident_id": "inc-obs-replay-1",
            "bundle_schema": "kov.incident-bundle.v1",
            "bundle_schema_compat": "exact",
            "bundle_readability": "readable",
            "build_id": "build-abc123",
            "expected_build_id": "build-abc123",
            "code_epochs": ["epoch-v1"],
            "expected_code_epoch": "epoch-v1",
            "dependency_version_drift": False,
            "trigger_source": "long_wait",
            "trigger_fingerprint": 99,
            "clock_domain": "monotonic_ns",
            "converter_version": "0.5.1-rfc0058.v1",
            "source_bundle_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
            "component_digests": [],
        },
        "external_write_guard": {
            "external_writes_disabled": writes_disabled,
            "network_writes_disabled": writes_disabled,
            "fs_writes_disabled": writes_disabled,
            "double_sink_mode": "offline_double_no_external_write",
        },
        "redaction": {
            "policy": "strict_default",
            "scrubbed_count": 0,
            "zero_raw_sensitive_verified": True,
        },
        "failure_predicate": "timeout",
        "causal_root_cause": "queue_full",
        "fields": fields,
        "missing_key_inputs": missing_key_inputs,
        "diagnostic_notes": [],
    }


class ObsProbeReplayCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="kova_obs_probe_replay_")
        self.root = Path(self.tmp.name)
        self.env = os.environ.copy()
        self.env["KOVA_SOURCE_ROOT"] = str(ROOT)
        self.env["KOVA_STD_DIR"] = str(ROOT / "std")
        self.env["KOVA_CACHE_DIR"] = str(self.root / "cache")

    def tearDown(self):
        self.tmp.cleanup()

    def run_kova(self, *args):
        return subprocess.run(
            [str(KOVA_BIN), *args],
            cwd=str(ROOT),
            env=self.env,
            text=True,
            capture_output=True,
            timeout=TIMEOUT_SEC,
        )

    def check_source(self, name: str, source: str):
        path = self.root / name
        path.write_text(source, encoding="utf-8")
        return self.run_kova("check", str(path))

    # ── Phase 2: @obs_probe static validator ──────────────────────────────────

    def test_valid_obs_probe_passes_check(self):
        src = """
package probe_ok

@obs_probe(on: "OrderEngine.match")
pub fn watch_latency(latency_ns: u64, order_cents: i64) -> bool {
    if order_cents > 1000000 && latency_ns > 5000000 {
        return true
    }
    return false
}

fn main() -> i64 {
    return if watch_latency(6000000, 2000000) { 0 } else { 1 }
}
"""
        res = self.check_source("probe_ok.kova", src)
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_obs_probe_rejects_heap_alloc(self):
        src = """
package probe_alloc
import std.collections.{Vec}

@obs_probe
fn bad_alloc(n: i64) -> i64 {
    let mut v = Vec[i64].new()
    v.push(n)
    return v.len()
}

fn main() -> i64 { return bad_alloc(1) }
"""
        res = self.check_source("probe_alloc.kova", src)
        self.assertNotEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("E0300", combined)
        self.assertIn("@no_alloc", combined)

    def test_obs_probe_rejects_io(self):
        src = """
package probe_io

@obs_probe
fn bad_io(v: i64) -> void {
    println(f"{v}")
}

fn main() -> i64 { bad_io(7); return 0 }
"""
        res = self.check_source("probe_io.kova", src)
        self.assertNotEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("E0300", combined)
        self.assertIn("@no_io", combined)

    def test_obs_probe_rejects_panic(self):
        src = """
package probe_panic

@obs_probe
fn bad_panic(v: i64) -> void {
    assert(v >= 0)
}

fn main() -> i64 { bad_panic(0); return 0 }
"""
        res = self.check_source("probe_panic.kova", src)
        self.assertNotEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("E0300", combined)
        self.assertIn("@no_panic", combined)

    def test_obs_probe_rejects_declared_io_and_generic(self):
        src_io = """
package probe_decl_io

@obs_probe
@io
fn bad_decl_io() -> void {}

fn main() -> i64 { return 0 }
"""
        res_io = self.check_source("probe_decl_io.kova", src_io)
        self.assertNotEqual(res_io.returncode, 0, msg=res_io.stdout + res_io.stderr)
        self.assertIn("E0300", res_io.stdout + res_io.stderr)

        src_gen = """
package probe_gen

@obs_probe
fn bad_gen[T](x: T) -> i64 { return 1 }

fn main() -> i64 { return 0 }
"""
        res_gen = self.check_source("probe_gen.kova", src_gen)
        self.assertNotEqual(res_gen.returncode, 0, msg=res_gen.stdout + res_gen.stderr)
        self.assertIn("E0300", res_gen.stdout + res_gen.stderr)

    def test_obs_probe_rejects_secret_param_and_field_read(self):
        src_param = """
package probe_secret_param

@sensitive
struct AuthCtx {
    token_hash: u64,
}

@obs_probe
fn bad_secret_param(ctx: AuthCtx) -> u64 {
    return ctx.token_hash
}

fn main() -> i64 { return 0 }
"""
        res_param = self.check_source("probe_secret_param.kova", src_param)
        self.assertNotEqual(res_param.returncode, 0, msg=res_param.stdout + res_param.stderr)
        self.assertIn("E0295", res_param.stdout + res_param.stderr)

        src_field = """
package probe_secret_field

struct Order {
    id: u64,
    @sensitive
    card_token: u64,
}

@obs_probe
fn bad_secret_field(o: Order) -> u64 {
    return o.card_token
}

fn main() -> i64 { return 0 }
"""
        res_field = self.check_source("probe_secret_field.kova", src_field)
        self.assertNotEqual(res_field.returncode, 0, msg=res_field.stdout + res_field.stderr)
        self.assertIn("E0295", res_field.stdout + res_field.stderr)

    def test_obs_probe_rejects_transitive_violation(self):
        src = """
package probe_transitive

fn helper_io(x: i64) -> void {
    println(f"{x}")
}

@obs_probe
fn bad_transitive(x: i64) -> void {
    helper_io(x)
}

fn main() -> i64 { return 0 }
"""
        res = self.check_source("probe_transitive.kova", src)
        self.assertNotEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("E0300", combined)
        self.assertIn("helper_io", combined)

    # ── Phase 3: kova obs replay CLI ──────────────────────────────────────────

    def test_replay_causal_capsule_json_text_agent_and_emit(self):
        capsule = make_causal_capsule()
        cap_path = self.root / "sample.kova-capsule"
        raw = json.dumps(capsule, indent=2)
        cap_path.write_text(raw, encoding="utf-8")
        expected_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        emit_path = self.root / "repro_regression.kova"

        res_json = self.run_kova("obs", "replay", str(cap_path), "--json", "--emit-regression", str(emit_path))
        self.assertEqual(res_json.returncode, 0, msg=res_json.stdout + res_json.stderr)
        doc = json.loads(res_json.stdout)
        self.assertEqual(doc["schema"], "kova.obs-replay.v1")
        self.assertEqual(doc["capsule_schema"], "kova.causal-slice/1")
        self.assertEqual(doc["capsule_sha256"], expected_sha)
        self.assertEqual(doc["replay_status"], "replay_ready")
        self.assertTrue(doc["lossless"])
        self.assertTrue(doc["external_writes_disabled"])
        self.assertEqual(doc["event_count"], 4)
        self.assertEqual(doc["span_count"], 1)
        self.assertEqual(doc["wait_wake_count"], 1)
        self.assertEqual(doc["mem_count"], 1)
        self.assertEqual(doc["boundary_count"], 1)
        self.assertEqual(len(doc["timeline"]), 4)
        self.assertEqual(len(doc["boundaries"]), 1)
        self.assertEqual(doc["boundaries"][0]["label"], "order_size_bound")
        self.assertTrue(emit_path.exists())

        # Deterministic seed across repeated runs.
        res_json2 = self.run_kova("obs", "replay", str(cap_path), "--format", "json")
        self.assertEqual(res_json2.returncode, 0, msg=res_json2.stdout + res_json2.stderr)
        doc2 = json.loads(res_json2.stdout)
        self.assertEqual(doc["replay_seed"], doc2["replay_seed"])

        # Text and agent views succeed cleanly.
        res_text = self.run_kova("obs", "replay", str(cap_path))
        self.assertEqual(res_text.returncode, 0, msg=res_text.stdout + res_text.stderr)
        self.assertIn("KOVA OBS REPLAY", res_text.stdout)
        self.assertIn("order_match", res_text.stdout)

        res_agent = self.run_kova("obs", "replay", str(cap_path), "--format", "agent")
        self.assertEqual(res_agent.returncode, 0, msg=res_agent.stdout + res_agent.stderr)
        adoc = json.loads(res_agent.stdout)
        self.assertEqual(adoc["schema"], "kova.obs-replay.agent.v1")
        self.assertEqual(adoc["replay_seed"], doc["replay_seed"])

        # Emitted regression file must type-check and run cleanly!
        chk = self.run_kova("check", str(emit_path))
        self.assertEqual(chk.returncode, 0, msg=chk.stdout + chk.stderr)
        run = self.run_kova("run", str(emit_path))
        self.assertEqual(run.returncode, 0, msg=run.stdout + run.stderr)
        self.assertIn("replay regression verified", run.stdout)

    def test_replay_lossy_causal_capsule_marks_degraded(self):
        cap_path = self.root / "lossy.kova-capsule"
        cap_path.write_text(json.dumps(make_causal_capsule(dropped=3)), encoding="utf-8")
        res = self.run_kova("obs", "replay", str(cap_path), "--json")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["replay_status"], "degraded_lossy")
        self.assertFalse(doc["lossless"])
        self.assertEqual(doc["dropped_events"], 3)

    def test_replay_rejects_corrupted_and_tampered_capsules(self):
        cases = [
            ("truncated.kova-capsule", '{"schema":"kova.causal-slice/1","header":{'),
            ("trailing.kova-capsule", json.dumps(make_causal_capsule()) + " junk"),
            ("bad_schema.kova-capsule", json.dumps({"schema": "kova.unknown/9", "header": {}, "events": []})),
            ("missing_header.kova-capsule", json.dumps({"schema": "kova.causal-slice/1", "events": []})),
            ("missing_events.kova-capsule", json.dumps({"schema": "kova.causal-slice/1", "header": {"slice_id": 1}})),
            ("bad_record_count.kova-capsule", json.dumps(make_causal_capsule(record_count=99))),
            ("bad_boundary_count.kova-capsule", json.dumps(make_causal_capsule(boundary_count=5))),
            (
                "bad_event_kind.kova-capsule",
                json.dumps(
                    make_causal_capsule(
                        events=[{"seq": 1, "mono_ns": 100, "kind": "BOGUS", "op": "x", "site_id": 1, "task_id": 1}]
                    )
                ),
            ),
            (
                "bad_digest.kova-capsule",
                json.dumps(make_causal_capsule(extra={"sha256": "0" * 64})),
            ),
            (
                "unsafe_writes.kova-capsule",
                json.dumps(
                    make_causal_capsule(extra={"external_write_guard": {"external_writes_disabled": False}})
                ),
            ),
        ]
        for fname, content in cases:
            with self.subTest(case=fname):
                p = self.root / fname
                p.write_text(content, encoding="utf-8")
                res = self.run_kova("obs", "replay", str(p), "--json")
                self.assertNotEqual(res.returncode, 0, msg=f"{fname}: unexpectedly passed: {res.stdout}")

    def test_replay_v1_capsule_valid_and_forged_rejection(self):
        good_path = self.root / "good_v1.kova-capsule"
        good_path.write_text(json.dumps(make_v1_replay_capsule()), encoding="utf-8")
        emit_path = self.root / "repro_v1.kova"
        res_ok = self.run_kova("obs", "replay", str(good_path), "--json", "--emit-regression", str(emit_path))
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)
        doc = json.loads(res_ok.stdout)
        self.assertEqual(doc["capsule_schema"], "kov.replay-capsule.v1")
        self.assertEqual(doc["status"], "replay_input_ready")
        self.assertTrue(doc["replay_executable"])
        self.assertTrue(doc["external_writes_disabled"])
        self.assertTrue(emit_path.exists())
        run = self.run_kova("run", str(emit_path))
        self.assertEqual(run.returncode, 0, msg=run.stdout + run.stderr)

        forged_path = self.root / "forged_v1.kova-capsule"
        forged_path.write_text(
            json.dumps(make_v1_replay_capsule(missing_key_inputs=["missing_key_input:request_id"])),
            encoding="utf-8",
        )
        res_forged = self.run_kova("obs", "replay", str(forged_path), "--json")
        self.assertNotEqual(res_forged.returncode, 0, msg=res_forged.stdout + res_forged.stderr)

        secret_path = self.root / "secret_v1.kova-capsule"
        secret_cap = make_v1_replay_capsule(
            fields=[
                {
                    "name": "events_payload",
                    "value": '{"api_key":"sk_live_SUPERSECRET123456"}',
                    "provenance": "captured",
                    "source_ref": "component:ev-0",
                    "redaction_applied": False,
                    "required_for_replay": True,
                    "note": "leaked",
                }
            ]
        )
        secret_path.write_text(json.dumps(secret_cap), encoding="utf-8")
        res_secret = self.run_kova("obs", "replay", str(secret_path), "--json")
        self.assertNotEqual(res_secret.returncode, 0, msg=res_secret.stdout + res_secret.stderr)


if __name__ == "__main__":
    unittest.main()
