"""Subprocess E2E verification for KOV-1883 (flush lifecycle) and KOV-1886 (probes-off redaction).

Exercises real compiled Kova binaries in isolated subprocesses covering:
1. Normal exit with bounded flush (all buffered events exported, unexported == 0, exit 0)
2. Panic exit with BoundedFlushGuard + failing sink (terminal logs flushed AND original panic message + non-zero exit preserved!)
3. Recursive exporter re-entry (exporter triggers flush from inside export_batch & flush -> rejected cleanly, zero deadlock)
4. Hung sink under bounded timeout (returns promptly near timeout budget with accurate exported/unexported counts, zero deadlock)
5. Early worker exit (worker stops early -> producer finishes without deadlock, unexported accounted accurately)
6. Forced termination (SIGKILL -> process terminates immediately without running exit flush, modeled as non-guaranteed)
7. Default redaction & payload caps with `--obs=off` (dynamic probes completely disabled)
"""

import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
EXE_SUFFIX = ".exe" if os.name == "nt" else ""


class ObsExportLifecycleAndRedactionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kova_obs_lifecycle_")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def build_and_run(self, name: str, source: str, extra_flags=(), timeout_s: float = 30.0):
        src = self.work / f"{name}.kova"
        exe = self.work / f"{name}{EXE_SUFFIX}"
        src.write_text(source, encoding="utf-8")
        build = subprocess.run(
            [str(KOVA), "build", *extra_flags, str(src), "-o", str(exe)],
            env=dict(os.environ, KOVA_NO_CACHE="1", KOVA_STD_DIR=os.environ.get("KOVA_STD_DIR", str(ROOT / "std"))),
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(build.returncode, 0, f"build failed for {name}:\n{build.stdout}\n{build.stderr}")
        t0 = time.monotonic()
        run = subprocess.run(
            [str(exe)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        elapsed = time.monotonic() - t0
        return run, elapsed, exe

    def test_normal_exit_bounded_flush(self):
        source = '''
import std.fmt.{fmt_u64}
import std.mem.{SharedHandle}
import std.obs.causal_graph.{ObsEventRecord, ObsSeverity, TaskId}
import std.obs.exporter.{FlushReason, ObsPipeline, SyncFlushRegistry, register_pipeline_for_sync_flush, sync_flush_on_exit_bounded, with_sync_flush_registry}
import std.obs.sinks.log_sink.{LogSink}

fn main() {
    let reg = SyncFlushRegistry.new_shared()
    defer reg.drop()
    with_sync_flush_registry[void](reg, || {
        let sink = LogSink.new_json()
        let view = sink.clone_handle()
        let pipe = SharedHandle[ObsPipeline].new(ObsPipeline.new(16).add(sink.into_exporter()))
        let _ = register_pipeline_for_sync_flush(pipe)
        let t = TaskId.from_parts(1, 1)
        let _ = pipe.with_lock(|mut p| -> void {
            let _ = p.emit(ObsEventRecord.log_record(1, ObsSeverity.Info, t, 1, 2, 3, "app", "normal_ev_1", 100))
            let _ = p.emit(ObsEventRecord.log_record(1, ObsSeverity.Info, t, 1, 2, 3, "app", "normal_ev_2", 200))
        })
        let rep = sync_flush_on_exit_bounded(100_000_000)
        println("NORMAL_REPORT exported=" + fmt_u64(rep.exported_events) + " unexported=" + fmt_u64(rep.unexported_events))
        print(view.rendered_text())
        pipe.drop()
    })
}
'''
        res, _elapsed, _ = self.build_and_run("normal_exit", source)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("NORMAL_REPORT exported=2 unexported=0", res.stdout)
        self.assertIn('"msg":"normal_ev_1"', res.stdout)
        self.assertIn('"msg":"normal_ev_2"', res.stdout)

    def test_panic_flushes_terminal_log_and_preserves_original_panic(self):
        source = '''
import std.mem.{SharedHandle}
import std.obs.causal_graph.{CausalSliceView, ObsBatchView, ObsEventRecord, ObsSeverity, TaskId}
import std.obs.exporter.{ObsExportErr, ObsExporter, ObsPipeline, run_void_with_panic_flush}
import std.obs.sinks.log_sink.{LogSink, LogSinkFormat}

struct FailingFlushSink {}
impl ObsExporter for FailingFlushSink {
    @no_suspend fn name(self) -> String { return "fail_flush" }
    @no_suspend fn export_batch(mut self, _b: ObsBatchView) -> Result[void, ObsExportErr] { return Ok(void) }
    @no_suspend fn export_slice(mut self, _s: CausalSliceView) -> Result[void, ObsExportErr] { return Ok(void) }
    @no_suspend fn flush(mut self) -> Result[void, ObsExportErr] { return Err(ObsExportErr.FlushFailed) }
}

@no_suspend
fn print_line(line: String) -> Result[void, ObsExportErr] {
    eprintln("FLUSHED_ON_PANIC:" + line)
    return Ok(void)
}

fn main() {
    let sink = LogSink.with_config(LogSinkFormat.Json, ObsSeverity.Debug, true, Some(print_line))
    let pipe = SharedHandle[ObsPipeline].new(
        ObsPipeline.new(16).add(sink.into_exporter()).add(FailingFlushSink {})
    )
    defer pipe.drop()
    let p_body = pipe.clone_handle()
    run_void_with_panic_flush(pipe, 100_000_000, || {
        let t = TaskId.from_parts(2, 1)
        let _ = p_body.try_with_lock(|mut p| -> void {
            let _ = p.emit(ObsEventRecord.log_record(2, ObsSeverity.Error, t, 1, 2, 3, "app", "terminal_before_panic", 500))
        })
        assert_msg(false, "ORIGINAL_FATAL_PANIC_SENTINEL")
    })
    p_body.drop()
}
'''
        res, _elapsed, _ = self.build_and_run("panic_flush", source)
        # Flush failure in FailingFlushSink MUST NOT swallow the original panic or turn exit code into 0!
        self.assertNotEqual(res.returncode, 0)
        combined = res.stdout + "\n" + res.stderr
        self.assertIn("ORIGINAL_FATAL_PANIC_SENTINEL", combined)
        self.assertIn("FLUSHED_ON_PANIC:", combined)
        self.assertIn("terminal_before_panic", combined)

    def test_recursive_exporter_reentry_subprocess(self):
        source = '''
import std.fmt.{fmt_u64}
import std.mem.{SharedHandle}
import std.obs.causal_graph.{BoundaryOp, CausalSliceView, ObsBatchView, ObsEventRecord, TaskId}
import std.obs.exporter.{ObsExportErr, ObsExporter, ObsPipeline, SyncFlushRegistry, register_pipeline_for_sync_flush, sync_flush_on_exit_bounded, sync_flush_on_panic_bounded, with_sync_flush_registry}

@unique
struct ReState { rej: u64 }
@unique
struct ReExp { st: SharedHandle[ReState] }
impl ObsExporter for ReExp {
    @no_suspend fn name(self) -> String { return "reentrant" }
    @no_suspend fn export_batch(mut self, _b: ObsBatchView) -> Result[void, ObsExportErr] {
        // Reentry from a no-suspend callback must use the nonblocking panic path.
        let r = sync_flush_on_panic_bounded(10_000_000)
        let _ = self.st.try_with_lock(|mut s| -> void { s.rej = s.rej.wrapping_add(r.reentry_rejected) })
        return Ok(void)
    }
    @no_suspend fn export_slice(mut self, _s: CausalSliceView) -> Result[void, ObsExportErr] { return Ok(void) }
    @no_suspend fn flush(mut self) -> Result[void, ObsExportErr] {
        let r = sync_flush_on_panic_bounded(10_000_000)
        let _ = self.st.try_with_lock(|mut s| -> void { s.rej = s.rej.wrapping_add(r.reentry_rejected) })
        return Ok(void)
    }
}
impl Drop for ReExp {
    fn drop(move self) -> void { let ReExp { st: move s } = move self; s.drop() }
}

fn main() {
    let reg = SyncFlushRegistry.new_shared()
    defer reg.drop()
    with_sync_flush_registry[void](reg, || {
        let st = SharedHandle[ReState].new(ReState { rej: 0 })
        let exp = ReExp { st: st.clone_handle() }
        let pipe = SharedHandle[ObsPipeline].new(ObsPipeline.new(8).add(move exp))
        let _ = register_pipeline_for_sync_flush(pipe)
        let _ = pipe.with_lock(|mut p| -> void {
            let _ = p.emit(ObsEventRecord.boundary_event(3, TaskId.root(), BoundaryOp.Io, "re", "ev", 1, 0, 1, 10))
        })
        let rep = sync_flush_on_exit_bounded(100_000_000)
        let rej = st.with_lock(|mut s| -> u64 { return s.rej }) catch { 0 }
        println("REENTRY exported=" + fmt_u64(rep.exported_events) + " rejected=" + fmt_u64(rej))
        pipe.drop()
        st.drop()
    })
}
'''
        res, elapsed, _ = self.build_and_run("reentry_flush", source)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 5.0)
        self.assertIn("REENTRY exported=1 rejected=2", res.stdout)

    def test_hung_sink_and_early_worker_exit_bounded_timeout(self):
        source = '''
import std.fmt.{fmt_u64}
import std.obs.causal_graph.{BoundaryOp, CausalSliceView, ObsBatchView, ObsEventRecord, TaskId}
import std.obs.exporter.{FlushReason, IsolatedObsHub, ObsExportErr, ObsExporter, ObsOverflowPolicy}
import std.obs.sinks.sim_ledger_sink.{SimLedgerSink}
import std.task.{TaskMgr, monotonic_now_ns}
import std.time.{Deadline, Duration}

extern "C" fn kova_carrier_yield_once() -> void

@no_suspend
fn now_u64() -> u64 {
    let raw = monotonic_now_ns()
    return if raw > 0 { builtin.lossy_to[u64](raw) } else { 0 }
}

@unique
struct HungSink {}
impl ObsExporter for HungSink {
    @no_suspend fn name(self) -> String { return "hung" }
    @no_suspend fn export_batch(mut self, _b: ObsBatchView) -> Result[void, ObsExportErr] {
        let until = now_u64().saturating_add(400_000_000)
        while now_u64() < until {
            unsafe { kova_carrier_yield_once() }
        }
        return Ok(void)
    }
    @no_suspend fn export_slice(mut self, _s: CausalSliceView) -> Result[void, ObsExportErr] { return Ok(void) }
    @no_suspend fn flush(mut self) -> Result[void, ObsExportErr] { return Ok(void) }
}

fn main() {
    let fast = SimLedgerSink.new()
    let fast_v = fast.clone_handle()
    let early = SimLedgerSink.new()

    let mut hub = IsolatedObsHub.new(32)
    let fw = hub.add_sink(fast.into_exporter(), 16, ObsOverflowPolicy.DropNewest)
    let hw = hub.add_sink(HungSink {}, 16, ObsOverflowPolicy.DropNewest)
    let ew = hub.add_sink(early.into_exporter(), 16, ObsOverflowPolicy.DropNewest)

    let mgr = TaskMgr.isolated(3, 0)
    defer mgr.destroy()

    let hw1 = hw.clone_handle()
    let ew1 = ew.clone_handle()
    let _ = mgr.spawn(move || { hw1.run_worker_loop(2); hw1.drop() })
    let _ = mgr.spawn(move || {
        // Early worker exits immediately without draining remaining events!
        ew1.mark_worker_exited()
        ew1.drop()
    })

    let t = TaskId.from_parts(4, 1)
    let mut k: u64 = 1
    while k <= 5 {
        let _ = hub.emit(ObsEventRecord.boundary_event(4, t, BoundaryOp.Io, "h", "ev", k, 0, 1, 0))
        k += 1
    }

    // Drain the fast sink deterministically before starting the bounded flush.
    let fast_drained = fw.drain_once(5).is_ok()
    let rep = hub.flush_with_timeout(FlushReason.GracefulExit, 40_000_000)
    let timed = if rep.timed_out { "true" } else { "false" }
    println("HUNG_FLUSH timed_out=" + timed + " exported=" + fmt_u64(rep.exported_events) + " unexported=" + fmt_u64(rep.unexported_events) + " fast=" + fmt_u64(builtin.lossy_to[u64](fast_v.event_count())))
    if !fast_drained {
        println("FAST_DRAIN_FAILED")
    }
    let _ = hub.shutdown_with_timeout(30_000_000)
    let _ = mgr.join(Deadline.after(Duration.from_millis(800)))
    fw.drop()
    hw.drop()
    ew.drop()
}
'''
        res, elapsed, _ = self.build_and_run("hung_and_early", source)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(elapsed, 5.0)
        self.assertIn("HUNG_FLUSH timed_out=true", res.stdout)
        self.assertIn("fast=5", res.stdout)
        self.assertNotIn("FAST_DRAIN_FAILED", res.stdout)
        self.assertNotIn("unexported=0", res.stdout)

    def test_forced_termination_sigkill_non_guaranteed(self):
        source = '''
import std.obs.exporter.{FlushGuarantee, forced_termination_flush_report}
import std.task.{monotonic_now_ns}

extern "C" fn kova_carrier_yield_once() -> void

fn main() {
    let rep = forced_termination_flush_report(3)
    let tag = match rep.guarantee {
        FlushGuarantee.NonGuaranteedForcedTermination => "NON_GUARANTEED",
        _ => "UNEXPECTED",
    }
    eprintln("READY " + tag)
    // Wait until SIGKILL arrives; exit hooks cannot run on SIGKILL.
    let until = monotonic_now_ns() + 10_000_000_000
    while monotonic_now_ns() < until {
        unsafe { kova_carrier_yield_once() }
    }
    eprintln("FLUSH_SHOULD_NOT_RUN")
}
'''
        src = self.work / "forced_kill.kova"
        exe = self.work / f"forced_kill{EXE_SUFFIX}"
        src.write_text(source, encoding="utf-8")
        build = subprocess.run(
            [str(KOVA), "build", str(src), "-o", str(exe)],
            env=dict(os.environ, KOVA_NO_CACHE="1", KOVA_STD_DIR=os.environ.get("KOVA_STD_DIR", str(ROOT / "std"))),
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(build.returncode, 0, build.stderr)
        proc = subprocess.Popen([str(exe)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            ready_line = proc.stderr.readline()
            self.assertIn("READY NON_GUARANTEED", ready_line)
            if hasattr(signal, "SIGKILL"):
                proc.send_signal(signal.SIGKILL)
            else:
                proc.kill()
            _out_rest, err_rest = proc.communicate(timeout=5)
            if hasattr(signal, "SIGKILL"):
                self.assertEqual(proc.returncode, -signal.SIGKILL)
            else:
                self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("FLUSH_SHOULD_NOT_RUN", err_rest)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_redaction_holds_with_obs_probes_disabled(self):
        source = '''
import std.obs.causal_graph.{ObsEventRecord, ObsSeverity, TaskId}
import std.obs.exporter.{ObsPipeline}
import std.obs.sinks.log_sink.{LogSink}
import std.obs.sinks.otel_sink.{OtelSink}
import std.obs.sinks.slice_sink.{SliceSink}

fn main() {
    let log = LogSink.new_json()
    let log_v = log.clone_handle()
    let otel = OtelSink.new("probes-off", "0.6.2", "test")
    let otel_v = otel.clone_handle()
    let slice = SliceSink.new()
    let slice_v = slice.clone_handle()

    let mut pipe = ObsPipeline.new(8)
        .add(log.into_exporter())
        .add(otel.into_exporter())
        .add(slice.into_exporter())

    let rec = ObsEventRecord.log_record(
        57, ObsSeverity.Warn, TaskId.from_parts(1, 1), 1, 2, 3, "auth",
        "login failed Bearer rawSecretTokenProbesOff99 for user@private.example", 1000,
    ).with_attr_str("api_key", "sk_live_PROBES_OFF_SECRET_123456")
        .with_attr_str("a.b.c.d.e", "too_deep_probes_off")
    let _ = pipe.emit(rec)
    let _ = pipe.trigger_hindsight_freeze("freeze_probes_off", 57, TaskId.root(), 2000)
    let _ = pipe.flush_all(3000)
    println("LOG:" + log_v.rendered_text())
    println("OTEL:" + otel_v.all_payloads_joined())
    println("SLICE:" + slice_v.last_capsule())
}
'''
        res, _elapsed, _ = self.build_and_run("redaction_obs_off", source, extra_flags=("--obs=off",))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("rawSecretTokenProbesOff99", res.stdout)
        self.assertNotIn("user@private.example", res.stdout)
        self.assertNotIn("sk_live_PROBES_OFF_SECRET_123456", res.stdout)
        self.assertNotIn("too_deep_probes_off", res.stdout)
        self.assertIn("[REDACTED]", res.stdout)
        self.assertIn("[REJECTED:MAX_DEPTH]", res.stdout)


if __name__ == "__main__":
    unittest.main()
