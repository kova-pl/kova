"""Regression tests for KOV-1698: String.as_bytes() slice loan lifetime tracking."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
SLICE_LOAN_MSG = "cannot move or modify an owner while its slice is borrowed"


class StringAsBytesSliceLoanTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-kov1698-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def test_cross_block_escape_rejected_with_e0712(self):
        mutations = (
            's = "reassigned_and_old_heap_buffer_freed"',
            'let _moved = move s',
            'replace(mut s)',
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                source = self.kova.source("cross_block_escape.kova", f"""
fn replace(mut text: String) {{ text = "replaced_heap_string_over_23_bytes" }}
fn bug_uaf_escape() -> u8 {{
    let mut out: []u8 = []
    let mut s = "heap_allocated_string_longer_than_23_bytes"
    {{
        out = s.as_bytes()
    }}
    {mutation}
    return out[0]
}}
""")
                diags = self.kova.diagnostics(source)
                self.assertTrue(
                    any(d["code"] == "E0712" and SLICE_LOAN_MSG in d["message"] for d in diags),
                    f"expected retained slice-loan E0712 after inner block exit, got: {diags}",
                )

    def test_cross_block_reborrow_escape_rejected_with_e0712(self):
        mutations = (
            's = "reassigned_and_old_heap_buffer_freed"',
            'let _moved = move s',
            'replace(mut s)',
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                source = self.kova.source("cross_block_reborrow.kova", f"""
fn replace(mut text: String) {{ text = "replaced_heap_string_over_23_bytes" }}
fn bug_reborrow_escape() -> u8 {{
    let mut out: []u8 = []
    let mut s = "heap_allocated_string_longer_than_23_bytes"
    {{
        let b1 = s.as_bytes()
        out = b1
    }}
    {mutation}
    return out[0]
}}
""")
                diags = self.kova.diagnostics(source)
                self.assertTrue(
                    any(d["code"] == "E0712" and SLICE_LOAN_MSG in d["message"] for d in diags),
                    f"expected retained reborrow slice-loan E0712 after inner block exit, got: {diags}",
                )

    def test_same_block_reborrow_rejected_with_e0712(self):
        for mutation in ('s = "reassigned_and_old_heap_buffer_freed"', 'let _moved = move s'):
            with self.subTest(mutation=mutation):
                source = self.kova.source("same_block_reborrow.kova", f"""
fn bug_same_block_reborrow() -> u8 {{
    let mut s = "heap_allocated_string_longer_than_23_bytes"
    let b1 = s.as_bytes()
    let b2 = b1
    {mutation}
    return b2[0]
}}
""")
                diags = self.kova.diagnostics(source)
                self.assertEqual([d["code"] for d in diags], ["E0712"])
                self.assertIn(SLICE_LOAN_MSG, diags[0]["message"])

    def test_deferred_as_bytes_loan_rejected_with_e0712(self):
        source = self.kova.source("deferred_as_bytes.kova", """
fn bug_deferred_loan() {
    let mut s = "heap_allocated_string_longer_than_23_bytes"
    let b = s.as_bytes()
    defer assert(b.len() > 0)
    s = "reassigned_and_old_heap_buffer_freed"
}
""")
        diags = self.kova.diagnostics(source)
        self.assertEqual([d["code"] for d in diags], ["E0712"])
        self.assertIn(SLICE_LOAN_MSG, diags[0]["message"])

    def test_same_block_statement_temporary_allows_subsequent_mutation_and_move(self):
        source = self.kova.source("statement_temp_ok.kova", """
fn take_bytes(b: []u8) -> i64 { return b.len() }
fn consume_bytes(b: []u8) { assert(b.len() > 0) }
fn main() -> i64 {
    let mut s = "hello world"
    let n1 = take_bytes(s.as_bytes())
    assert(n1 == 11)
    s = "heap_allocated_string_longer_than_23_bytes"
    consume_bytes(s.as_bytes())
    let _ = s.as_bytes()
    s = "updated_heap_string_after_temporary_borrows"
    let n2 = take_bytes(s.as_bytes())
    assert(n2 == 43)
    let moved = move s
    assert(moved.len() == 43)
    return 0
}
""")
        self.kova.run("check", source)
        self.kova.run("run", "--sanitize=mem", source)

    def test_return_escape_still_rejected_with_e0712(self):
        for body in (
            'fn leak_param(s: String) -> []u8 { return s.as_bytes() }',
            'fn leak_local() -> []u8 { let s = "heap_allocated_string_longer_than_23_bytes"; return s.as_bytes() }',
        ):
            with self.subTest(body=body):
                source = self.kova.source("return_escape.kova", body + "\n")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])


if __name__ == "__main__":
    unittest.main()
