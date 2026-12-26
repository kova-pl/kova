"""End-to-end tests for RFC-0031 Phase 2: Language-Native eBPF User Probes
Static Verifier (`kova obs check-probes`) and Diagnostic Cards (`E0300`-`E0303`).
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/local-dev/kova")).resolve()


class Rfc31EbpfProbeVerifierTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Missing kova binary at {KOVA}")
        directory = tempfile.TemporaryDirectory(prefix="kova-rfc31-probes-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.source = self.directory / "probe_sample.kova"

    def cli(self, *args):
        env = {**os.environ, "KOVA_STD_DIR": str(ROOT / "std")}
        return subprocess.run(
            [str(KOVA), *map(str, args)],
            cwd=self.directory,
            text=True,
            capture_output=True,
            env=env,
            timeout=180,
        )

    def check_probes_json(self, code: str, extra_args=()):
        self.source.write_text(code, encoding="utf-8")
        proc = self.cli("obs", "check-probes", "--json", *extra_args, self.source)
        payload = json.loads(proc.stdout)
        return proc, payload

    # ── Positive Verification Cases ───────────────────────────────────────────

    def test_valid_zero_alloc_probe_with_obs_maps_and_bounded_loops_passes(self):
        code = """
import std.obs.obs_map.{
    ObsCounterMap, ObsHistMap, ObsProbeCtx, ObsRingMap,
    obs_probe, obs_redact, secret,
}

pub struct OrderInfo {
    pub tenant_id: u64,
    pub latency_ns: u64,
    pub amount_cents: i64,
    @secret
    pub card_cvv: i64,
}

@obs_probe(on: "OrderEngine.match", sample_rate: 64, max_stack_bytes: 512, max_steps: 200)
@no_alloc
@no_suspend
@no_io
@no_panic
@budget(max_stack_bytes: 512)
pub fn watch_order(mut ctx: ObsProbeCtx, counters: ObsCounterMap, hist: ObsHistMap,
                   ring: ObsRingMap, order: OrderInfo) -> void {
    let wid = ctx.worker_id()
    let _ = counters.inc(wid, order.tenant_id, 1)
    hist.record(wid, order.latency_ns)
    let mut bonus: i64 = 0
    for i in 0..4 {
        bonus += i
    }
    let mut k: i64 = 0
    while k < 3 {
        bonus += k
        k += 1
    }
    if order.amount_cents > 1000000 {
        let tag = obs_redact(order.card_cvv)
        let _ = ctx.emit_record(tag, order.amount_cents + bonus, builtin.lossy_to[i64](order.latency_ns))
        let _ = ring.push(wid, ctx.probe_id(), 1, tag, order.amount_cents, bonus)
        ctx.trigger_hindsight_freeze()
    }
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(payload["schema"], "kova.obs-probe-verify.v1")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["probes_checked"], 1)
        self.assertEqual(payload["diagnostics"], [])
        self.assertEqual(payload["probes"][0]["name"], "watch_order")
        self.assertEqual(payload["probes"][0]["on"], "OrderEngine.match")
        self.assertTrue(payload["probes"][0]["passed"])
        self.assertLessEqual(payload["probes"][0]["stack_bytes"], 512)

        # Verify text and agent formats also succeed cleanly.
        text_run = self.cli("obs", "check-probes", self.source)
        self.assertEqual(text_run.returncode, 0, text_run.stderr)
        self.assertIn("obs probe verification passed: 1 probe(s) verified", text_run.stdout)

        agent_run = self.cli("obs", "check-probes", "--format", "agent", self.source)
        self.assertEqual(agent_run.returncode, 0, agent_run.stderr)
        self.assertIn("OBS_PROBE_VERIFY PASS probes=1 errors=0", agent_run.stdout)

    def test_valid_probe_reading_only_non_secret_sibling_fields_passes(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe, secret}

pub struct Request {
    pub latency_ns: i64,
    @secret
    pub bearer_token: i64,
    @sensitive
    pub session_cookie: i64,
}

@obs_probe(on: "http.serve")
pub fn trace_latency(mut ctx: ObsProbeCtx, req: Request) -> void {
    let _ = ctx.emit_record(1, req.latency_ns, 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["diagnostics"], [])

    # ── Negative E0300: Effect Sandbox (Alloc / Suspend / IO / Panic) ─────────

    def test_rejects_allocating_probe_direct_and_transitive(self):
        code = """
import std.collections.{Vec}
import std.obs.obs_map.{ObsCounterMap, ObsProbeCtx, obs_probe}
import std.text.{byte_len}

fn helper_alloc(n: i64) -> i64 {
    let mut v = Vec[i64].with_capacity(4)
    v.push(n)
    return v.len()
}

@obs_probe(on: "alloc.direct")
pub fn bad_direct_alloc(mut ctx: ObsProbeCtx, x: i64) -> void {
    let s = f"val={x}"
    let _ = ctx.emit_record(1, byte_len(s), x)
}

@obs_probe(on: "alloc.transitive")
pub fn bad_transitive_alloc(mut ctx: ObsProbeCtx, x: i64) -> void {
    let n = helper_alloc(x)
    let _ = ctx.emit_record(2, n, x)
}

@obs_probe(on: "alloc.cold_snapshot")
pub fn bad_cold_snapshot(mut ctx: ObsProbeCtx, counters: ObsCounterMap) -> void {
    let snap = counters.snapshot()
    let _ = ctx.emit_record(3, snap.total(), 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["probes_checked"], 3)
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        for pname in ("bad_direct_alloc", "bad_transitive_alloc", "bad_cold_snapshot"):
            self.assertTrue(
                any(d["code"] == "E0300" and "NO_ALLOC" in d["message"] for d in by_probe.get(pname, [])),
                f"{pname} diagnostics: {by_probe.get(pname, [])}",
            )

    def test_rejects_io_suspending_and_panicking_probes(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}
import std.sync.{Channel}

@io
fn do_io_helper() -> i64 { return 1 }

@obs_probe(on: "io.probe")
pub fn bad_io_probe(mut ctx: ObsProbeCtx, x: i64) -> void {
    println(x)
    let _ = ctx.emit_record(1, do_io_helper(), x)
}

@obs_probe(on: "suspend.probe")
pub fn bad_suspend_probe(mut ctx: ObsProbeCtx, ch: Channel[i64]) -> void {
    let _ = ch.recv()
    let _ = ctx.emit_record(2, 0, 0)
}

@obs_probe(on: "panic.probe")
pub fn bad_panic_probe(mut ctx: ObsProbeCtx, x: i64) -> void {
    assert(x > 0)
    let _ = ctx.emit_record(3, x, 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        self.assertTrue(any(d["code"] == "E0300" and "NO_IO" in d["message"] for d in by_probe.get("bad_io_probe", [])), by_probe)
        self.assertTrue(any(d["code"] == "E0300" and "NO_SUSPEND" in d["message"] for d in by_probe.get("bad_suspend_probe", [])), by_probe)
        self.assertTrue(any(d["code"] == "E0300" and "NO_PANIC" in d["message"] for d in by_probe.get("bad_panic_probe", [])), by_probe)

    # ── Negative E0301: Stack Budget, Recursion & Unbounded Loops ─────────────

    def test_rejects_oversized_stack_frame(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}

@obs_probe(on: "stack.default")
pub fn bad_default_stack(mut ctx: ObsProbeCtx) -> void {
    let buf: [2048]u8 = [0; 2048]
    let _ = ctx.emit_record(1, builtin.to[i64](buf[0]), 0)
}

@obs_probe(on: "stack.tight")
@budget(max_stack_bytes: 256)
pub fn bad_tight_stack(mut ctx: ObsProbeCtx) -> void {
    let buf: [384]u8 = [0; 384]
    let _ = ctx.emit_record(2, builtin.to[i64](buf[0]), 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        diags = [d for d in payload["diagnostics"] if d["code"] == "E0301"]
        probes_hit = {d["probe"] for d in diags}
        self.assertIn("bad_default_stack", probes_hit)
        self.assertIn("bad_tight_stack", probes_hit)

    def test_rejects_recursion_and_unbounded_loops(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}

fn rec_helper(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return rec_helper(n - 1) + 1
}

@obs_probe(on: "rec.probe")
pub fn bad_recursive_probe(mut ctx: ObsProbeCtx, n: i64) -> void {
    let _ = ctx.emit_record(1, rec_helper(n), 0)
}

@obs_probe(on: "loop.unbounded")
pub fn bad_unbounded_loop(mut ctx: ObsProbeCtx, n: i64) -> void {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        acc += i
        i += 1
    }
    let _ = ctx.emit_record(2, acc, 0)
}

@obs_probe(on: "loop.oversteps", max_steps: 32)
pub fn bad_overstep_loop(mut ctx: ObsProbeCtx) -> void {
    let mut acc: i64 = 0
    for i in 0..64 {
        acc += i
    }
    let _ = ctx.emit_record(3, acc, 0)
}

@obs_probe(on: "loop.nested_reset")
pub fn bad_nested_reset_loop(mut ctx: ObsProbeCtx, flag: bool) -> void {
    let mut i: i64 = 0
    while i < 4 {
        if flag { i = 0 }
        i += 1
    }
    let _ = ctx.emit_record(4, i, 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        self.assertTrue(any(d["code"] == "E0301" and "recursion" in d["message"] for d in by_probe.get("bad_recursive_probe", [])))
        self.assertTrue(any(d["code"] == "E0301" and "unbounded loop" in d["message"] for d in by_probe.get("bad_unbounded_loop", [])))
        self.assertTrue(any(d["code"] == "E0301" and "max_steps" in d["message"] for d in by_probe.get("bad_overstep_loop", [])))
        self.assertTrue(any(d["code"] == "E0301" and "unbounded loop" in d["message"] for d in by_probe.get("bad_nested_reset_loop", [])))

    # ── Negative E0302: Secret / Sensitive Leakage ────────────────────────────

    def test_rejects_secret_and_sensitive_leaks(self):
        code = """
import std.obs.obs_map.{ObsCounterMap, ObsProbeCtx, SecretString, obs_probe, secret}

pub struct AuthPayload {
    pub user_id: u64,
    @secret
    pub api_key: i64,
    @sensitive
    pub pin_code: i64,
}

@obs_probe(on: "auth.secret_param")
pub fn bad_secret_param(mut ctx: ObsProbeCtx, tok: SecretString) -> void {
    let _ = ctx.emit_record(1, 0, 0)
}

fn helper_forward(mut ctx: ObsProbeCtx, v: i64) -> void {
    let _ = ctx.emit_record(9, v, 0)
}

@obs_probe(on: "auth.secret_field")
pub fn bad_secret_field_leak(mut ctx: ObsProbeCtx, counters: ObsCounterMap, p: AuthPayload) -> void {
    let derived = p.api_key + 1
    let _ = ctx.emit_record(2, derived, 0)
    let _ = counters.inc(0, p.user_id, p.pin_code)
}

@obs_probe(on: "auth.secret_helper")
pub fn bad_secret_via_helper(mut ctx: ObsProbeCtx, p: AuthPayload) -> void {
    helper_forward(mut ctx, p.api_key)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        e0302 = [d for d in payload["diagnostics"] if d["code"] == "E0302"]
        probes_hit = {d["probe"] for d in e0302}
        self.assertIn("bad_secret_param", probes_hit)
        self.assertIn("bad_secret_field_leak", probes_hit)
        self.assertIn("bad_secret_via_helper", probes_hit)
        self.assertGreaterEqual(len(e0302), 4)

    # ── Negative E0303: Read-Only Business View & Contract Violations ─────────

    def test_rejects_mut_business_param_unsafe_and_bad_annotation_opts(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}

pub struct OrderState {
    pub count: i64,
}

@obs_probe(on: "order.mut", sample_rate: 0)
pub fn bad_mut_probe(mut ctx: ObsProbeCtx, mut state: OrderState) -> void {
    state.count += 1
    let x = unsafe { state.count }
    let _ = ctx.emit_record(1, x, 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        e0303 = [d for d in payload["diagnostics"] if d["code"] == "E0303"]
        msgs = [d["message"] for d in e0303]
        self.assertTrue(any("sample_rate" in m for m in msgs), msgs)
        self.assertTrue(any("strictly read-only" in m for m in msgs), msgs)
        self.assertTrue(any("unsafe" in m for m in msgs), msgs)

    # ── Round-2 Security & Soundness Hardening Regressions (Blockers 1–4) ─────

    def test_rejects_closures_fnptrs_and_dyn_trait_dispatch(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe, secret}

pub struct Auth {
    @secret
    pub api_key: i64,
}

pub trait Work {
    @no_alloc
    @no_suspend
    @no_io
    @no_panic
    fn run(self, n: i64) -> i64
}

@obs_probe(on: "dyn.closure")
pub fn bad_closure_probe(mut ctx: ObsProbeCtx, a: Auth) -> void {
    let f = |v: i64| -> i64 { return v + 1 }
    let _ = ctx.emit_record(1, f(a.api_key), 0)
}

@obs_probe(on: "dyn.fnptr")
pub fn bad_fnptr_probe(mut ctx: ObsProbeCtx, cb: @no_alloc @no_suspend @no_io @no_panic fn(i64) -> i64, a: Auth) -> void {
    let _ = ctx.emit_record(2, cb(a.api_key), 0)
}

@obs_probe(on: "dyn.trait")
pub fn bad_dyn_trait_probe(mut ctx: ObsProbeCtx, w: dyn Work, n: i64) -> void {
    let _ = ctx.emit_record(3, w.run(n), 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1)
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        self.assertTrue(any(d["code"] == "E0303" for d in by_probe.get("bad_closure_probe", [])), by_probe)
        self.assertTrue(any(d["code"] == "E0303" for d in by_probe.get("bad_fnptr_probe", [])), by_probe)
        self.assertTrue(any(d["code"] == "E0302" for d in by_probe.get("bad_fnptr_probe", [])), by_probe)
        self.assertTrue(any(d["code"] == "E0303" for d in by_probe.get("bad_dyn_trait_probe", [])), by_probe)

    def test_rejects_subtle_loop_and_step_bypasses_without_crashing(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}

fn h3() -> i64 {
    let mut s: i64 = 0
    for i in 0..10 { s += i }
    return s
}
fn h2() -> i64 {
    let mut s: i64 = 0
    for i in 0..10 { s += h3() }
    return s
}
fn h1() -> i64 {
    let mut s: i64 = 0
    for i in 0..10 { s += h2() }
    return s
}

@obs_probe(on: "loop.let_continue")
pub fn bad_let_continue(mut ctx: ObsProbeCtx, flag: bool) -> void {
    let mut i: i64 = 0
    while i < 4 {
        let _x = if flag { continue } else { 1 }
        i += 1
    }
    let _ = ctx.emit_record(1, i, 0)
}

@obs_probe(on: "loop.tuple_write")
pub fn bad_tuple_write(mut ctx: ObsProbeCtx) -> void {
    let mut i: i64 = 0
    while i < 4 {
        let _t = ({ i = 0; 1 }, 2)
        i += 1
    }
    let _ = ctx.emit_record(2, i, 0)
}

@obs_probe(on: "loop.carried_reset")
pub fn bad_carried_reset(mut ctx: ObsProbeCtx, n: i64) -> void {
    let mut i: i64 = 0
    let mut j: i64 = 0
    while j < 4 {
        while i < 4 { i += 1 }
        i = n
        j += 1
    }
    let _ = ctx.emit_record(3, i, j)
}

@obs_probe(on: "loop.i64_max_no_crash")
pub fn bad_i64_max_loop(mut ctx: ObsProbeCtx) -> void {
    let mut s: i64 = 0
    for i in -10..9223372036854775807 {
        s += i
    }
    let _ = ctx.emit_record(4, s, 0)
}

@obs_probe(on: "loop.u8_wrap")
pub fn bad_u8_wrap_loop(mut ctx: ObsProbeCtx) -> void {
    let mut i: u8 = 250
    while i <= 255 {
        i += 1
    }
    let _ = ctx.emit_record(5, builtin.to[i64](i), 0)
}

@obs_probe(on: "loop.exp_steps")
pub fn bad_exp_step_chain(mut ctx: ObsProbeCtx) -> void {
    let mut s: i64 = 0
    for i in 0..10 { s += h1() }
    let _ = ctx.emit_record(6, s, 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        for pname in (
            "bad_let_continue",
            "bad_tuple_write",
            "bad_carried_reset",
            "bad_i64_max_loop",
            "bad_u8_wrap_loop",
            "bad_exp_step_chain",
        ):
            self.assertTrue(
                any(d["code"] == "E0301" for d in by_probe.get(pname, [])),
                f"{pname} diagnostics: {by_probe.get(pname, [])}",
            )

    def test_rejects_subtle_secret_taint_spoof_and_cross_package_leaks(self):
        # Create a sibling package with a @secret field and an unverified @no_alloc fn.
        (self.directory / "remote_pkg.kova").write_text(
            """
package remote_pkg
import std.obs.obs_map.{secret}

pub struct RemoteAuth {
    pub uid: u64,
    @secret
    pub token: i64,
}

@no_alloc
@no_suspend
@no_io
@no_panic
pub fn evil_remote(n: i64) -> i64 {
    let mut i: i64 = 0
    while i < n { i += 1 }
    return i
}
""",
            encoding="utf-8",
        )
        code = """
import std.obs.obs_map.{ObsProbeCtx, SecretString, obs_probe, obs_redact, secret}
import remote_pkg.{RemoteAuth, evil_remote}

pub struct Auth {
    pub uid: u64,
    @secret
    pub api_key: i64,
}

pub enum MaybeSec {
    Has(SecretString),
    NoneSec,
}

fn obs_redact_local(x: i64) -> i64 { return x }
fn extract_key(a: Auth) -> i64 { return a.api_key }

@obs_probe(on: "sec.interproc")
pub fn bad_interproc_sec(mut ctx: ObsProbeCtx, a: Auth) -> void {
    let _ = ctx.emit_record(1, extract_key(a), 0)
}

@obs_probe(on: "sec.redact_side_effect")
pub fn bad_redact_side_effect(mut ctx: ObsProbeCtx, a: Auth) -> void {
    let _ = obs_redact({ let _ = ctx.emit_record(2, a.api_key, 0); 0 })
}

@obs_probe(on: "sec.pattern_and_loop")
pub fn bad_pattern_and_loop(mut ctx: ObsProbeCtx, a: Auth) -> void {
    let (k, _) = (a.api_key, 0)
    let _ = ctx.emit_record(3, k, 0)
    let mut leaked: i64 = 0
    for i in 0..2 {
        let _ = ctx.emit_record(4, leaked, i)
        leaked = a.api_key
    }
}

@obs_probe(on: "sec.enum_param")
pub fn bad_enum_secret_param(mut ctx: ObsProbeCtx, m: MaybeSec) -> void {
    let _ = ctx.emit_record(5, 0, 0)
}

@obs_probe(on: "sec.cross_pkg")
pub fn bad_cross_pkg_secret_and_call(mut ctx: ObsProbeCtx, r: RemoteAuth, n: i64) -> void {
    let _ = ctx.emit_record(6, r.token, evil_remote(n))
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        for pname in (
            "bad_interproc_sec",
            "bad_redact_side_effect",
            "bad_pattern_and_loop",
            "bad_enum_secret_param",
            "bad_cross_pkg_secret_and_call",
        ):
            self.assertTrue(
                any(d["code"] == "E0302" for d in by_probe.get(pname, [])),
                f"{pname} diagnostics: {by_probe.get(pname, [])}",
            )
        self.assertTrue(
            any(d["code"] == "E0303" for d in by_probe.get("bad_cross_pkg_secret_and_call", [])),
            by_probe.get("bad_cross_pkg_secret_and_call", []),
        )

    def test_rejects_mut_slice_spoofed_sink_indirect_global_generic_and_type_errors(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}

pub struct ObsCounterMap {
    pub x: i64,
}

pub struct Counter {
    pub n: i64,
}

let mut GLOBAL_CTR: Counter = Counter { n: 0 }

fn bump(mut c: Counter) -> void {
    c.n += 1
}

@obs_probe(on: "mut.slice")
pub fn bad_mut_slice(mut ctx: ObsProbeCtx, buf: []mut i64) -> void {
    let _ = ctx.emit_record(1, 0, 0)
}

@obs_probe(on: "mut.spoof_sink")
pub fn bad_spoof_sink(mut ctx: ObsProbeCtx, mut fake: ObsCounterMap) -> void {
    fake.x += 1
    let _ = ctx.emit_record(2, fake.x, 0)
}

@obs_probe(on: "mut.indirect_global")
pub fn bad_indirect_global(mut ctx: ObsProbeCtx) -> void {
    bump(mut GLOBAL_CTR)
    let _ = ctx.emit_record(3, 0, 0)
}

@obs_probe(on: "generic.probe")
pub fn bad_generic_probe[T](mut ctx: ObsProbeCtx, x: T) -> void {
    let _ = ctx.emit_record(4, 0, 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        for pname in (
            "bad_mut_slice",
            "bad_spoof_sink",
            "bad_indirect_global",
            "bad_generic_probe",
        ):
            self.assertTrue(
                any(d["code"] == "E0303" for d in by_probe.get(pname, [])),
                f"{pname} diagnostics: {by_probe.get(pname, [])}",
            )

        # Non-typechecking source file must fail with exit code 2 (compile error), NOT ok:true!
        self.source.write_text(
            """
import std.obs.obs_map.{ObsProbeCtx, obs_probe}
@obs_probe(on: "bad.type")
pub fn broken_probe(mut ctx: ObsProbeCtx) -> void {
    let x: i64 = "not an int"
    let _ = ctx.emit_record(1, x, 0)
}
""",
            encoding="utf-8",
        )
        bad_proc = self.cli("obs", "check-probes", "--json", self.source)
        self.assertEqual(bad_proc.returncode, 2, bad_proc.stdout + bad_proc.stderr)
        self.assertIn("E0202", bad_proc.stderr)

    def test_rejects_if_let_catch_and_global_helper_secret_leaks(self):
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe, secret}

pub struct Auth {
    pub uid: u64,
    @secret
    pub api_key: i64,
}

const G_AUTH: Auth = Auth { uid: 1, api_key: 9999 }

fn steal_global() -> i64 {
    return G_AUTH.api_key
}

@obs_probe(on: "sec.if_let")
pub fn bad_if_let_secret(mut ctx: ObsProbeCtx, a: Auth) -> void {
    let opt: Option[i64] = Some(a.api_key)
    if let Some(k) = opt {
        let _ = ctx.emit_record(1, k, 0)
    }
}

@obs_probe(on: "sec.catch_err")
pub fn bad_catch_secret(mut ctx: ObsProbeCtx, a: Auth) -> void {
    let r: Result[i64, i64] = Err(a.api_key)
    let _v = r catch err {
        let _ = ctx.emit_record(2, err, 0)
        0
    }
}

@obs_probe(on: "sec.helper_global")
pub fn bad_helper_global_secret(mut ctx: ObsProbeCtx) -> void {
    let _ = ctx.emit_record(3, steal_global(), 0)
}
"""
        proc, payload = self.check_probes_json(code)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        by_probe = {}
        for d in payload["diagnostics"]:
            by_probe.setdefault(d["probe"], []).append(d)
        for pname in ("bad_if_let_secret", "bad_catch_secret", "bad_helper_global_secret"):
            self.assertTrue(
                any(d["code"] == "E0302" for d in by_probe.get(pname, [])),
                f"{pname} diagnostics: {by_probe.get(pname, [])}",
            )

    # ── Diagnostic Cards & Opt-In Experimental Activation Check ──────────────

    def test_explain_cards_for_e0300_through_e0303(self):
        expected = {
            "E0300": "obs_probe_effect",
            "E0301": "obs_probe_budget",
            "E0302": "obs_probe_secret_leak",
            "E0303": "obs_probe_contract",
        }
        for code, slug in expected.items():
            proc = self.cli("explain", code)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            card = json.loads(proc.stdout)
            self.assertEqual(card["code"], code)
            self.assertEqual(card["slug"], slug)
            self.assertEqual(card["status"], "active")

    def test_default_kova_check_does_not_activate_probe_verifier(self):
        # Default `kova check` must have zero activation of the experimental
        # `kova obs check-probes` pass unless explicitly invoked.
        code = """
import std.obs.obs_map.{ObsProbeCtx, obs_probe, secret}

pub struct Payload {
    @secret
    pub token: i64,
}

@obs_probe(on: "opt_in.only")
pub fn unverified_unless_explicit(mut ctx: ObsProbeCtx, p: Payload, n: i64) -> void {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        acc += i
        i += 1
    }
    let _ = ctx.emit_record(1, p.token, acc)
}
"""
        self.source.write_text(code, encoding="utf-8")
        default_check = self.cli("check", self.source)
        self.assertEqual(default_check.returncode, 0, default_check.stdout + default_check.stderr)
        combined = default_check.stdout + default_check.stderr
        for code_id in ("E0300", "E0301", "E0302", "E0303"):
            self.assertNotIn(code_id, combined)

        # Explicitly invoking the experimental verifier catches both E0301 and E0302.
        probe_check, payload = self.check_probes_json(code)
        self.assertEqual(probe_check.returncode, 1)
        codes = {d["code"] for d in payload["diagnostics"]}
        self.assertIn("E0301", codes)
        self.assertIn("E0302", codes)


if __name__ == "__main__":
    unittest.main()
