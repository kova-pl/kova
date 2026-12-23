"""Regression tests for KOV-1792: borrowed non-Copy ownership escapes."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class BorrowedNonCopyEscapeTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-kov1792-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def _assert_rejected(self, filename: str, code_src: str, expected_code: str, expected_substr: str):
        source = self.kova.source(filename, code_src)
        diags = self.kova.diagnostics(source)
        self.assertTrue(
            any(d["code"] == expected_code and expected_substr in d["message"] for d in diags),
            f"expected {expected_code} containing {expected_substr!r}, got: {diags}",
        )

    def test_non_move_param_into_returned_struct_rejected(self):
        self._assert_rejected(
            "non_move_param_struct.kova",
            """
import std.collections

struct Out { v: Vec[i64] }

fn bad(v: Vec[i64]) -> Out {
    return Out { v: v }
}
""",
            "E0713",
            "borrowed non-Copy parameter",
        )

    def test_non_move_param_into_vec_push_rejected(self):
        self._assert_rejected(
            "non_move_param_push.kova",
            """
import std.collections

fn bad(mut out: Vec[Vec[i64]], v: Vec[i64]) {
    out.push(v)
}
""",
            "E0713",
            "borrowed non-Copy parameter",
        )

    def test_non_move_param_direct_return_rejected(self):
        self._assert_rejected(
            "non_move_param_return.kova",
            """
import std.collections

fn bad(v: Vec[i64]) -> Vec[i64] {
    return v
}
""",
            "E0713",
            "borrowed non-Copy parameter",
        )

    def test_mut_self_escape_direct_and_via_local_rejected(self):
        cases = (
            ("mut_self_direct.kova", "return self"),
            ("mut_self_local.kova", "let mut out = self\n        return out"),
        )
        for filename, body in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    f"""
import std.collections

struct S {{
    buf: Vec[i64],
}}

impl S {{
    fn bad(mut self) -> S {{
        {body}
    }}
}}
""",
                    "E0713",
                    "mut self",
                )

    def test_indexed_non_copy_element_binding_rejected(self):
        cases = (
            (
                "index_vec_holder.kova",
                """
import std.collections

struct Holder { buf: Vec[i64] }

fn bad(blocks: Vec[Holder], idx: i64) -> i64 {
    let slot = blocks[idx]
    return slot.buf.len()
}
""",
            ),
            (
                "index_slice_non_copy.kova",
                """
@unique
struct SyncAtomicU64 { val: u64 }

fn bad(slots: []SyncAtomicU64, idx: i64) -> u64 {
    let slot = slots[idx]
    return slot.val
}
""",
            ),
        )
        for filename, src in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    src,
                    "E0713",
                    "indexed container",
                )

    def test_indexed_vec_as_slice_return_escape_rejected(self):
        cases = (
            ("slice_return_direct.kova", "return samples[idx].as_slice()"),
            ("slice_return_local.kova", "let s = samples[idx].as_slice()\n    return s"),
        )
        for filename, ret_stmt in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    f"""
import std.collections

fn bad(idx: i64) -> []i64 {{
    let mut samples = Vec[Vec[i64]].new()
    let mut row = Vec[i64].new()
    row.push(42)
    samples.push(move row)
    {ret_stmt}
}}
""",
                    "E0712",
                    "cannot return a borrowed slice",
                )

    def test_owned_parameter_slice_escape_rejected(self):
        for body in ("return v.as_slice()", "let s = v.as_slice()\n    return s"):
            with self.subTest(body=body):
                self._assert_rejected(
                    "owned_slice.kova",
                    f"""
import std.collections
fn bad(move v: Vec[i64]) -> []i64 {{
    {body}
}}
""",
                    "E0712",
                    "cannot return a borrowed slice",
                )

    def test_borrowed_parameter_slice_return_allowed(self):
        source = self.kova.source(
            "borrowed_slice.kova",
            """
import std.collections
fn view(v: Vec[i64]) -> []i64 { return v.as_slice() }
fn view_mut(mut v: Vec[i64]) -> []i64 {
    let s = v.as_slice()
    return s
}
fn main() -> i64 {
    let mut v = Vec[i64].new()
    v.push(42)
    assert(view(v)[0] == 42)
    assert(view_mut(mut v)[0] == 42)
    return 0
}
""",
        )
        self.kova.run("check", source)
        self.kova.run("run", "--sanitize=mem", source)

    def test_explicit_move_and_borrowed_inplace_uses_pass_and_run_cleanly(self):
        source = self.kova.source(
            "kov1792_valid.kova",
            """
import std.collections

struct Out { v: Vec[i64] }

struct Holder { buf: Vec[i64] }

impl Holder {
    fn into_self(move self) -> Holder {
        return self
    }

    fn mutate_and_return(move mut self, x: i64) -> Holder {
        self.buf.push(x)
        return self
    }

    fn view(self) -> []i64 {
        return self.buf.as_slice()
    }
}

fn wrap_owned(move v: Vec[i64]) -> Out {
    return Out { v: move v }
}

fn push_owned(mut out: Vec[Vec[i64]], move v: Vec[i64]) {
    out.push(move v)
}

fn sum_indexed_slice(idx: i64) -> i64 {
    let mut samples = Vec[Vec[i64]].new()
    let mut row = Vec[i64].new()
    row.push(10)
    row.push(32)
    samples.push(move row)
    let view = samples[idx].as_slice()
    return view[0] + view[1]
}

fn main() -> i64 {
    let mut v1 = Vec[i64].new()
    v1.push(7)
    let wrapped = wrap_owned(move v1)
    assert(wrapped.v.len() == 1)

    let mut nested = Vec[Vec[i64]].new()
    let mut v2 = Vec[i64].new()
    v2.push(9)
    push_owned(mut nested, move v2)
    assert(nested.len() == 1)

    let mut hbuf = Vec[i64].new()
    hbuf.push(1)
    let h = Holder { buf: move hbuf }
    let mut h2 = h.into_self()
    let h3 = h2.mutate_and_return(2)
    assert(h3.view().len() == 2)

    let mut blocks = Vec[Holder].new()
    blocks.push(move h3)
    assert(blocks[0].buf.len() == 2)
    assert(blocks[0].view()[1] == 2)

    assert(sum_indexed_slice(0) == 42)
    return 0
}
""",
        )
        self.kova.run("check", source)
        self.kova.run("run", "--sanitize=mem", source)


if __name__ == "__main__":
    unittest.main()
