"""End-to-end regression tests for the Phase 1 progressive lint driver."""

import json
import os
from pathlib import Path
import subprocess
import textwrap
import unittest

from test_print_link_args_and_perf_hints import CliTest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


class ProgressiveLintTests(CliTest):
    def invoke(self, *args, status=0):
        proc = subprocess.run(
            [COMPILER, *args], cwd=self.work, capture_output=True, text=True, timeout=180,
        )
        output = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-80:])
        self.assertEqual(proc.returncode, status, output)
        return proc.stdout

    def source(self, name, source):
        return self.write(name, textwrap.dedent(source).lstrip())

    def lint(self, *args, status=0):
        return json.loads(self.invoke("lint", "--format=json", *args, status=status))

    def warnings(self, *args, status=0, code=None):
        warnings = self.lint(*args, status=status)["warnings"]
        return [item for item in warnings if code is None or item["code"] == code]

    def git(self, *args):
        return self.run_command(["git", *args], cwd=self.work)

    def test_unbounded_arena_budget(self):
        for constructor, annotation, expected in (
            ("default()", "", ["W0117"]),
            ("new(ByteSize.b(4096))", "", []),
            ("default()", '@allow(W0117, reason: "short-lived scratch process")', []),
        ):
            with self.subTest(constructor=constructor, annotation=annotation):
                imports = "ArenaMgr, ByteSize" if "ByteSize" in constructor else "ArenaMgr"
                path = self.source("arena.kova", f"""
                    import std.mem.{{{imports}}}
                    {annotation}
                    fn main() {{
                        let arena = ArenaMgr.{constructor}
                        defer arena.destroy()
                    }}
                """)
                report = self.lint(path, "--no-baseline")
                self.assertEqual(report["errors"], [])
                self.assertEqual([w["code"] for w in report["warnings"]], expected, report)
                if expected:
                    self.assertIn("ArenaMgr.new(ByteSize.b(", report["warnings"][0]["message"])

    def test_agent_unbounded_bytesize_literals(self):
        for unit, literal, unbounded in (
            ("b", "18446744073709551615", True),
            ("b", "0x7fff_ffff_ffff_ffff", True),
            ("b", "9_223_372_036_854_775_807", True),
            ("b", "9223372036854775806", False),
            ("b", "0O777777777777777777776", False),
            ("b", "0b" + "1" * 62 + "0", False),
            ("kib", "9007199254740992", True),
            ("mib", "8796093022208", True),
            ("gib", "8589934592", True),
            ("tib", "8388608", True),
            ("kb", "9223372036854776", True),
            ("mb", "9223372036855", True),
            ("gb", "9223372037", True),
            ("tb", "9223373", True),
            ("gb", "18446744073709551615", False),
            ("gib", "18446744073709551615", False),
            ("tib", "16777215", True),
            ("tib", "16777216", False),
            ("tb", "18446744", True),
            ("tb", "18446745", False),
            ("gib", "8589934591", False),
        ):
            with self.subTest(unit=unit, literal=literal):
                size = f"ByteSize.{unit}({literal})"
                if unit != "b":
                    size += " ?? ByteSize.b(1)"
                path = self.source("budget.kova", f"""
                    import std.mem.{{ArenaMgr, ByteSize}}
                    fn main() {{
                        let arena = ArenaMgr.new({size})
                        defer arena.destroy()
                    }}
                """)
                report = self.lint(path, "--preset=agent", "--no-baseline",
                                   status=1 if unbounded else 0)
                self.assertEqual(report["errors"], [])
                items = [item for item in report["warnings"] if item["code"] == "W1210"]
                self.assertEqual(len(items), int(unbounded), items)

    def test_formatter_sorts_imports_and_diff_is_read_only(self):
        path = self.source("fmt.kova", """
            import zoo
            import alpha
            import zoo
            fn main(){}
        """)
        before = path.read_bytes()
        inode = path.stat().st_ino
        diff = self.invoke("fmt", "--diff", path)
        self.assertIn("-import zoo\n", diff)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_ino, inode)
        self.invoke("fmt", "--diff", "--check", path, status=1)
        self.assertEqual(path.read_bytes(), before)
        self.invoke("fmt", path)
        formatted = path.read_text()
        self.assertLess(formatted.index("import alpha"), formatted.index("import zoo"))
        self.assertEqual(formatted.count("import zoo"), 1)
        self.assertEqual(self.invoke("fmt", "--diff", path), "")

    def test_fixes_respect_inline_and_baseline_and_skip_resource_and_concat(self):
        path = self.source("fixes.kova", """
            struct Resource { id: i64 }
            impl Resource { fn destroy(self) -> void {} }

            @allow(unused_variable, reason: "intentional debug value")
            fn acknowledged() -> void { let preserved = 4 }

            pub fn exercise(text: String) -> String {
                acknowledged()
                let saved = 3
                let mut normal = 2
                let resource = Resource { id: 1 }
                let _resource = Resource { id: 2 }
                return text + ""
            }
        """)
        baseline = self.work / "chosen baseline.json"
        args = (path, f"--baseline={baseline}", "--show-acked")
        warnings = self.warnings(*args)
        unused = {item["message"].split("`")[1]: item for item in warnings if item["code"] == "W0102"}
        self.assertEqual(unused["preserved"]["ack_status"], "acked_inline")
        self.assertFalse(unused["resource"]["fixable"])
        self.assertTrue(unused["normal"]["fixable"])
        unclosed = [item["message"] for item in warnings if item["code"] == "W0108"]
        self.assertTrue(any("`_resource`" in item for item in unclosed), unclosed)
        concat, = [item for item in warnings if item["code"] == "W0107"]
        self.assertFalse(concat["fixable"])
        ack = unused["saved"]["ack_argv"]
        self.assertEqual(ack[:2], ["kova", "lint"])
        self.assertIn(f"--baseline={baseline}", ack)
        self.invoke(*[arg if arg != "<why this is safe>" else "used during debugging" for arg in ack[1:]])
        result = self.lint(*args, "--fix")
        self.assertGreater(result["applied_fixes"], 0)
        source = path.read_text()
        self.assertIn("let preserved = 4", source)
        self.assertIn("let saved = 3", source)
        self.assertIn("let _normal = 2", source)
        self.assertIn("let resource = Resource", source)
        self.assertIn('text + ""', source)

    def test_agent_profile_is_rejected(self):
        path = self.source("agent_profile.kova", "fn main() -> i64 { return 0 }")
        proc = subprocess.run(
            [COMPILER, "lint", "--format=agent", "--diagnostic-page=2", "--ai-hints",
             "--profile", "profile.json", path],
            cwd=self.work, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--profile cannot be combined with --format=agent", proc.stderr)

    def test_unused_fix_does_not_shadow_existing_name(self):
        path = self.source("shadow.kova", """
            fn main() -> i64 {
                let _count = 1
                let count = 2
                return _count
            }
        """)
        warning, = self.warnings(path, "--no-baseline", code="W0102")
        self.assertFalse(warning["fixable"])
        self.lint(path, "--no-baseline", "--fix")
        self.assertIn("let count = 2", path.read_text())
        self.invoke("run", path, status=1)

    def test_import_fix_preserves_trailing_comment(self):
        self.source("support.kova", "package support\npub fn value() -> i64 { return 42 }")
        path = self.source("consumer.kova", """
            import support // keep this explanation
            fn main() -> i64 { return 0 }
        """)
        warnings = self.warnings(path, "--no-baseline", code="W0101")
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0]["fixable"])
        self.assertGreater(self.lint(path, "--no-baseline", "--fix")["applied_fixes"], 0)
        self.assertIn("// keep this explanation\n", path.read_text())
        self.assertNotIn("import support", path.read_text())

    def test_snapshot_contains_policy_promotions_and_expect_remains_distinct(self):
        path = self.source("policy.kova", """
            @deny(unfulfilled_expect)
            package policy
            @expect(must_use, reason: "exercise unfulfilled expectations")
            fn main() -> i64 { return 0 }
        """)
        card = json.loads(self.invoke("explain", "E0809"))
        self.assertIn("Preview", card["invariant"])
        self.assertIn("@deny", card["invariant"])
        self.assertIn("experimental", card["wrong"])
        self.assertIn("fix the lint", card["right"])
        raw = self.invoke("check", "--emit-sema-json", path, status=1)
        diagnostics = json.loads(raw)["diagnostics"]
        self.assertTrue(any(d["code"] == "E0809" and "unfulfilled" in d["message"] for d in diagnostics))
        report = self.lint(path, "--no-baseline", status=1)
        self.assertIn("E0809", {d["code"] for d in report["errors"]})
        self.assertNotIn("W0112", {d["code"] for d in report["warnings"]})

        path.write_text('@allow(W1001)\nfn main() -> i64 { return 0 }\n')
        report = self.lint(path, "--no-baseline", status=1)
        self.assertIn("E0805", {d["code"] for d in report["errors"]})

    def test_progressive_expect_and_deny(self):
        body = """fn result() -> Result[void, i64] {{ return Err(1) }}
{annotation}
fn main() -> i64 {{
    result() catch {{}}
    return 0
}}
"""
        path = self.source("progressive_policy.kova", body.format(annotation='@expect(W1001, reason: "intentional")'))
        report = self.lint(path, "--no-baseline")
        self.assertFalse(any("unfulfilled" in d["message"] for d in report["warnings"]))
        self.assertNotIn("W1001", {d["code"] for d in report["warnings"]})
        path.write_text(body.format(annotation="@deny(W1001)"))
        report = self.lint(path, "--no-baseline", status=1)
        self.assertIn("E0809", {d["code"] for d in report["errors"]})

    def test_denied_perf_hint_is_reported(self):
        path = self.source("perf_policy.kova", """
            struct Huge { words: [20]i64 }
            @hot
            @deny(W_PERF_LARGE_PARAM)
            pub fn consume(value: Huge) -> i64 { return value.words[0] }
        """)
        report = self.lint(path, "--no-baseline", "--perf-hints", status=1)
        self.assertIn("E0809", {item["code"] for item in report["errors"]})

    def test_agent_strict_perf_hint_has_error_severity(self):
        path = self.source("perf.kova", """
            struct Huge { words: [20]i64 }
            @hot
            pub fn consume(value: Huge) -> i64 { return value.words[0] }
        """)
        args = ("lint", path, "--no-baseline", "--format=agent", "--perf-hints")
        for flags, status in [((), 0), (("--preset=strict",), 1)]:
            with self.subTest(flags=flags):
                *items, summary = map(json.loads, self.invoke(*args, *flags, status=status).splitlines())
                self.assertEqual(summary["success"], status == 0)
                findings = [item for item in items if item["code"] == "KOV-PERF-001"]
                self.assertTrue(findings)
                for item in findings:
                    self.assertTrue(item["ai_hint"])
                    self.assertEqual(item.get("sev"), None if status else "warn")

    def test_check_policy_warning_identities(self):
        self.source("ticket.kova", """
            @must_use("keep the ticket")
            fn ticket() -> i64 { return 1 }
            pub fn exercise() { ticket() }
        """)
        target, = json.loads(self.invoke("check", "--format=json", "."))["targets"]
        warning, = target["lints"]
        self.assertEqual((warning["rule"], warning["code"]), ("must_use", "W0109"))
        self.assertIn("unused value produced by `ticket`", warning["message"])

    def test_must_use_struct_and_named_underscore_result(self):
        path = self.source("must_use.kova", """
            @must_use("keep the ticket")
            struct Ticket { id: i64 }

            fn ticket() -> Ticket { return Ticket { id: 1 } }

            fn reply() -> Result[i64, i64] { return Ok(1) }

            pub fn exercise() -> void {
                ticket()
                let _reply = reply()
                discard_reply(_reply)
            }

            fn discard_reply(reply: Result[i64, i64]) -> void {
                match reply { Ok(_) => {}, Err(_) => {} }
            }
        """)
        items = self.warnings(path, "--no-baseline", "--preset=agent", status=1, code="W0109")
        finding, = items
        self.assertIn("`ticket`", finding["message"])
        self.assertTrue(finding["denied"])

    def test_multiline_return_and_unreachable_statement(self):
        path = self.source("flow.kova", """
            pub fn sum(value: i64) -> i64 {
                return (
                    value +
                    2
                )
            }
            pub fn stops() -> void {
                return
                println("unreachable")
            }
        """)
        warnings = self.warnings(path, "--preset=agent", "--no-baseline", status=1, code="W0105")
        self.assertEqual([warning["symbol"] for warning in warnings], ["stops"])

    def test_baseline_v2_is_format_stable_and_one_to_one(self):
        path = self.source("fingerprint.kova", """
            pub fn example(s:String)->String {
                let left = s+""
                let right = s+""
                return left + right
            }
        """)
        entries = self.warnings(path, code="W0107")
        self.assertEqual(len(entries), 2)
        self.assertNotEqual(entries[0]["finding_id"], entries[1]["finding_id"])
        self.lint(path, f'--ack={entries[0]["finding_id"]}', "--reason=arena evacuation")
        ledger = json.loads((self.work / "kova.baseline.json").read_text())
        self.assertEqual(ledger["schema_version"], 2)
        entry, = ledger["entries"]
        self.assertEqual(entry["rel_file"], path.name)
        self.assertEqual(entry["symbol"], "example")
        self.assertTrue(entry["ast_subject_key"])
        self.assertEqual(entry["ordinal"], 0)
        self.invoke("fmt", path)
        findings = self.warnings(path, "--show-acked", code="W0107")
        self.assertEqual([item["finding_id"] for item in findings], [item["finding_id"] for item in entries])
        self.assertEqual([item["ack_status"] for item in findings], ["acked_baseline", "unacked"])

    def test_split_baseline_requires_review_even_for_matching_ids(self):
        path = self.source("split.kova", "pub fn f() -> i64 { let unused = 1; return 2 }")
        finding, = self.warnings(path, code="W0102")
        rules = ["W1107", "E0810", "E0712", "E1906", "E0815", "suspicious_float_bitcast_or_const_overflow"]
        ledger = self.write("kova.baseline.json", json.dumps({
            "schema_version": 2,
            "entries": [{"id": finding["finding_id"] if i == 0 else str(i),
                         "rule": rule, "rel_file": path.name, "status": "confirmed_ok"}
                        for i, rule in enumerate(rules)],
        }))
        report = self.lint(path, "--update-baseline", "--show-acked")
        self.assertEqual(report["warnings"][0]["ack_status"], "unacked")
        entries = json.loads(ledger.read_text())["entries"]
        self.assertCountEqual([entry["rule"] for entry in entries], rules)
        self.assertTrue(all(entry["status"] == "needs_review" for entry in entries))

    @staticmethod
    def legacy_id(material):
        digest = 1469598103934665603
        for byte in material.encode():
            digest = ((digest ^ byte) * 1099511628211) & ((1 << 48) - 1)
        return f"{digest:012x}"

    def test_id_only_split_baseline_requires_explicit_confirmation(self):
        path = self.source("split.kova", """
            @pure
            @no_alloc
            pub fn overflow() -> i8 { return builtin.lossy_to[i8](300) }
            @pure
            @no_alloc
            pub fn fallback() -> i64 {
                let value = Some(7)
                return value ?? 0
            }
        """)
        args = (path, "--ai-hints", "--show-acked")
        findings = self.warnings(*args)
        self.assertCountEqual([f["code"] for f in findings], ["W1107", "W1108"])
        current = next(f["finding_id"] for f in findings if f["code"] == "W1107")
        legacy = self.legacy_id("split.kova|unreachable_some_fallback|fallback|return value ?? 0")
        ledger = self.write("kova.baseline.json", json.dumps({
            "schema_version": 1, "entries": [{"id": current}, {"id": legacy}],
        }))
        warnings = self.warnings(*args, "--update-baseline", "--deny-warnings", status=1)
        self.assertEqual([f["ack_status"] for f in warnings], ["unacked"] * 2)
        entries = json.loads(ledger.read_text())["entries"]
        self.assertEqual([e["status"] for e in entries], ["needs_review"] * 2)
        self.invoke("lint", *args, "--ack-all", status=2)
        self.lint(*args, "--ack-all", "--reason=reviewed both rules")
        self.assertEqual([f["ack_status"] for f in self.warnings(*args)], ["acked_baseline"] * 2)

    def test_reads_legacy_baseline_and_prunes_only_active_clean_files(self):
        path = self.source("coverage.kova", """
            pub fn sample() -> void {
                let obsolete = 1
            }
        """)
        material = 'coverage.kova|unused_variables|sample|let obsolete = 1'
        legacy = self.write("keel.baseline.json", json.dumps({
            "schema_version": 1,
            "entries": [{
                "id": self.legacy_id(material), "rule": "unused_variables", "file": path.name,
                "symbol": "sample", "reason": "legacy review",
            }, {
                "id": "inactive", "rule": "production_placeholder", "file": path.name,
                "symbol": "sample", "reason": "leave inactive rules alone",
            }],
        }))
        self.assertEqual(self.warnings(path, "--show-acked", code="W0102")[0]["ack_reason"], "legacy review")
        path.write_text("pub fn sample() -> i64 { return missing_name }\n")
        self.lint(path, "--update-baseline", status=1)
        baseline = self.work / "kova.baseline.json"
        self.assertEqual(len(json.loads(baseline.read_text())["entries"]), 2)
        path.write_text("pub fn sample() -> void {}\n")
        self.lint(path, "--update-baseline")
        self.assertEqual([entry["id"] for entry in json.loads(baseline.read_text())["entries"]], ["inactive"])
        self.assertTrue(legacy.exists())

    def test_manifest_package_units_presets_and_git_selection(self):
        self.write("mod.kova", '''
            Mod {
                name: "lint_demo",
                lint: { preset: .agent, deny: ["unused_mut"], warn: ["W1105"], allow: ["W0102"] }
            }
        ''')
        main = self.source("main.kova", """
            package lint_demo
            pub fn exercise() -> i64 {
                let unused = 5
                if true {}
                return helper()
            }
        """)
        helper = self.source("helper.kova", """
            package lint_demo
            fn helper() -> i64 {
                let mut result = 3
                return result
            }
        """)
        report = self.lint(main, helper, "--no-baseline", status=1)
        self.assertEqual(report["errors"], [])
        self.assertNotIn("W0102", {item["code"] for item in report["warnings"]})
        self.assertTrue(any(item["code"] == "W0103" and item["denied"] for item in report["warnings"]))
        self.assertTrue(any(item["code"] == "W1105" and not item["denied"] for item in report["warnings"]))
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Lint test", "-c", "user.email=lint@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "baseline")
        revision = self.git("rev-parse", "HEAD").strip()
        self.assertEqual(self.lint("--changed", "--no-baseline")["checked"], 0)
        main.write_text(main.read_text() + "\n// working copy\n")
        self.git("add", main.name)
        self.assertEqual([target["path"] for target in self.lint("--changed")["targets"]], [str(main)])
        self.source("new name.kova", "fn main() -> i64 { return 0 }")
        self.assertEqual(self.lint(f"--since={revision}")["checked"], 2)
        self.assertEqual(self.lint(helper, "--changed")["checked"], 0)
        self.invoke("lint", "--since=nonexistent-lint-test-rev", status=2)

    def test_default_catch_and_arena_warnings_and_scoped_allow(self):
        path = self.source("defaults.kova", """
            import std.mem.{ArenaMgr, ByteSize}

            fn fallible() -> Result[void, i64] { return Err(1) }

            @io
            @allow(W1210, reason: "Scratch lives for one compiler phase")
            pub fn phase() {
                let scratch = ArenaMgr.create(ByteSize.b(9223372036854775807))
                defer scratch.destroy()
                fallible() catch {}
            }

            @io
            pub fn unbounded() {
                let arena = ArenaMgr.create(ByteSize.b(9223372036854775807))
                defer arena.destroy()
            }

            @io
            pub fn unreleased() -> i64 {
                let arena = ArenaMgr.create(ByteSize.b(4096))
                return arena.used()
            }
        """)
        report = self.lint(path)
        self.assertEqual(report["errors"], [])
        self.assertEqual([(w["code"], w["line"], w["denied"]) for w in report["warnings"]],
                         [("W1001", 10, False), ("W1210", 15, False), ("W0108", 21, False)])

    def test_agent_denies_unbounded_arena_constructors(self):
        path = self.source("arenas.kova", """
            import std.mem.{ArenaMgr, ByteSize}

            @io
            pub fn budgets() {
                let bounded = ArenaMgr.new(ByteSize.b(4096))
                defer bounded.destroy()
                let public_arena = ArenaMgr.new(ByteSize.b(9_223_372_036_854_775_807))
                defer public_arena.destroy()
                let legacy = ArenaMgr.create(ByteSize.b(9223372036854775807))
                defer legacy.destroy()
                if let Some(arena) = ArenaMgr.try_create(ByteSize.b(9223372036854775807)) {
                    arena.destroy()
                }
                let hex_max = ArenaMgr.new(ByteSize.b(0x7FFFFFFFFFFFFFFF))
                defer hex_max.destroy()
                let grouped = ArenaMgr.new(ByteSize.b(9223372036_854775807))
                defer grouped.destroy()
                let octal = ArenaMgr.new(ByteSize.b(0o777777777777777777777))
                defer octal.destroy()
                let binary = ArenaMgr.new(ByteSize.b(0B1111111_11111111_11111111_11111111_11111111_11111111_11111111_11111111))
                defer binary.destroy()
                let hex_bounded = ArenaMgr.new(ByteSize.b(0X7fff_ffff_ffff_fffe))
                defer hex_bounded.destroy()
                let decimal_bounded = ArenaMgr.new(ByteSize.b(9223372036854775806))
                defer decimal_bounded.destroy()
                let named = ArenaMgr.unbounded()
                defer named.destroy()
                if let Some(checked) = ArenaMgr.try_unbounded() {
                    checked.destroy()
                }
                let shared_limit = ArenaMgr.unbounded_budget()
                let another = ArenaMgr.new(shared_limit)
                defer another.destroy()
                let _finite = ArenaMgr.scoped(ByteSize.b(4096), || -> i64 { return 1 })
                let _unbounded = ArenaMgr.scoped(ByteSize.b(9223372036854775807), || -> i64 { return 1 })
            }
        """)
        report = self.lint(path, "--preset=agent", "--no-baseline", status=1)
        self.assertEqual(report["errors"], [])
        warnings = [w for w in report["warnings"] if w["code"] == "W1210"]
        self.assertEqual([w["line"] for w in warnings], [7, 9, 11, 14, 16, 18, 20, 26, 28, 31, 35])
        self.assertTrue(all(w["denied"] for w in warnings))

    def test_agent_rules_and_safe_widening_fix(self):
        path = self.source("agent.kova", """
            import std.mem.{ByteSize, ArenaMgr}

            fn fallible() -> Result[void, i64] { return Err(1) }
            fn close() -> Result[void, i64] { return Err(1) }

            @io
            pub fn exercise(value: i32) -> i64 {
                close() catch {}
                defer { fallible() catch {} }
                fallible() catch {}
                let arena = ArenaMgr.create(ByteSize.b(9223372036854775807))
                defer arena.destroy()
                let mut text = ""
                with (mem: arena) {
                    for i in 0..2 { text = text + "" }
                }
                assert(true)
                if value == 0 { /* intentionally empty */ }
                if value == 1 {}
                let wide = builtin.lossy_to[i64](value)
                let narrow = builtin.lossy_to[i8](value)
                let bits = builtin.bitcast[u32](value)
                return wide + builtin.to[i64](narrow) + builtin.to[i64](bits) + text.len()
            }
        """)
        warnings = self.warnings(path, "--preset=agent", "--no-baseline", status=1)
        by_code = {code: [item for item in warnings if item["code"] == code]
                   for code in ("W1001", "W1101", "W1105", "W1210", "W1211")}
        self.assertEqual({key: len(items) for key, items in by_code.items()},
                         {"W1001": 1, "W1101": 1, "W1105": 2, "W1210": 1, "W1211": 1})
        self.assertFalse(by_code["W1101"][0]["denied"])
        self.assertTrue(all(item["denied"] for key, items in by_code.items() if key != "W1101" for item in items))
        self.assertFalse({"W1202", "W1208", "W1209"} & {item["code"] for item in warnings})
        self.lint(path, "--fix", "--preset=agent", "--no-baseline", status=1)
        text = path.read_text()
        self.assertIn("builtin.to[i64](value)", text)
        self.assertIn("builtin.lossy_to[i8](value)", text)
        self.assertIn("builtin.bitcast[u32](value)", text)

    def test_serial_suspension_reuses_typed_dependency_analysis(self):
        path = self.source("serial.kova", """
            import std.sync.{Channel, SyncErr}

            @io
            pub fn independent_reads() -> Result[i64, SyncErr] {
                let left = Channel.create(1)
                let right = Channel.create(1)
                defer left.destroy()
                defer right.destroy()
                let a = left.recv()?
                let b = right.recv()?
                return Ok(a + b)
            }
        """)
        items = self.warnings(path, "--preset=agent", "--no-baseline", code="W1212")
        self.assertTrue(any(item["symbol"] == "independent_reads" for item in items))
        self.assertTrue(all(not item["denied"] for item in items))

    def test_agent_separates_compile_errors_and_lint_warnings(self):
        broken = self.source("broken.kova", "fn broken() -> i64 { return missing }\n")
        valid = self.source("valid.kova", "fn main() -> i64 { let unused = 1; return 0 }\n")
        output = self.invoke("lint", "--format=agent", "--no-baseline", broken, valid, status=1)
        *items, summary = map(json.loads, output.splitlines())
        self.assertLessEqual(len(output.encode()), 1024)
        self.assertEqual(summary["schema"], "kova.agent/1")
        self.assertTrue(summary["complete"])
        self.assertFalse(summary["success"])
        self.assertFalse(summary["clean"])
        self.assertEqual(summary["total_errors"], 1)
        errors = [item for item in items if item.get("sev") != "warn"]
        warnings = [item for item in items if item.get("sev") == "warn"]
        self.assertEqual([item["code"] for item in errors], ["E0201"])
        self.assertIn("W0102", [item["code"] for item in warnings])
        self.assertEqual(summary["warning_count"], len(warnings))
        self.assertTrue(all(item["id"] for item in warnings))

    def test_agent_output_is_paged_by_bytes(self):
        path = self.source("many.kova", "fn main() -> i64 {\n" + "".join(
            f"    let unused_{i:02} = {i}\n" for i in range(32)) + "    return 0\n}\n")
        page = 1
        findings = []
        while True:
            output = self.invoke("lint", "--format=agent", f"--diagnostic-page={page}", path, "--no-baseline")
            self.assertLessEqual(len(output.encode()), 1024)
            *items, summary = map(json.loads, output.splitlines())
            self.assertEqual(summary["total_errors"], 0)
            self.assertEqual(summary["warning_count"], 32)
            self.assertTrue(summary["success"])
            self.assertFalse(summary["clean"])
            self.assertTrue(all(d["sev"] == "warn" for d in items))
            findings.extend(items)
            if summary["complete"]:
                break
            self.assertEqual(summary["next_page"], page + 1)
            page += 1
            self.assertLess(page, 40)
        self.assertEqual(len([item for item in findings if item["code"] == "W0102"]), 32)
        self.assertEqual(len({item["id"] for item in findings}), len(findings))
        self.assertGreater(page, 1)

    def test_tar_reader_does_not_swallow_path_build_errors(self):
        path = ROOT / "std/compress/tar.kova"
        source = path.read_text()
        start = source.index("let name_b = tar_extract_header_bytes")
        end = source.index("safe_path = validate_path_buffer(mut full_b, is_dir)?", start)
        path_construction = source[start:end]
        writes = [
            line.strip() for line in path_construction.splitlines()
            if "buf_append_range(" in line or "buf_push_i64(" in line
        ]
        self.assertEqual(len(writes), 3)
        self.assertEqual(sum(line.startswith("buf_append_range(") for line in writes), 2)
        for line in writes:
            self.assertTrue(line.endswith(")?"), line)
        self.assertEqual(path_construction.count("defer "), 3)


if __name__ == "__main__":
    unittest.main()
