"""Regression tests for lint template literals and single-line literal scanning."""

import json
import os
from pathlib import Path
import subprocess
import textwrap
import unittest

from test_print_link_args_and_perf_hints import CliTest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


class LintTemplateStringsTests(CliTest):
    def invoke(self, *args, status=0):
        proc = subprocess.run(
            [COMPILER, *args],
            cwd=self.work,
            capture_output=True,
            text=True,
            timeout=180,
        )
        output = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-80:])
        self.assertEqual(proc.returncode, status, output)
        return proc.stdout

    def source(self, name, content):
        return self.write(name, textwrap.dedent(content).lstrip("\n"))

    def lint(self, *args, status=0):
        return json.loads(self.invoke("lint", "--format=json", *args, status=status))

    def test_template_nested_quotes_and_braces_preserve_symbol_ranges(self):
        src = textwrap.dedent("""\
            // fn fake_line_comment() {
            /* fn fake_block_comment() { /* nested */ } */
            fn render(ok: bool, name: String) -> String {
                let a = f"status={if ok { "yes \\"ok\\" }" } else { f"no {name}" }} {{literal}}"
                let b = f"char={if ok { '}' } else { '\\'' }}"
                let c = "fn fake_string() { let fake_unused = 1 }"
                return a + b + c
            }

            fn after_template() -> i64 {
                let unused_after = 42
                return 0
            }
        """)
        path = self.write("template_ranges.kova", src)
        report = self.lint(path, "--no-baseline")
        self.assertEqual(report["errors"], [], report)

        w0102 = [w for w in report["warnings"] if w["code"] == "W0102"]
        self.assertEqual(len(w0102), 1, report)
        finding = w0102[0]
        self.assertEqual(finding["symbol"], "after_template", finding)
        self.assertEqual(finding["line"], 11, finding)

        symbols = {w["symbol"] for w in report["warnings"]}
        self.assertNotIn("fake_line_comment", symbols)
        self.assertNotIn("fake_block_comment", symbols)
        self.assertNotIn("fake_string", symbols)

    def test_template_preserves_following_inline_allow(self):
        path = self.source(
            "template_allow.kova",
            """
            fn render(ok: bool) -> String {
                return f"val={if ok { "a\\"}" } else { "b{" }}"
            }

            @allow(W0102, reason: "intentional placeholder after template")
            fn suppressed_after() -> i64 {
                let unused_kept = 7
                return 0
            }
            """,
        )
        acked = self.lint(path, "--no-baseline", "--show-acked")
        self.assertEqual(acked["errors"], [], acked)
        w0102 = [w for w in acked["warnings"] if w["code"] == "W0102"]
        self.assertEqual(len(w0102), 1, acked)
        self.assertEqual(w0102[0]["symbol"], "suppressed_after", w0102[0])
        self.assertEqual(w0102[0]["ack_status"], "acked_inline", w0102[0])
        self.assertEqual(w0102[0]["ack_reason"], "intentional placeholder after template", w0102[0])

        visible = self.lint(path, "--no-baseline")
        self.assertEqual(visible["errors"], [], visible)
        self.assertEqual([w for w in visible["warnings"] if w["code"] == "W0102"], [], visible)

    def test_baseline_finding_id_stable_across_unrelated_template_edits(self):
        baseline = self.work / "kova.baseline.json"
        path = self.source(
            "template_baseline.kova",
            """
            fn render(ok: bool, name: String) -> String {
                if ok { return f"plain {name}" }
                return f"other {name}"
            }

            fn target() -> i64 {
                let unused_val = 99
                return 0
            }
            """,
        )
        initial = self.lint(path, f"--baseline={baseline}", "--ack-all", "--reason=keep baseline", "--show-acked")
        self.assertEqual(initial["errors"], [], initial)
        w0102_initial = [w for w in initial["warnings"] if w["code"] == "W0102"]
        self.assertEqual(len(w0102_initial), 1, initial)
        self.assertEqual(w0102_initial[0]["symbol"], "target", w0102_initial[0])
        baseline_id = w0102_initial[0]["finding_id"]

        # Mutate the unrelated template body with nested quotes, escapes, braces, and nested f"...".
        self.source(
            "template_baseline.kova",
            """
            fn render(ok: bool, name: String) -> String {
                if ok { return f"status={if ok { "yes \\"ok\\" }" } else { f"no {name}" }} {{literal}}" }
                return f"char={if ok { '}' } else { '\\'' }}"
            }

            fn target() -> i64 {
                let unused_val = 99
                return 0
            }
            """,
        )
        updated = self.lint(path, f"--baseline={baseline}", "--show-acked")
        self.assertEqual(updated["errors"], [], updated)
        self.assertEqual(updated["stale_baseline_count"], 0, updated)
        w0102_updated = [w for w in updated["warnings"] if w["code"] == "W0102"]
        self.assertEqual(len(w0102_updated), 1, updated)
        self.assertEqual(w0102_updated[0]["symbol"], "target", w0102_updated[0])
        self.assertEqual(w0102_updated[0]["finding_id"], baseline_id, w0102_updated[0])
        self.assertEqual(w0102_updated[0]["ack_status"], "acked_baseline", w0102_updated[0])

    def test_unterminated_single_line_literals_stop_at_newline(self):
        cases = (
            ("unterminated_str_lf", '    let s = "unterminated\n'),
            ("unterminated_str_trailing_backslash", '    let s = "unterminated\\\n'),
            ("unterminated_char_lf", "    let c = 'x\n"),
            ("unterminated_char_crlf", "    let c = 'x\r\n"),
        )
        for name, broken_line in cases:
            with self.subTest(case=name):
                src = (
                    "fn broken() -> i64 {\n"
                    + broken_line
                    + "    return 0\n"
                    + "}\n"
                    + "\n"
                    + "@allow(W0102)\n"
                    + "fn visible_after() -> i64 {\n"
                    + "    return 0\n"
                    + "}\n"
                )
                path = self.work / f"{name}.kova"
                path.write_bytes(src.encode("utf-8"))
                report = self.lint(path, "--no-baseline", status=1)
                self.assertTrue(report["errors"], report)
                w1205 = [w for w in report["warnings"] if w["code"] == "W1205"]
                self.assertEqual(len(w1205), 1, report)
                finding = w1205[0]
                self.assertEqual(finding["line"], 6, finding)
                self.assertEqual(finding["col"], 1, finding)
                self.assertEqual(finding["offset"], src.encode("utf-8").index(b"@allow(W0102)"), finding)

    def test_utf8_byte_offsets_preserved_across_templates(self):
        src = textwrap.dedent("""\
            // 中文注释 😀
            fn greet(ok: bool) -> String {
                return f"中文 {if ok { "甲\\"}" } else { "乙" }}"
            }

            @allow(W0102)
            fn after_utf8() -> i64 {
                let unused_utf8 = 1
                return 0
            }
        """)
        path = self.write("utf8_template.kova", src)
        report = self.lint(path, "--no-baseline")
        self.assertEqual(report["errors"], [], report)

        w1205 = [w for w in report["warnings"] if w["code"] == "W1205"]
        self.assertEqual(len(w1205), 1, report)
        self.assertEqual(w1205[0]["line"], 6, w1205[0])
        self.assertEqual(w1205[0]["col"], 1, w1205[0])
        self.assertEqual(w1205[0]["offset"], src.encode("utf-8").index(b"@allow(W0102)"), w1205[0])

        w0102 = [w for w in report["warnings"] if w["code"] == "W0102"]
        self.assertEqual(len(w0102), 1, report)
        self.assertEqual(w0102[0]["symbol"], "after_utf8", w0102[0])
        self.assertEqual(w0102[0]["line"], 8, w0102[0])


    def test_in_hole_diagnostics_preserve_finding_id_and_source_lints(self):
        path = self.source(
            "template_in_hole.kova",
            """
            fn ticket_a() -> i64 { return 1 }
            fn ticket_b() -> i64 { return 2 }

            fn render(ok: bool, s: String) -> String {
                let first = f"prefix {s + ""} mid {if ok { let unused_h = 1; ticket_a(); "a" } else { "b" }}"
                let multi = f"a={ticket_a()} b={ticket_b()}"
                let empty_if = f"empty={if ok {} else {}}"
                let tail_before = 1
                return first + multi + empty_if
            }
            """,
        )
        initial = self.lint(path, "--no-baseline")
        self.assertEqual(initial["errors"], [], initial)

        w0102 = [w for w in initial["warnings"] if w["code"] == "W0102" and "unused_h" in w.get("snippet", "")]
        self.assertEqual(len(w0102), 1, initial)
        self.assertEqual(w0102[0]["symbol"], "render")
        self.assertNotIn("tail_before", w0102[0].get("ast_subject_key", ""))

        w1105 = [w for w in initial["warnings"] if w["code"] == "W1105"]
        self.assertTrue(w1105, initial)
        self.assertEqual(w1105[0]["symbol"], "render")

        # Edit unrelated template prose and statements after the template.
        self.source(
            "template_in_hole.kova",
            """
            fn ticket_a() -> i64 { return 1 }
            fn ticket_b() -> i64 { return 2 }

            fn render(ok: bool, s: String) -> String {
                let first = f"changed-prose {s + ""} changed-mid {if ok { let unused_h = 1; ticket_a(); "a" } else { "b" }}"
                let multi = f"alpha={ticket_a()} beta={ticket_b()}"
                let empty_if = f"changed-empty={if ok {} else {}}"
                let tail_after_edit = 2
                return first + multi + empty_if
            }
            """,
        )
        updated = self.lint(path, "--no-baseline")
        self.assertEqual(updated["errors"], [], updated)
        w0102_after = [w for w in updated["warnings"] if w["code"] == "W0102" and "unused_h" in w.get("snippet", "")]
        self.assertEqual(len(w0102_after), 1, updated)
        self.assertEqual(w0102_after[0]["finding_id"], w0102[0]["finding_id"])

    def test_template_hole_triple_quoted_strings_preserve_symbol_ranges(self):
        tq = '"' * 3
        src = (
            "fn render() -> String {\n"
            + f'    let single = f"x={{{tq}a "}}" b{tq}}} end"\n'
            + f'    let multi = f"x={{{tq}line1\n}}\nline3{tq}}} end"\n'
            + "    return single + multi\n"
            + "}\n"
            + "\n"
            + "@allow(W0102)\n"
            + "fn after_triple() -> i64 {\n"
            + "    let unused_triple = 3\n"
            + "    return 0\n"
            + "}\n"
        )
        path = self.write("template_triple.kova", src)
        report = self.lint(path, "--no-baseline")
        self.assertEqual(report["errors"], [], report)
        w0102 = [w for w in report["warnings"] if w["code"] == "W0102"]
        self.assertEqual(len(w0102), 1, report)
        self.assertEqual(w0102[0]["symbol"], "after_triple")
        w1205 = [w for w in report["warnings"] if w["code"] == "W1205"]
        self.assertEqual(len(w1205), 1, report)
        expected_offset = len(src[:src.index("@allow(W0102)")].encode("utf-8"))
        self.assertEqual(w1205[0]["offset"], expected_offset)

    def test_lone_backtick_and_unclosed_format_spec_recover(self):
        cases = (
            ("lone_backtick", "    let c = `x\n"),
            ("unclosed_format_spec", '    let s = f"{x:spec"; fn inline_after() -> i64 { return 0 }\n'),
        )
        for name, broken_line in cases:
            with self.subTest(case=name):
                src = (
                    "fn broken(x: i64) -> i64 {\n"
                    + broken_line
                    + "    return x\n"
                    + "}\n"
                    + "\n"
                    + "@allow(W0102)\n"
                    + "fn visible_after() -> i64 {\n"
                    + "    return 0\n"
                    + "}\n"
                )
                path = self.work / f"{name}.kova"
                path.write_bytes(src.encode("utf-8"))
                report = self.lint(path, "--no-baseline", status=1)
                self.assertTrue(report["errors"], report)
                w1205 = [w for w in report["warnings"] if w["code"] == "W1205"]
                self.assertEqual(len(w1205), 1, report)
                expected_offset = len(src[:src.index("@allow(W0102)")].encode("utf-8"))
                self.assertEqual(w1205[0]["offset"], expected_offset)
                self.assertEqual(w1205[0]["line"], 6)
                self.assertEqual(w1205[0]["col"], 1)

if __name__ == "__main__":
    unittest.main()
