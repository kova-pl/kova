"""Native deterministic test failures must round-trip through the real CLI."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class DeterministicTesting(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "example_test.kova"

    def cli(self, *args, text=True):
        return subprocess.run(
            [KOVA, *args], cwd=self.source.parent, text=text, capture_output=True,
            env={**os.environ, "KOVA_STD_DIR": str(ROOT / "std")}, timeout=300,
        )

    def failure(self, kind):
        run = self.cli("test", self.source)
        self.assertNotEqual(run.returncode, 0)
        match = re.search(r"trace_hash=([a-f0-9]+) --replay (" + kind + r"-v1:\S+)", run.stderr)
        self.assertIsNotNone(match, run.stderr)
        return match.group(0), match.group(2)

    def test_property_replays_minimized_choices_without_generation(self):
        source = """
import std.testing.snapshot.prop.{check_property, PropCtx}

fn fails(ctx: PropCtx) -> bool {
    let _ = ctx.gen_int_range(0, 100)
    return false
}

@test("property")
fn property_test() -> void {
    let result = check_property(99, 10, 50, fails) catch { assert(false) return }
    if let Some(failure) = result {
        failure.replay.destroy()
        assert(false)
    }
}
"""
        self.source.write_text(source)
        message, token = self.failure("prop")
        self.assertEqual(token, "prop-v1:99:0:99.100,0.")
        self.assertEqual((message, token), self.failure("prop"))
        self.source.write_text(source.replace("10, 50", "0, 0"))
        replay = self.cli("test", "--replay", token, self.source)
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("[replay] " + token, replay.stderr)
        self.assertIn(message, replay.stderr)
        self.assertNotIn("no matching test", replay.stderr)
        wrong_bound = self.cli("test", self.source, "--replay=" + token.replace("100,", "10,"))
        self.assertNotEqual(wrong_bound.returncode, 0)
        self.assertNotIn("[replay]", wrong_bound.stderr)

    def test_workspace_replay_checks_all_targets(self):
        root = self.source.parent
        (root / "kova.work").write_text('Workspace { members: ["alpha", "beta"] }')
        for name, seed in [("alpha", 11), ("beta", 99)]:
            member = root / name
            (member / "tests").mkdir(parents=True)
            (member / "mod.kova").write_text(f'Mod {{ name: "{name}" }}')
            (member / "tests/example_test.kova").write_text(f"""
import std.testing.snapshot.prop.{{check_property, PropCtx}}

fn passes(ctx: PropCtx) -> bool {{
    let _ = ctx.gen_int_range(0, 100)
    return true
}}

@test("{name}")
fn {name}_test() -> void {{
    let _ = check_property({seed}, 0, 0, passes) catch {{ assert(false) return }}
}}
""")

        def replay(seed):
            return self.cli("test", root, "--workspace", "--replay", f"prop-v1:{seed}:0:{seed}.100,0.")

        for seed in (11, 99):
            run = replay(seed)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn(f"[replay] prop-v1:{seed}:", run.stderr)
            self.assertIn("[PASS] alpha_test", run.stdout)
            self.assertIn("[PASS] beta_test", run.stdout)
        missing = replay(42)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("[PASS] beta_test", missing.stdout)
        self.assertEqual(missing.stderr.count("no matching test"), 1)

        (root / "alpha/tests/example_test.kova").write_text(
            '@test("broken") fn broken() -> void { assert(false) }\n')
        failed = replay(99)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("[replay] prop-v1:99:", failed.stderr)
        self.assertNotIn("no matching test", failed.stderr)

    def test_rejects_invalid_or_unused_tokens(self):
        self.source.write_text('@test("plain") fn plain() -> void {}\n')
        for args in [("test", "--replay"), ("test", "--replay=invalid"),
                     ("check", "--replay=prop-v1:1:0:1.")]:
            self.assertNotEqual(self.cli(*args).returncode, 0)
        run = self.cli("test", self.source, "--json", "--replay", "prop-v1:1:0:1.")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("no matching test", json.loads(run.stdout)["data"]["stderr"])

    def test_diagnostics_cannot_acknowledge_replay(self):
        token = "prop-v1:1:0:1."
        self.source.write_text(f"""
import std.io.{{eprintln}}
@test("plain")
fn plain() -> void {{
    eprintln("[replay] {token}")
}}
""")
        run = self.cli("test", self.source, "--replay", token)
        self.assertIn("[replay] " + token, run.stderr)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("no matching test", run.stderr)

    def test_replay_preserves_binary_output(self):
        self.source.write_text("""
import std.io.{stdout, stderr, write_all}
import std.testing.snapshot.prop.{check_property, PropCtx}

fn passes(ctx: PropCtx) -> bool { return true }

@test("binary")
fn binary() -> void {
    let mut out = stdout()
    let mut err = stderr()
    let data: []u8 = [255, 0, 128]
    write_all(mut out, data) catch { assert(false) return }
    write_all(mut err, data) catch { assert(false) return }
    let _ = check_property(1, 0, 0, passes) catch { assert(false) return }
}
""")
        for seed in (1, 2):
            with self.subTest(seed=seed):
                token = f"prop-v1:{seed}:0:{seed}."
                run = self.cli("test", self.source, "--replay", token, text=False)
                self.assertIn(bytes([255, 0, 128]), run.stdout)
                self.assertIn(bytes([255, 0, 128]), run.stderr)
                self.assertEqual(run.returncode, 0 if seed == 1 else 1, run.stderr)
                self.assertEqual(b"no matching test" in run.stderr, seed != 1)

    def test_replay_rejects_modes_that_skip_matching(self):
        self.source.write_text('@test("plain") fn plain() -> void {}\n')
        for mode in ("--doc", "--affected", "--verify-rts"):
            replay = ("--replay", "prop-v1:1:0:1.")
            for flags in [(mode, *replay), (*replay, mode)]:
                with self.subTest(flags=flags):
                    run = self.cli("test", self.source, *flags)
                    self.assertEqual(run.returncode, 2, run.stderr)
                    self.assertIn("--replay", run.stderr)

    def test_schedule_replays_payload_and_failure_identity(self):
        source = """
import std.bytes.{Bytes}
import std.testing.sim.{DecisionLog, DecisionLogView, ScheduleShrinker, CLOCK_ADVANCE}

fn replay(candidate: i64, ctx: i64, outcome: i64) -> i32 {
    let log = DecisionLogView.from_replay(candidate)
    for i in 0..log.len() {
        if log.payload_byte(i, 0) == Some(165) {
            ScheduleShrinker.report_failure(outcome, 71, 902)
        }
    }
    return 1
}

@test("schedule")
fn schedule_test() -> void {
    let log = DecisionLog.new()
    defer log.destroy()
    assert(log.push(CLOCK_ADVANCE, 0, 100))
    let mut bytes = Bytes.try_with_capacity(2) catch { assert(false) return }
    defer bytes.drop()
    bytes.push_byte(165) catch { assert(false) return }
    bytes.push_byte(1) catch { assert(false) return }
    assert(log.push_payload(7, mut bytes))
    if let Some(failure) = ScheduleShrinker.shrink(log, 71, 902, replay, 0) {
        failure.destroy()
        assert(false)
    }
}
"""
        self.source.write_text(source)
        message, token = self.failure("sim")
        self.assertEqual(token, "sim-v1:71:902:12,7,0,165")
        self.source.write_text(source.replace("push_byte(165)", "push_byte(42)"))
        self.assertEqual(self.cli("test", self.source).returncode, 0)
        replay = self.cli("test", self.source, "--json", "--replay=" + token)
        self.assertNotEqual(replay.returncode, 0)
        stderr = json.loads(replay.stdout)["data"]["stderr"]
        self.assertIn("[replay] " + token, stderr)
        self.assertIn(message, stderr)
        self.assertNotIn("no matching test", stderr)
        for invalid in [token.replace("902", "903"), token.replace("165", "256")]:
            rejected = self.cli("test", self.source, "--replay", invalid)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertNotIn("[replay]", rejected.stderr)

    def test_deterministic_scope_audits_pending_timers(self):
        self.source.write_text("""
import std.fs.mem.{MemFs}
import std.testing.{ManualClock, with_deterministic}
import std.time.{Duration}

fn pending(move fs: MemFs, clock: ManualClock) -> void {
    fs.close()
    assert(clock.schedule_timer(Duration.from_ns(1)).is_some())
}

@test("unfinished timer")
fn unfinished() -> void { with_deterministic(7, pending) }
""")
        run = self.cli("test", self.source)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("deterministic test left resources pending", run.stderr)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "native allocator hooks")
    def test_heap_budget_counts_allocations_even_after_free(self):
        source = """
import std.collections.{Vec}

@test("unrelated")
fn unrelated() -> void {
    let data = Vec[i64].with_capacity(1)
    data.drop()
}

@test("no heap")
@budget(max_heap_allocs: 0)
fn limited() -> void {
    let mut data = Vec[i64].new()
    assert(data.len() == 0)
    data.drop()
}
"""
        self.source.write_text(source)
        run = self.cli("test", self.source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("[PASS] limited", run.stdout)
        self.source.write_text(source.replace("assert(data.len() == 0)", "data.push(42)"))
        for _ in range(2):
            failed = self.cli("test", self.source)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("heap allocation budget exceeded: limited", failed.stderr)
            self.assertNotIn("[PASS] limited", failed.stdout)

    def test_unknown_budget_is_not_silently_ignored(self):
        self.source.write_text('@budget(typo: 0) @test("bad") fn bad() {}\n')
        run = self.cli("test", self.source)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("@budget(max_heap_allocs: 0)", run.stderr)

    def test_static_proof_counts_survive_caching_and_leave_stdout_clean(self):
        loop = """
fn count(text: String) -> i64 {
    let mut i: i64 = 0
    while i < text.len() { i += 1 }
    return i
}
fn main() { assert(count("abc") == 3) }
"""
        self.source.write_text(loop)
        plain = self.cli("check", self.source)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("prove-stats", plain.stderr)
        for command in ["check", "build", "build", "run"]:
            result = self.cli(command, self.source, "--prove-stats")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("prove-stats: traps_eliminated=1 bounds=0 overflow=1", result.stderr)
            self.assertNotIn("prove-stats", result.stdout)
        self.source.write_text(loop.replace("i += 1", "i -= 1"))
        result = self.cli("check", self.source, "--prove-stats", "--emit-llvm")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("traps_eliminated=0 bounds=0 overflow=0", result.stderr)
        self.assertIn("llvm.ssub.with.overflow", result.stdout)
