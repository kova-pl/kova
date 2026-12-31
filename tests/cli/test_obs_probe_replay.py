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
                "arg0": 12345,
                "arg1": 67890,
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

    def test_obs_probe_rejects_transitive_mut_global_impurity(self):
        src = """
package probe_impure

@mut_global
fn bump_global() -> i64 { return 1 }

@obs_probe
fn bad_impure() -> i64 {
    return bump_global()
}

fn main() -> i64 { return 0 }
"""
        res = self.check_source("probe_impure.kova", src)
        self.assertNotEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("E0300", combined)
        self.assertIn("pure", combined)
        self.assertIn("bump_global", combined)

    def test_obs_probe_rejects_bounds_checked_index_and_div(self):
        src_idx = """
package probe_idx

@obs_probe
fn bad_idx(xs: []i64, i: i64) -> i64 {
    return xs[i]
}

fn main() -> i64 { return 0 }
"""
        res_idx = self.check_source("probe_idx.kova", src_idx)
        self.assertNotEqual(res_idx.returncode, 0, msg=res_idx.stdout + res_idx.stderr)
        combined_idx = res_idx.stdout + res_idx.stderr
        self.assertIn("E0300", combined_idx)
        self.assertIn("@no_panic", combined_idx)

        src_div = """
package probe_div

@obs_probe
fn bad_div(a: i64, b: i64) -> i64 {
    return a / b
}

fn main() -> i64 { return 0 }
"""
        res_div = self.check_source("probe_div.kova", src_div)
        self.assertNotEqual(res_div.returncode, 0, msg=res_div.stdout + res_div.stderr)
        combined_div = res_div.stdout + res_div.stderr
        self.assertIn("E0300", combined_div)
        self.assertIn("@no_panic", combined_div)

    def test_obs_probe_rejects_mutable_business_state_params(self):
        src_mut = """
package probe_mut_param

struct Order {
    cents: i64,
}

@obs_probe
fn bad_mut(mut o: Order) -> void {
    o.cents = 0
}

fn main() -> i64 { return 0 }
"""
        res_mut = self.check_source("probe_mut_param.kova", src_mut)
        self.assertNotEqual(res_mut.returncode, 0, msg=res_mut.stdout + res_mut.stderr)
        self.assertIn("E0300", res_mut.stdout + res_mut.stderr)

        src_self = """
package probe_mut_self

struct Engine {
    count: i64,
}

impl Engine {
    @obs_probe
    pub fn bad_self(mut self) -> void {
        self.count = 0
    }
}

fn main() -> i64 { return 0 }
"""
        res_self = self.check_source("probe_mut_self.kova", src_self)
        self.assertNotEqual(res_self.returncode, 0, msg=res_self.stdout + res_self.stderr)
        self.assertIn("E0300", res_self.stdout + res_self.stderr)

        src_slice = """
package probe_mut_slice

@obs_probe
fn bad_slice(xs: []mut i64) -> i64 {
    return xs.len()
}

fn main() -> i64 { return 0 }
"""
        res_slice = self.check_source("probe_mut_slice.kova", src_slice)
        self.assertNotEqual(res_slice.returncode, 0, msg=res_slice.stdout + res_slice.stderr)
        self.assertIn("E0300", res_slice.stdout + res_slice.stderr)

    def test_obs_probe_builds_cleanly_through_cbpir(self):
        src = """
package probe_cbpir

@obs_probe
pub fn check_pair(a: i64, b: i64) -> i64 {
    return if a > b { a } else { b }
}

fn main() -> i64 {
    return if check_pair(7, 3) == 7 { 0 } else { 1 }
}
"""
        src_path = self.root / "probe_cbpir.kova"
        src_path.write_text(src, encoding="utf-8")
        out_bin = self.root / "probe_cbpir_bin"
        res = self.run_kova("build", str(src_path), "-o", str(out_bin))
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        run = subprocess.run([str(out_bin)], text=True, capture_output=True, timeout=TIMEOUT_SEC)
        self.assertEqual(run.returncode, 0, msg=run.stdout + run.stderr)

    def test_obs_probe_rejects_checked_int_arith_and_uncertified_wrap_allows_f64_div(self):
        src_add = """
package probe_checked_add

@obs_probe
fn bad_add(x: i64) -> i64 {
    return x + 1
}

fn main() -> i64 { return 0 }
"""
        res_add = self.check_source("probe_checked_add.kova", src_add)
        self.assertNotEqual(res_add.returncode, 0, msg=res_add.stdout + res_add.stderr)
        self.assertIn("E0300", res_add.stdout + res_add.stderr)
        self.assertIn("wrapping", res_add.stdout + res_add.stderr)

        src_neg = """
package probe_checked_neg

@obs_probe
fn bad_neg(x: i64) -> i64 {
    return -x
}

fn main() -> i64 { return 0 }
"""
        res_neg = self.check_source("probe_checked_neg.kova", src_neg)
        self.assertNotEqual(res_neg.returncode, 0, msg=res_neg.stdout + res_neg.stderr)
        self.assertIn("E0300", res_neg.stdout + res_neg.stderr)

        src_helper = """
package probe_checked_helper

fn inc(x: i64) -> i64 { return x + 1 }

@obs_probe
fn bad_via_helper(x: i64) -> i64 { return inc(x) }

fn main() -> i64 { return 0 }
"""
        res_helper = self.check_source("probe_checked_helper.kova", src_helper)
        self.assertNotEqual(res_helper.returncode, 0, msg=res_helper.stdout + res_helper.stderr)
        self.assertIn("E0300", res_helper.stdout + res_helper.stderr)
        self.assertIn("inc", res_helper.stdout + res_helper.stderr)

        src_wrap = """
package probe_wrap_f64

@no_panic
fn safe_f64_div(a: f64, b: f64) -> f64 {
    return a / b
}

@obs_probe
fn ok_probe(x: i64, a: f64, b: f64) -> (i64, f64) {
    let z0 = 0 * 1
    let z1 = 1 * 0
    return (x.wrapping_add(1).wrapping_add(z0).wrapping_add(z1), safe_f64_div(a, b))
}

fn main() -> i64 { return 0 }
"""
        # S6 requires a cost certificate even for non-panicking method calls.
        wrapped = self.check_source("probe_wrap_f64.kova", src_wrap)
        self.assertNotEqual(wrapped.returncode, 0)
        self.assertIn("obs_probe_unbounded_cost", wrapped.stdout + wrapped.stderr)
        src_ok = """
package probe_f64
@obs_probe
fn ok_div(a: f64, b: f64) -> f64 { return a / b }

@obs_probe
fn ok_zero() -> i64 { return 0 * 1 }

fn main() -> i64 { return 0 }
"""
        res_ok = self.check_source("probe_f64.kova", src_ok)
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)

    def test_obs_probe_rejects_aggregate_mut_view_and_helper_write(self):
        src_agg = """
package probe_agg_mut

struct Handle {
    ptr: *mut i64,
}

@obs_probe
fn bad_agg(h: Handle) -> i64 {
    return 0
}

fn main() -> i64 { return 0 }
"""
        res_agg = self.check_source("probe_agg_mut.kova", src_agg)
        self.assertNotEqual(res_agg.returncode, 0, msg=res_agg.stdout + res_agg.stderr)
        self.assertIn("E0300", res_agg.stdout + res_agg.stderr)
        self.assertIn("aggregate", res_agg.stdout + res_agg.stderr)

        src_helper_mut = """
package probe_helper_mut

struct BoxVal { n: i64 }

fn mutate_arg(mut b: BoxVal) -> void {
    b.n = 7
}

@obs_probe
fn bad_call(b: BoxVal) -> void {
    mutate_arg(b)
}

fn main() -> i64 { return 0 }
"""
        res_hm = self.check_source("probe_helper_mut.kova", src_helper_mut)
        self.assertNotEqual(res_hm.returncode, 0, msg=res_hm.stdout + res_hm.stderr)
        self.assertIn("E0300", res_hm.stdout + res_hm.stderr)
        self.assertIn("mutate_arg", res_hm.stdout + res_hm.stderr)

        # >12 levels deep nested aggregate hiding `*mut i64` must still fail closed.
        layers = ["struct L0 { ptr: *mut i64 }"]
        for d in range(1, 16):
            layers.append(f"struct L{d} {{ inner: L{d - 1} }}")
        src_deep = (
            "package probe_deep_mut\n"
            + "\n".join(layers)
            + "\n@obs_probe\nfn bad_deep(x: L15) -> i64 { return 0 }\nfn main() -> i64 { return 0 }\n"
        )
        res_deep = self.check_source("probe_deep_mut.kova", src_deep)
        self.assertNotEqual(res_deep.returncode, 0, msg=res_deep.stdout + res_deep.stderr)
        self.assertIn("E0300", res_deep.stdout + res_deep.stderr)

    def test_replay_rejects_conflicting_digest_aliases_and_preserves_utf8(self):
        base = make_causal_capsule()
        base["events"][3]["label"] = "订单_café_α"
        base["events"][3]["detail"] = "边界✓"
        canonical = json.dumps(base, separators=(",", ":"), ensure_ascii=False)
        content_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

        # Conflicting digest aliases must fail closed even if last matches!
        conflict = dict(base)
        conflict["digest"] = "1" * 64
        conflict["sha256"] = content_sha
        conflict_path = self.root / "conflict_digest.kova-capsule"
        conflict_path.write_text(json.dumps(conflict, ensure_ascii=False), encoding="utf-8")
        res_conf = self.run_kova("obs", "replay", str(conflict_path), "--json")
        self.assertNotEqual(res_conf.returncode, 0, msg=res_conf.stdout + res_conf.stderr)
        self.assertIn("duplicate or conflicting", res_conf.stdout + res_conf.stderr)

        # Valid non-ASCII UTF-8 capsule round-trips cleanly without `?` corruption.
        utf8_cap = dict(base)
        utf8_cap["sha256"] = content_sha
        utf8_path = self.root / "utf8.kova-capsule"
        utf8_path.write_text(json.dumps(utf8_cap, ensure_ascii=False, indent=2), encoding="utf-8")
        emit_utf8 = self.root / "repro_utf8.kova"
        res_utf8 = self.run_kova("obs", "replay", str(utf8_path), "--json", "--emit-regression", str(emit_utf8))
        self.assertEqual(res_utf8.returncode, 0, msg=res_utf8.stdout + res_utf8.stderr)
        doc_utf8 = json.loads(res_utf8.stdout)
        self.assertTrue(doc_utf8["embedded_digest_verified"])
        self.assertEqual(doc_utf8["boundaries"][0]["label"], "订单_café_α")
        self.assertEqual(doc_utf8["boundaries"][0]["detail"], "边界✓")
        emitted_utf8 = emit_utf8.read_text(encoding="utf-8")
        self.assertIn("订单_café_α", emitted_utf8)
        self.assertIn("边界✓", emitted_utf8)
        run_utf8 = self.run_kova("run", str(emit_utf8))
        self.assertEqual(run_utf8.returncode, 0, msg=run_utf8.stdout + run_utf8.stderr)
        self.assertIn("replay transcript verified", run_utf8.stdout)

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
        self.assertEqual(doc["boundaries"][0]["arg0"], 12345)
        self.assertEqual(doc["boundaries"][0]["arg1"], 67890)
        self.assertEqual(doc["boundaries"][0]["value_i64"], 1)
        self.assertEqual(doc["replay_artifact_kind"], "boundary_transcript_check")
        self.assertTrue(emit_path.exists())
        emitted_src = emit_path.read_text(encoding="utf-8")
        self.assertIn("step_boundary", emitted_src)
        self.assertIn("arg0: 12345, arg1: 67890, value_i64: 1", emitted_src)
        self.assertIn('detail: "checked"', emitted_src)
        self.assertIn("EXPECTED_TRANSCRIPT_HASH", emitted_src)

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
        self.assertIn("arg0=12345 arg1=67890", res_text.stdout)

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
        self.assertIn("replay transcript verified", run.stdout)
        self.assertIn("boundary_transcript_check", run.stdout)

    def test_replay_truncated_record_marks_degraded(self):
        events = make_causal_capsule()["events"]
        events[0]["attrs_truncated"] = True
        cap_path = self.root / "trunc.kova-capsule"
        cap_path.write_text(json.dumps(make_causal_capsule(dropped=0, events=events)), encoding="utf-8")
        res = self.run_kova("obs", "replay", str(cap_path), "--json")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        doc = json.loads(res.stdout)
        self.assertEqual(doc["replay_status"], "degraded_lossy")
        self.assertFalse(doc["lossless"])
        self.assertEqual(doc["truncated_records"], 1)
        self.assertTrue(doc["timeline"][0]["attrs_truncated"])

        events_flag = make_causal_capsule()["events"]
        events_flag[0]["flags"] = 32
        flag_path = self.root / "trunc_flag.kova-capsule"
        flag_path.write_text(json.dumps(make_causal_capsule(dropped=0, events=events_flag)), encoding="utf-8")
        res_flag = self.run_kova("obs", "replay", str(flag_path), "--json")
        self.assertEqual(res_flag.returncode, 0, msg=res_flag.stdout + res_flag.stderr)
        doc_flag = json.loads(res_flag.stdout)
        self.assertEqual(doc_flag["replay_status"], "degraded_lossy")
        self.assertFalse(doc_flag["lossless"])
        self.assertEqual(doc_flag["truncated_records"], 1)

    def test_replay_embedded_content_digest_round_trip(self):
        base = make_causal_capsule()
        canonical = json.dumps(base, separators=(",", ":"))
        content_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with_digest = dict(base)
        with_digest["sha256"] = content_sha
        pretty = json.dumps(with_digest, indent=2)
        file_sha = hashlib.sha256(pretty.encode("utf-8")).hexdigest()
        cap_path = self.root / "embedded.kova-capsule"
        cap_path.write_text(pretty, encoding="utf-8")

        res = self.run_kova("obs", "replay", str(cap_path), "--json")
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        doc = json.loads(res.stdout)
        self.assertTrue(doc["embedded_digest_verified"])
        self.assertEqual(doc["content_sha256"], content_sha)
        self.assertEqual(doc["capsule_sha256"], file_sha)
        self.assertNotEqual(doc["capsule_sha256"], doc["content_sha256"])

        # Tampering with an event breaks the embedded content digest check.
        tampered = dict(with_digest)
        tampered_events = [dict(e) for e in base["events"]]
        tampered_events[0]["arg0"] = 999999
        tampered["events"] = tampered_events
        bad_path = self.root / "embedded_tampered.kova-capsule"
        bad_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
        res_bad = self.run_kova("obs", "replay", str(bad_path), "--json")
        self.assertNotEqual(res_bad.returncode, 0, msg=res_bad.stdout + res_bad.stderr)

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
        self.assertIn("replay capsule check verified", run.stdout)
        emitted_v1 = emit_path.read_text(encoding="utf-8")
        self.assertIn("evaluate_replay_predicate", emitted_v1)
        self.assertIn("CAPTURED_EVENTS_PAYLOAD", emitted_v1)
        self.assertIn('REPLAY_ARTIFACT_KIND: String = "metadata_check_only"', emitted_v1)

        # Matching extracted observation -> capsule_predicate_check.
        match_path = self.root / "match_v1.kova-capsule"
        match_path.write_text(
            json.dumps(
                make_v1_replay_capsule(
                    fields=[
                        {
                            "name": "events_payload",
                            "value": '{"request_id":"req-9","error":"timeout","causal_edge":"queue_full"}',
                            "provenance": "captured",
                            "source_ref": "component:ev-0",
                            "redaction_applied": False,
                            "required_for_replay": True,
                            "note": "captured observed events",
                        }
                    ]
                )
            ),
            encoding="utf-8",
        )
        match_emit = self.root / "match_v1.kova"
        res_match = self.run_kova("obs", "replay", str(match_path), "--json", "--emit-regression", str(match_emit))
        self.assertEqual(res_match.returncode, 0, msg=res_match.stdout + res_match.stderr)
        match_doc = json.loads(res_match.stdout)
        self.assertEqual(match_doc["replay_artifact_kind"], "capsule_predicate_check")
        match_src = match_emit.read_text(encoding="utf-8")
        self.assertIn('OBSERVED_ERROR: String = "timeout"', match_src)
        self.assertIn('OBSERVED_CAUSE: String = "queue_full"', match_src)
        self.assertIn('HAS_OBSERVED_ERROR: bool = true', match_src)

        # Contradictory extracted observation -> FAIL CLOSED.
        contra_path = self.root / "contra_v1.kova-capsule"
        contra_path.write_text(
            json.dumps(
                make_v1_replay_capsule(
                    fields=[
                        {
                            "name": "events_payload",
                            "value": '{"request_id":"req-9","error":"oom","causal_edge":"queue_full"}',
                            "provenance": "captured",
                            "source_ref": "component:ev-0",
                            "redaction_applied": False,
                            "required_for_replay": True,
                            "note": "contradictory observation",
                        }
                    ]
                )
            ),
            encoding="utf-8",
        )
        res_contra = self.run_kova("obs", "replay", str(contra_path), "--json")
        self.assertNotEqual(res_contra.returncode, 0, msg=res_contra.stdout + res_contra.stderr)
        self.assertIn("contradicts", res_contra.stdout + res_contra.stderr)

        # Duplicate/conflicting observed error keys in events_payload -> FAIL CLOSED.
        dup_path = self.root / "dup_obs_v1.kova-capsule"
        dup_path.write_text(
            json.dumps(
                make_v1_replay_capsule(
                    fields=[
                        {
                            "name": "events_payload",
                            "value": '{"request_id":"req-9","error":"oom","error":"timeout","causal_edge":"queue_full"}',
                            "provenance": "captured",
                            "source_ref": "component:ev-0",
                            "redaction_applied": False,
                            "required_for_replay": True,
                            "note": "duplicate observed error key",
                        }
                    ]
                )
            ),
            encoding="utf-8",
        )
        res_dup = self.run_kova("obs", "replay", str(dup_path), "--json")
        self.assertNotEqual(res_dup.returncode, 0, msg=res_dup.stdout + res_dup.stderr)
        self.assertIn("duplicate or conflicting", res_dup.stdout + res_dup.stderr)

        # Valid diagnostic_material_only capsule can be inspected, but MUST refuse --emit-regression.
        diag_path = self.root / "diag_only_v1.kova-capsule"
        diag_path.write_text(
            json.dumps(
                make_v1_replay_capsule(
                    status="diagnostic_material_only",
                    replay_executable=False,
                    missing_key_inputs=["missing_key_input:request_id"],
                )
            ),
            encoding="utf-8",
        )
        res_diag_inspect = self.run_kova("obs", "replay", str(diag_path), "--json")
        self.assertEqual(res_diag_inspect.returncode, 0, msg=res_diag_inspect.stdout + res_diag_inspect.stderr)
        diag_doc = json.loads(res_diag_inspect.stdout)
        self.assertEqual(diag_doc["status"], "diagnostic_material_only")
        self.assertFalse(diag_doc["replay_executable"])

        diag_emit = self.root / "should_not_exist.kova"
        res_diag_emit = self.run_kova("obs", "replay", str(diag_path), "--json", "--emit-regression", str(diag_emit))
        self.assertNotEqual(res_diag_emit.returncode, 0, msg=res_diag_emit.stdout + res_diag_emit.stderr)
        self.assertIn("diagnostic material only", res_diag_emit.stdout + res_diag_emit.stderr)
        self.assertFalse(diag_emit.exists())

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
