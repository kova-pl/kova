"""End-to-end regressions for progressive lint on typed HIR, CFG and PIR."""

from collections import Counter
import json
import os
from pathlib import Path
import shutil
import subprocess
import textwrap

from test_print_link_args_and_perf_hints import CliTest
from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()
PHASE_TWO = {
    "W0103", "W0105", "W0108", "W1003", "W1004", "W1006", "W1102",
    "W1103", "W1104", "W1106", "W1107", "W1108", "W1201", "W1207", "W1213",
}


class ProgressiveLintPhase2Tests(CliTest):
    def source(self, text):
        return self.write("phase_two.kova", textwrap.dedent(text).lstrip())

    def invoke(self, path, *options, status=0, format="json", compiler=COMPILER, env=None, timeout=180):
        proc = subprocess.run(
            [compiler, "lint", f"--format={format}", "--no-baseline", *options, path],
            cwd=self.work, env=env, capture_output=True, text=True, timeout=timeout,
        )
        tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-80:])[-12_000:]
        self.assertEqual(proc.returncode, status, tail)
        return proc.stdout

    def lint(self, path, *options):
        report = json.loads(self.invoke(path, *options))
        self.assertEqual(report["errors"], [])
        return report

    def findings(self, report, code, *symbols):
        findings = [item for item in report["warnings"] if item["code"] == code]
        self.assertCountEqual([item["symbol"] for item in findings], symbols, findings)
        return findings

    def test_reachability_uses_terminators_boolean_guards_and_cfg_joins(self):
        path = self.source("""
            pub fn returns() -> i64 {
                return 1
                return 2
            }
            pub fn constant() -> i64 {
                if false { return 100 }
                return 2
            }
            pub fn contradiction(x: i64) -> i64 {
                if x == 0 && x != 0 { return 100 }
                return x
            }
            pub fn join(x: i64) -> i64 {
                if x == 0 || x == 1 { return x }
                return x + 1
            }
        """)
        self.findings(self.lint(path), "W0105", "returns", "constant", "contradiction")

    def test_unused_mut_fixes_only_the_unwritten_binding(self):
        path = self.source("""
            struct Counter { value: i64 }
            impl Counter {
                fn inc(mut self) { self.value += 1 }
            }

            pub fn bindings(cond: bool) -> i64 {
                let mut spare = 7
                let mut tally = 1
                if cond {
                    let mut spare = 3
                    spare += 1
                    tally += spare
                }
                let mut counter = Counter { value: 0 }
                counter.inc()
                return spare + tally + counter.value
            }
        """)
        unused, = self.findings(self.lint(path), "W0103", "bindings")
        self.assertTrue(unused["fixable"])
        report = self.lint(path, "--fix")
        self.assertGreater(report["applied_fixes"], 0)
        text = path.read_text()
        self.assertIn("let spare = 7", text)
        self.assertIn("let mut spare = 3", text)
        self.assertIn("let mut tally = 1", text)
        self.assertIn("let mut counter = Counter", text)
        self.assertIn("fn inc(mut self)", text)
        self.findings(self.lint(path), "W0103")

    def test_cleanup_must_cover_every_exit_and_precede_try(self):
        path = self.source("""
            struct Handle { id: i64 }
            impl Handle { fn close(self) {} }

            fn fallible() -> Result[i64, i64] { return Err(9) }

            pub fn partial(flag: bool) -> i64 {
                let _handle = Handle { id: 1 }
                if flag { _handle.close() }
                return 0
            }
            pub fn exhaustive(flag: bool) -> i64 {
                let handle = Handle { id: 1 }
                if flag { handle.close(); return 1 }
                handle.close()
                return 0
            }
            pub fn late() -> Result[i64, i64] {
                let handle = Handle { id: 1 }
                let result = try fallible()
                defer handle.close()
                return Ok(result)
            }
            pub fn late_postfix() -> Result[i64, i64] {
                let handle = Handle { id: 1 }
                let result = fallible()?
                errdefer handle.close()
                handle.close()
                return Ok(result)
            }
            pub fn early() -> Result[i64, i64] {
                let handle = Handle { id: 1 }
                defer handle.close()
                let result = try fallible()
                return Ok(result)
            }
            pub fn rollback() -> Result[i64, i64] {
                let handle = Handle { id: 1 }
                errdefer handle.close()
                let result = try fallible()
                handle.close()
                return Ok(result)
            }
            pub fn acquire_fallibly() -> Result[i64, i64] {
                let id = try fallible()
                let handle = Handle { id: id }
                defer handle.close()
                return Ok(id)
            }
            pub fn disjoint(flag: bool) -> Result[i64, i64] {
                let handle = Handle { id: 1 }
                if flag { return Ok(try fallible()) }
                defer handle.close()
                return Ok(0)
            }
        """)
        report = self.lint(path)
        warnings = self.findings(report, "W0108", "partial", "late", "late_postfix", "disjoint")
        self.assertTrue(any("`_handle`" in item["message"] for item in warnings))
        self.findings(report, "W1003", "late", "late_postfix")

    def test_cleanup_reports_each_resource_at_the_same_fallible_step(self):
        path = self.source("""
            struct Handle { id: i64 }
            impl Handle { fn close(self) {} }
            fn fallible() -> Result[i64, i64] { return Err(9) }

            pub fn late_cleanup() -> Result[i64, i64] {
                let first = Handle { id: 1 }
                let second = Handle { id: 2 }
                let result = try fallible()
                defer first.close()
                defer second.close()
                return Ok(result)
            }
        """)
        findings = self.findings(self.lint(path), "W1003", "late_cleanup", "late_cleanup")
        self.assertCountEqual([item["message"] for item in findings], [
            "register cleanup for `first` before this fallible step",
            "register cleanup for `second` before this fallible step",
        ])

    def test_owning_pattern_bindings_are_checked_after_guards(self):
        path = self.source("""
            struct Handle { id: i64 }
            impl Handle { fn close(move self) {} }

            pub fn leaks() -> i64 {
                return match Some(Handle { id: 1 }) {
                    Some(_handle) => 1,
                    None => 0,
                }
            }
            pub fn releases(value: Option[Handle], flag: bool) -> i64 {
                return match value {
                    Some(handle) if flag => { handle.close(); 1 },
                    Some(handle) => { handle.close(); 2 },
                    None => 0,
                }
            }
        """)
        leak, = self.findings(self.lint(path), "W0108", "leaks")
        self.assertIn("`_handle`", leak["message"])

    def test_channel_close_keeps_the_handle_live_until_destroy(self):
        path = self.source("""
            import std.sync.{Channel}

            @io
            pub fn close_only() {
                let channel = Channel[i64].create(1)
                defer channel.close()
            }
            @io
            pub fn destroy_after_close() {
                let channel = Channel[i64].create(1)
                defer channel.destroy()
                channel.close()
            }
        """)
        self.findings(self.lint(path), "W0108", "close_only")

    def test_structured_check_and_lsp_collect_cfg_lints_and_quick_fix(self):
        path = self.source("""
            struct Handle { id: i64 }
            impl Handle { fn close(move self) {} }
            pub fn exercise() -> i64 {
                let mut count = 7
                let _handle = Handle { id: 1 }
                return count
            }
        """)
        output = self.run_command([COMPILER, "check", "--format=json", self.work], cwd=self.work)
        target, = json.loads(output)["targets"]
        codes = [item["code"] for item in target["lints"]]
        self.assertCountEqual([code for code in codes if code in {"W0103", "W0108"}], ["W0103", "W0108"])

        document = {"uri": path.as_uri()}
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "keel", "text": path.read_text(),
            }})
            + lsp_frame("textDocument/codeAction", request_id=2, params={
                "textDocument": document, "context": {"diagnostics": []},
                "range": {"start": {"line": 3, "character": 12}, "end": {"line": 3, "character": 17}},
            })
            + lsp_frame("shutdown", request_id=3)
            + lsp_frame("exit")
        )
        proc = subprocess.run([COMPILER, "lsp"], input=session, cwd=self.work, capture_output=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode()[-12000:])
        messages = list(lsp_responses(proc.stdout))
        published, = [msg for msg in messages if msg.get("method") == "textDocument/publishDiagnostics"]
        codes = [item["code"] for item in published["params"]["diagnostics"]]
        self.assertCountEqual([code for code in codes if code in {"W0103", "W0108"}], ["W0103", "W0108"])
        reply, = [msg for msg in messages if msg.get("id") == 2]
        fix, = [action for action in reply["result"] if action["diagnostics"][0]["code"] == "W0103"]
        self.assertEqual(fix["edit"]["changes"][document["uri"]], [{
            "range": {"start": {"line": 3, "character": 8}, "end": {"line": 3, "character": 12}},
            "newText": "",
        }])

    def test_select_diagnostics_distinguish_cancellation_and_spin(self):
        path = self.source("""
            @io
            pub fn no_cancel() -> i64 {
                return select { tick_ns(1) => 1 }
            }
            @io
            pub fn spinning() -> i64 {
                let mut index = 0
                while index < 2 {
                    index += select { tick_ns(0) => 1, canceled => 2 }
                }
                return index
            }
            @io
            pub fn clamped() -> i64 {
                let mut index = 0
                while index < 2 {
                    index += select { tick_ns(-1) => 1, canceled => 2 }
                }
                return index
            }
            @io
            pub fn waits() -> i64 {
                let mut index = 0
                while index < 2 {
                    index += select { tick_ns(1) => 1, canceled => 2 }
                }
                return index
            }
        """)
        findings = self.findings(self.lint(path), "W1004", "no_cancel", "spinning", "clamped")
        self.assertCountEqual([item["symbol"] for item in findings if "busy-spin" in item["message"]],
                              ["spinning", "clamped"])

    def test_identical_branches_and_self_assignment_use_resolved_operands(self):
        path = self.source("""
            enum Choice { Left, Right }
            pub fn same_if(cond: bool) -> i64 {
                return if cond { 1 } else { 1 }
            }
            fn same_match(choice: Choice) -> i64 {
                return match choice { Choice.Left => 1, Choice.Right => 1 }
            }
            pub fn self_assign() -> i64 {
                let mut value = 1
                value = value
                return value
            }
            fn different(cond: bool, choice: Choice) -> i64 {
                let mut value = if cond { 1 } else { 2 }
                value = match choice { Choice.Left => 1, Choice.Right => 2 }
                return value
            }
        """)
        self.findings(self.lint(path), "W1006", "same_if", "same_match", "self_assign")

    def test_inline_expect_and_deny_apply_to_branch_findings(self):
        path = self.source("""
            @expect(W1006, reason: "intentional duplicate")
            pub fn acknowledged(cond: bool) -> i64 { return if cond { 1 } else { 1 } }
        """)
        report = self.lint(path)
        self.findings(report, "W1006")
        self.assertFalse(any("unfulfilled" in item["message"] for item in report["warnings"]))
        path.write_text(path.read_text().replace(
            '@expect(W1006, reason: "intentional duplicate")', "@deny(W1006)"
        ))
        report = json.loads(self.invoke(path, status=1))
        self.assertTrue(any(item["code"] == "E0809" for item in report["errors"]))

    def test_sentinel_fallback_and_small_enum_wildcard_are_nursery_rules(self):
        path = self.source("""
            enum Failure { Closed, Timeout, Invalid }
            fn number() -> Result[i64, i64] { return Err(1) }
            fn text() -> Result[String, i64] { return Err(1) }
            pub fn hides_number() -> Result[i64, i64] {
                return Ok(number() catch { -1 })
            }
            pub fn hides_text() -> Result[String, i64] {
                return Ok(text() catch { "" })
            }
            pub fn forwards() -> Result[i64, i64] {
                let value = try number()
                return Ok(value)
            }
            pub fn plain() -> i64 {
                return number() catch { -1 }
            }
            fn masks(failure: Failure) -> i64 {
                return match failure { Failure.Closed => 1, _ => 2 }
            }
            fn exhaustive(failure: Failure) -> i64 {
                return match failure { Failure.Closed => 1, Failure.Timeout => 2, Failure.Invalid => 3 }
            }
        """)
        default = self.lint(path)
        self.findings(default, "W1102")
        self.findings(default, "W1103")
        agent = self.lint(path, "--preset=agent")
        self.findings(agent, "W1102", "hides_number", "hides_text")
        wildcard, = self.findings(agent, "W1103", "masks")
        self.assertIn("Timeout, Invalid", wildcard["message"])
        self.assertFalse(wildcard["denied"])

    def test_eager_fallback_fix_requires_a_terminating_single_use_call(self):
        path = self.source("""
            @pure
            fn expensive() -> i64 { return 42 }
            @pure
            fn recursive() -> i64 { return recursive() }
            pub fn eager(value: Option[i64]) -> i64 {
                let fallback = expensive()
                return value ?? fallback
            }
            pub fn lazy(value: Option[i64]) -> i64 {
                return value ?? expensive()
            }
            pub fn shared(value: Option[i64]) -> i64 {
                let fallback = expensive()
                let result = value ?? fallback
                return result + fallback
            }
            pub fn diverging(value: Option[i64]) -> i64 {
                let fallback = recursive()
                return value ?? fallback
            }
        """)
        report = self.lint(path, "--ai-hints")
        findings = self.findings(report, "W1104", "eager", "shared", "diverging")
        self.assertEqual([item["symbol"] for item in findings if item["fixable"]], ["eager"])
        self.assertGreater(self.lint(path, "--ai-hints", "--fix")["applied_fixes"], 0)
        self.assertIn("return value ?? expensive()", path.read_text().split("pub fn lazy")[0])
        self.assertIn("let fallback = recursive()", path.read_text())
        self.findings(self.lint(path, "--ai-hints"), "W1104", "shared", "diverging")

    def test_eager_fallback_fix_rejects_aspect_wrappers(self):
        path = self.source("""
            fn hook() {}
            @pure
            comptime fn factory() -> ComptimeClosure { return static_closure(hook) }
            @aspect(factory())
            @pure
            fn decorated() -> i64 { return 42 }
            @pure
            fn plain() -> i64 { return 42 }
            pub fn wrapped(value: Option[i64]) -> i64 {
                let fallback = decorated()
                return value ?? fallback
            }
            pub fn unwrapped(value: Option[i64]) -> i64 {
                let fallback = plain()
                return value ?? fallback
            }
        """)
        findings = self.findings(self.lint(path, "--ai-hints"), "W1104", "wrapped", "unwrapped")
        self.assertEqual([item["symbol"] for item in findings if item["fixable"]], ["unwrapped"])
        self.lint(path, "--ai-hints", "--fix")
        self.assertIn("let fallback = decorated()", path.read_text())
        self.assertIn("return value ?? plain()", path.read_text())

    def test_placeholder_assert_uses_the_resolved_builtin(self):
        path = self.source("""
            fn assert(value: bool) -> bool { return value }
            pub fn shadowed() -> bool { return assert(true) }
        """)
        self.findings(self.lint(path, "--preset=agent"), "W1105")
        path.write_text(path.read_text() + """
pub fn placeholder() { builtin.assert(true) }
@test("assertion")
fn assertion_test() { builtin.assert(true) }
""")
        report = json.loads(self.invoke(path, "--preset=agent", status=1))
        placeholder, = self.findings(report, "W1105", "placeholder")
        self.assertTrue(placeholder["denied"])

    def test_blocking_foreign_call_requires_a_suspending_caller(self):
        path = self.source("""
            import std.bytes.bytesize.{ByteSize}
            import std.fs.{OsFs}

            extern "C" fn sleep(seconds: u32) -> u32

            @io
            pub fn blocking() -> i64 {
                let _status = unsafe { sleep(builtin.lossy_to[u32](1)) }
                return select { tick_ns(1) => 1, canceled => 2 }
            }
            @io
            pub fn synchronous() -> u32 {
                return unsafe { sleep(builtin.lossy_to[u32](1)) }
            }
            @io
            pub fn nonblocking() -> i64 {
                return select { tick_ns(1) => 1, canceled => 2 }
            }
            @io
            pub fn reads_file(fs: OsFs) -> i64 {
                let text = fs.read_to_string("input", ByteSize.b(1024)) catch { "" }
                let result = select { tick_ns(1) => 1, canceled => 2 }
                return text.len() + result
            }
        """)
        self.findings(self.lint(path, "--ai-hints"), "W1106", "blocking", "reads_file")

    def test_float_bitcasts_overflow_and_always_some_fallback(self):
        path = self.source("""
            pub fn float_bits(value: f32) -> u32 {
                return builtin.bitcast[u32](value)
            }
            pub fn overflow() -> i8 {
                return builtin.lossy_to[i8](300)
            }
            pub fn negative() -> u8 { return builtin.lossy_to[u8](-1) }
            pub fn negated() -> u8 { return builtin.lossy_to[u8](-(1)) }
            pub fn signed_min() -> i8 { return builtin.lossy_to[i8](-128) }
            pub fn signed_underflow() -> i8 { return builtin.lossy_to[i8](-129) }
            pub fn known_some() -> i64 {
                let value = Some(7)
                return value ?? 0
            }
            pub fn dynamic(value: Option[i64]) -> i64 { return value ?? 0 }
            pub fn in_range() -> i8 { return builtin.lossy_to[i8](120) }
            pub fn numeric(value: f32) -> f64 { return builtin.to[f64](value) }
        """)
        report = self.lint(path, "--ai-hints")
        self.findings(report, "W1107",
                      "float_bits", "overflow", "negative", "negated", "signed_underflow")
        self.findings(report, "W1108", "known_some")

    def test_loop_allocation_checks_pir_escape_and_managed_scope(self):
        path = self.source("""
            import std.mem.{ByteSize, ArenaMgr}
            struct Node { id: i64 }

            pub fn unmanaged() -> i64 {
                let mut total = 0
                for i in 0..2 {
                    let item = new Node { id: i }
                    total += item.id
                }
                return total
            }
            pub fn projection() -> i64 {
                let mut total = 0
                for i in 0..2 {
                    total += (new Node { id: i }).id
                }
                return total
            }
            pub fn slices() -> i64 {
                let mut total = 0
                for i in 0..2 {
                    let items = [i, i + 1]
                    total += items[0]
                }
                return total
            }
            pub fn empty_and_fixed() -> i64 {
                let mut total = 0
                for i in 0..2 {
                    let empty = []
                    let fixed: [2]i64 = [i, i + 1]
                    total += empty.len() + fixed[0]
                }
                return total
            }
            @io
            pub fn managed() -> i64 {
                let arena = ArenaMgr.create(ByteSize.b(4096))
                defer arena.destroy()
                let mut total = 0
                with (mem: arena) {
                    for i in 0..2 {
                        let item = new Node { id: i }
                        let items = [i, i + 1]
                        total += item.id + items[0]
                    }
                }
                return total
            }
        """)
        self.findings(self.lint(path), "W1201", "unmanaged", "slices")

    def test_strict_ai_loop_advice_and_lexical_arena_scope(self):
        path = self.source("""
            import std.mem.{ArenaMgr, ByteSize}
            import std.collections.{Vec}
            struct Node { id: i64 }

            @io
            pub fn mixed() -> i64 {
                let mut total = 0
                let arena = ArenaMgr.create(ByteSize.b(4096))
                defer arena.destroy()
                for i in 0..2 { let before = new Node { id: i }; total += before.id }
                with (mem: arena) {
                    for i in 0..2 { let managed = new Node { id: i }; total += managed.id }
                }
                for i in 0..2 { let after = new Node { id: i }; total += after.id }
                return total
            }

            @io
            pub fn reused() -> i64 {
                let mut buffer = Vec[i64].with_capacity(2)
                defer buffer.drop()
                let mut total = 0
                for i in 0..2 {
                    buffer.clear()
                    buffer.push(i)
                    let scratch = ArenaMgr.create(ByteSize.b(4096))
                    defer scratch.destroy()
                    with (mem: scratch) {
                        let item = new Node { id: buffer.len() }
                        total += item.id
                    }
                }
                return total
            }
        """)
        report = json.loads(self.invoke(path, "--strict-ai", "--preset=agent", status=1))
        self.assertEqual(report["errors"], [])
        warnings = self.findings(report, "W1201", "mixed", "mixed")
        self.assertEqual([w["line"] for w in warnings], [10, 14])
        for warning in warnings:
            for field in ("message", "ai_hint", "suggested_annotation"):
                self.assertIn(".clear()", warning[field])
                self.assertNotIn("with (mem:", warning[field])
        accumulated, = self.findings(report, "W1211", "mixed")
        self.assertEqual(accumulated["line"], 12)
        self.assertTrue(accumulated["denied"])

    def test_large_copy_uses_exact_layout_and_honors_explicit_budget(self):
        # The copy budget annotation is available in bundled sources.
        sdk = self.work / "sdk"
        (sdk / "bin").mkdir(parents=True)
        (sdk / "std").mkdir()
        (sdk / "core").mkdir()
        compiler = sdk / "bin" / COMPILER.name
        shutil.copy2(COMPILER, compiler)
        fixture = self.source("""
            struct CacheLine { words: [8]i64 }
            struct Below { words: [7]i64 }
            fn boundary(value: CacheLine) -> i64 { return value.words[0] }
            fn reference(value: ref CacheLine) -> i64 { return value.words[0] }
            fn small(value: Below) -> i64 { return value.words[0] }
            @max_copy_bytes(64)
            fn budgeted(value: CacheLine) -> i64 { return value.words[0] }
            @max_copy_bytes(32)
            fn over_budget(value: CacheLine) -> i64 { return value.words[0] }
            @max_copy_bytes(32)
            fn smaller_budget(value: Below) -> i64 { return value.words[0] }
        """)
        path = fixture.rename(sdk / "core" / fixture.name)
        env = dict(os.environ, KEEL_INSTALLED_ROOT=str(ROOT))
        for options in ((), ("--perf-hints",)):
            report = json.loads(self.invoke(path, *options, compiler=compiler, env=env))
            self.assertEqual(report["errors"], [])
            copies = self.findings(report, "W1207", "boundary", "over_budget", "smaller_budget")
            self.assertCountEqual([item["message"].split(" copies ")[1].split(" by value")[0] for item in copies],
                                  ["64 bytes", "64 bytes", "56 bytes"])

        bundled = sdk / "std" / fixture.name
        bundled.write_text("package std.copy_policy\n\n" + path.read_text() + textwrap.dedent("""
            @no_alloc
            fn no_heap(value: CacheLine) -> i64 { return value.words[0] }
            @hot
            fn hot(value: CacheLine) -> i64 { return value.words[0] }
        """))
        report = json.loads(self.invoke(bundled, compiler=compiler, env=env))
        self.assertEqual(report["errors"], [])
        self.findings(report, "W1207", "hot", "over_budget", "smaller_budget")

    def test_quadratic_string_concat_requires_a_loop_carried_accumulator(self):
        path = self.source("""
            pub fn quadratic(piece: String) -> String {
                let mut text = ""
                for _index in 0..4 { text = text + piece }
                return text
            }
            pub fn outside(piece: String) -> String {
                let mut text = ""
                text = text + piece
                return text
            }
            pub fn independent(piece: String) -> String {
                let mut text = ""
                for _index in 0..4 { text = piece + "!" }
                return text
            }
            pub fn reset_before() -> String {
                let mut text = ""
                for _index in 0..4 {
                    text = ""
                    text += "x"
                }
                return text
            }
            pub fn reset_on_back_edge() -> String {
                let mut text = ""
                for index in 0..4 {
                    text += "x"
                    if index == 3 { break }
                    text = ""
                }
                return text
            }
            pub fn no_back_edge(flag: bool) -> String {
                let mut text = ""
                while flag {
                    text += "x"
                    break
                }
                return text
            }
            pub fn conditional_reset(reset: bool) -> String {
                let mut text = ""
                for _index in 0..4 {
                    if reset { text = "" }
                    text += "x"
                }
                return text
            }
        """)
        findings = self.findings(self.lint(path), "W1213", "quadratic", "conditional_reset")
        self.assertTrue(all("Buf" in item["message"] for item in findings))

    def test_agent_pages_stay_within_byte_budget_for_phase_two_findings(self):
        path = self.source("".join(
            f"pub fn duplicate_{i:02}(cond: bool) -> i64 {{ return if cond {{ 1 }} else {{ 1 }} }}\n"
            for i in range(32)
        ))
        findings = []
        for page in range(1, 25):
            output = self.invoke(path, "--preset=agent", f"--diagnostic-page={page}", format="agent")
            self.assertLessEqual(len(output.encode("utf-8")), 1024)
            report = json.loads(output)
            self.assertEqual(report["page"], page)
            findings.extend(item for item in report["warnings"] if item["code"] == "W1006")
            if not report["more"]:
                break
        else:
            self.fail("Phase 2 diagnostics did not finish paging")
        self.assertEqual(len({item["id"] for item in findings}), 32)

    def test_agent_preset_stays_quiet_on_std(self):
        standard = ROOT / "std"
        report = json.loads(self.invoke(standard, "--preset=agent", status=1, timeout=900))
        # Directory discovery includes these API reference examples.
        references = {
            "collections/btree/btree_contract.kova", "collections/lru/lru_contract.kova",
            "iter/generic/iterator_contract.kova", "sync/rwlock/rwlock_reference.kova",
            "unicode/text/text_reference.kova",
        }
        failed = {Path(item["file"]).relative_to(standard).as_posix() for item in report["errors"]}
        self.assertLessEqual(failed, references)
        targets = [path for path in standard.rglob("*.kova") if path.name != "mod.kova"]
        self.assertEqual(report["checked"], len(targets))
        phase_two = [item for item in report["warnings"] if item["code"] in PHASE_TWO]
        self.assertFalse([item["code"] for item in phase_two if item["denied"]])
        self.assertLessEqual(len(phase_two), report["checked"] // 10,
                             Counter(item["code"] for item in phase_two))
