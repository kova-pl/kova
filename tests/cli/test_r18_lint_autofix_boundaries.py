"""Regression tests for lint autofix UTF-8 boundaries and zero-width conflicts."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import textwrap
import unittest

from test_print_link_args_and_perf_hints import CliTest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


class LintAutofixBoundariesTests(CliTest):
    def invoke(self, *args, cwd=None, status=0):
        proc = subprocess.run(
            [COMPILER, *args],
            cwd=cwd or self.work,
            capture_output=True,
            text=True,
            timeout=180,
        )
        output = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-80:])
        self.assertEqual(proc.returncode, status, output)
        return proc.stdout

    def build_compiler_overlay(self):
        overlay = self.work / "compiler_overlay"
        overlay.mkdir()
        for entry in (ROOT / "compiler").iterdir():
            target = overlay / entry.name
            try:
                target.symlink_to(entry, target_is_directory=entry.is_dir())
            except OSError:
                if entry.is_dir():
                    shutil.copytree(entry, target)
                else:
                    shutil.copy2(entry, target)
        return overlay

    def test_autofix_utf8_boundaries_and_zero_width_conflicts(self):
        overlay = self.build_compiler_overlay()
        cases_dir = self.work / "cases"
        cases_dir.mkdir()
        cases_literal = json.dumps(str(cases_dir))

        harness = overlay / "r18_autofix_boundaries_test.kova"
        harness.write_text(
            textwrap.dedent(f"""\
                package kova_stage1

                import driver_tool_inputs
                import host_platform
                import lint.autofix
                import lint.engine
                import lint.model
                import stage1.storage.bytes.{{DomainBytes}}
                import stage1.storage.vec.{{DomainVec}}
                import std.crypto.{{sha256_hex}}
                import std.mem.{{ArenaMgr, ByteSize}}

                fn stage1_version() -> String {{ return "r18-autofix-test" }}
                fn host_content_sha256(text: String) -> String {{ return sha256_hex(text) }}

                fn must_ok[T](result: Result[T, String]) -> T {{
                    return result catch error {{
                        assert_msg(false, error)
                        must_ok(result)
                    }}
                }}

                fn make_finding(path: String, start: i64, end: i64, replacement: String, title: String) -> DriverLintFinding {{
                    let diagnostic = DriverToolDiagnostic {{
                        file: path,
                        code: "W0102",
                        severity: "warning",
                        message: "unused variable",
                        rule: "unused_variables",
                        offset: start,
                        length: end - start,
                        line: 1,
                        col: 1,
                        fix_title: title,
                        fix_start: start,
                        fix_end: end,
                        fix_replacement: replacement,
                    }}
                    return DriverLintFinding {{
                        diagnostic: diagnostic,
                        finding_id: "f-" + title,
                        symbol: "main",
                        relative_file: path,
                        category: "correctness",
                        ai_hint: "",
                        suggested_annotation: "",
                    }}
                }}

                fn make_report(path: String, warnings: DomainVec[DriverLintFinding]) -> DriverLintRun {{
                    let files = DomainVec[String].new()
                    files.push(path)
                    return DriverLintRun {{
                        files: files,
                        analyzed: DomainVec[String].new(),
                        perf_analyzed: DomainVec[String].new(),
                        errors: DomainVec[DriverToolDiagnostic].new(),
                        warnings: warnings,
                    }}
                }}

                fn analyze_ok(path: String, candidate: String, output: DriverLintAnalysisOutput) -> Result[String, String] {{
                    return Ok("")
                }}

                fn analyze_err(path: String, candidate: String, output: DriverLintAnalysisOutput) -> Result[String, String] {{
                    return Err("candidate reanalysis failed")
                }}

                fn analyze_diag_error(path: String, candidate: String, output: DriverLintAnalysisOutput) -> Result[String, String] {{
                    output.findings.push(DriverToolDiagnostic {{
                        file: path,
                        code: "E0201",
                        severity: "error",
                        message: "candidate failed semantic check",
                        rule: "",
                        offset: 0,
                        length: 0,
                        line: 1,
                        col: 1,
                    }})
                    return Ok("")
                }}

                fn analyze_concurrent_modify(path: String, candidate: String, output: DriverLintAnalysisOutput) -> Result[String, String] {{
                    driver_tool_write(path, "fn main() {{ /* concurrent edit */ }}\\n") catch error {{
                        return Err(error)
                    }}
                    return Ok("")
                }}

                fn run_case(
                    path: String,
                    initial: String,
                    warnings: DomainVec[DriverLintFinding],
                    analyze: fn(String, String, DriverLintAnalysisOutput) -> Result[String, String],
                    expected_applied: i64,
                    expected_content: String,
                ) {{
                    must_ok(driver_tool_write(path, initial))
                    let report = make_report(path, warnings)
                    defer driver_lint_run_destroy(report)
                    let originals = DomainVec[DomainBytes].new()
                    defer {{
                        for item in originals {{ item.drop() }}
                        originals.drop()
                    }}
                    let original = DomainBytes.owned_from_str(initial) catch {{
                        assert_msg(false, "owned_from_str failed")
                        return
                    }}
                    originals.push(original)
                    let applied = driver_lint_apply_fixes(report, originals, analyze)
                    assert_eq(applied, expected_applied)
                    let actual = must_ok(driver_tool_read(path))
                    assert_eq(actual, expected_content)
                }}

                fn run_suite() -> i64 {{
                    let root = {cases_literal}

                    // 1. Start offset inside a 3-byte Chinese character ('中' = E4 B8 AD at bytes 15..18): skipped.
                    let src_zh = "fn main() {{ /* 中 */ }}\\n"
                    let p1 = root + "/c1_zh_start.kova"
                    let w1 = DomainVec[DriverLintFinding].new()
                    w1.push(make_finding(p1, 16, 18, "x", "mid-zh-1"))
                    w1.push(make_finding(p1, 17, 18, "y", "mid-zh-2"))
                    run_case(p1, src_zh, w1, analyze_ok, 0, src_zh)

                    // 2. End offset inside a 4-byte UTF-8 character ('😀' = F0 9F 98 80 at bytes 15..19): skipped.
                    let src_emoji = "fn main() {{ /* 😀 */ }}\\n"
                    let p2 = root + "/c2_emoji_end.kova"
                    let w2 = DomainVec[DriverLintFinding].new()
                    w2.push(make_finding(p2, 15, 17, "x", "mid-emoji-1"))
                    w2.push(make_finding(p2, 15, 18, "y", "mid-emoji-2"))
                    run_case(p2, src_emoji, w2, analyze_ok, 0, src_emoji)

                    // 3. Valid UTF-8 character boundary replacement ('中😀' at bytes 15..22): applied.
                    let src_valid = "fn main() {{ /* 中😀 */ }}\\n"
                    let p3 = root + "/c3_valid_boundary.kova"
                    let w3 = DomainVec[DriverLintFinding].new()
                    w3.push(make_finding(p3, 15, 22, "ok", "replace-utf8"))
                    run_case(p3, src_valid, w3, analyze_ok, 1, "fn main() {{ /* ok */ }}\\n")

                    // 4. Zero-width insertions at file start (0) and file end (len): applied.
                    let src_bounds = "fn main() {{}}\\n"
                    let p4 = root + "/c4_start_end_insert.kova"
                    let w4 = DomainVec[DriverLintFinding].new()
                    w4.push(make_finding(p4, 0, 0, "// head\\n", "insert-head"))
                    w4.push(make_finding(p4, 13, 13, "// tail\\n", "insert-tail"))
                    run_case(p4, src_bounds, w4, analyze_ok, 2, "// head\\nfn main() {{}}\\n// tail\\n")

                    // 5. Two identical zero-width insertions at the same offset: applied only once.
                    let src_dup = "fn main() {{ let x = 1 }}\\n"
                    let p5 = root + "/c5_dup_insert.kova"
                    let w5 = DomainVec[DriverLintFinding].new()
                    w5.push(make_finding(p5, 16, 16, "_", "dup-a"))
                    w5.push(make_finding(p5, 16, 16, "_", "dup-b"))
                    run_case(p5, src_dup, w5, analyze_ok, 1, "fn main() {{ let _x = 1 }}\\n")

                    // 6. Two different zero-width insertions at the same offset: both skipped.
                    let src_conflict = "fn main() {{ let x = 1 }}\\n"
                    let p6 = root + "/c6_conflict_insert.kova"
                    let w6 = DomainVec[DriverLintFinding].new()
                    w6.push(make_finding(p6, 16, 16, "_", "conflict-a"))
                    w6.push(make_finding(p6, 16, 16, "mut ", "conflict-b"))
                    run_case(p6, src_conflict, w6, analyze_ok, 0, src_conflict)

                    // 7. Conflicting zero-width insertions alongside an independent valid edit: valid edit applies.
                    let src_mixed = "fn main() {{ let a = 1; let b = 2 }}\\n"
                    let p7 = root + "/c7_conflict_and_valid.kova"
                    let w7 = DomainVec[DriverLintFinding].new()
                    w7.push(make_finding(p7, 16, 16, "_", "conflict-a"))
                    w7.push(make_finding(p7, 16, 16, "mut ", "conflict-b"))
                    w7.push(make_finding(p7, 27, 28, "_b", "rename-b"))
                    run_case(p7, src_mixed, w7, analyze_ok, 1, "fn main() {{ let a = 1; let _b = 2 }}\\n")

                    // 8a. Candidate reanalysis returns Err: original file unchanged.
                    let src_fail = "fn main() {{ let a = 1 }}\\n"
                    let p8a = root + "/c8a_reanalyze_err.kova"
                    let w8a = DomainVec[DriverLintFinding].new()
                    w8a.push(make_finding(p8a, 16, 17, "_a", "rename-a"))
                    run_case(p8a, src_fail, w8a, analyze_err, 0, src_fail)

                    // 8b. Candidate reanalysis emits an error diagnostic: original file unchanged.
                    let p8b = root + "/c8b_reanalyze_diag_err.kova"
                    let w8b = DomainVec[DriverLintFinding].new()
                    w8b.push(make_finding(p8b, 16, 17, "_a", "rename-a"))
                    run_case(p8b, src_fail, w8b, analyze_diag_error, 0, src_fail)

                    // 9. Original file modified on disk after analysis: file is not overwritten.
                    let p9 = root + "/c9_disk_changed.kova"
                    let w9 = DomainVec[DriverLintFinding].new()
                    w9.push(make_finding(p9, 16, 17, "_a", "rename-a"))
                    run_case(p9, src_fail, w9, analyze_concurrent_modify, 0, "fn main() {{ /* concurrent edit */ }}\\n")

                    println("r18 autofix boundaries passed")
                    return 0
                }}

                fn main() -> i64 {{
                    let arena = ArenaMgr.create(ByteSize.b(8388608))
                    defer arena.destroy()
                    with (mem: arena) {{ return run_suite() }}
                }}
            """),
            encoding="utf-8",
        )

        stdout = self.invoke("run", harness, cwd=overlay)
        self.assertIn("r18 autofix boundaries passed", stdout)

    def test_cli_lint_fix_preserves_multibyte_utf8_source(self):
        path = self.write(
            "utf8_cli.kova",
            textwrap.dedent("""\
                // 中文说明 😀
                pub fn demo() -> i64 {
                    let unused = 7
                    return 0
                }
            """),
        )
        report = json.loads(self.invoke("lint", "--format=json", "--no-baseline", "--fix", path))
        self.assertEqual(report["errors"], [])
        self.assertGreater(report["applied_fixes"], 0)
        updated = path.read_text(encoding="utf-8")
        self.assertIn("// 中文说明 😀", updated)
        self.assertIn("let _unused = 7", updated)


if __name__ == "__main__":
    unittest.main()
