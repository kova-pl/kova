"""G4 deterministic verification suite:
- Rewritten E0713 (borrowed non-Copy param & indexed container move) with real []T / []mut T syntax
- Rust &T / &mut T E0120 parser hint with real []T / []mut T syntax
- W0960 (loop_clone): Vec / String-field struct / Vec-field struct in loop, non-trigger on i64-only struct / outside loop, @allow(W0960)
- W0961 (hot_loop_alloc): Vec.new() / Bytes.new() / String '+' in loop, non-trigger outside loop / ScopeArena.scoped, @allow(W0961)
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def kova_bin() -> Path:
    override = os.environ.get("KOVA_BIN")
    if override:
        return Path(override).resolve()
    candidate = REPO_ROOT / "build" / "local-dev" / "kova"
    if not candidate.exists():
        candidate = REPO_ROOT / "build" / "kova"
    assert candidate.exists(), f"missing compiled binary at {candidate}"
    return candidate


def run_kova(args: list[str], *, cwd: Path, timeout: int = 90) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["KEEL_SOURCE_ROOT"] = str(REPO_ROOT)
    env["KOVA_STD_DIR"] = str(REPO_ROOT / "std")
    env["KEEL_NO_CACHE"] = "1"
    env["KOVA_NO_CACHE"] = "1"
    env.pop("KOVA_ZERO_KIR", None)
    return subprocess.run(
        [str(kova_bin()), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def combined(res: subprocess.CompletedProcess[str]) -> str:
    return (res.stdout or "") + "\n" + (res.stderr or "")


class G4DiagAndPerfLintTests(unittest.TestCase):
    def check_source(self, name: str, source: str, *, json_output: bool = False) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / f"{name}.kova"
            src.write_text(source, encoding="utf-8")
            args = ["check", "--format=json", str(src)] if json_output else ["check", str(src)]
            res = run_kova(args, cwd=tmp)
            return res.returncode, combined(res)

    def assert_no_fake_slice_syntax(self, out: str) -> None:
        self.assertNotIn("Slice[T]", out)
        self.assertNotIn("MutSlice[T]", out)

    def test_e0713_borrowed_param_uses_real_slice_syntax(self) -> None:
        code, out = self.check_source(
            "e0713_param",
            "import std.collections.{Vec}\n"
            "fn consume(v: Vec[i64]) -> Vec[i64] {\n"
            "    return v\n"
            "}\n"
            "fn main() -> i64 { return 0 }\n",
        )
        self.assertNotEqual(code, 0, out)
        self.assertIn("E0713", out)
        self.assertIn("`[]T` / `[]mut T`", out)
        self.assertIn(".as_slice()", out)
        self.assertIn("kova query --recipe zero-copy-view --format=agent", out)
        self.assert_no_fake_slice_syntax(out)

    def test_e0713_indexed_container_uses_real_slice_syntax(self) -> None:
        code, out = self.check_source(
            "e0713_index",
            "import std.collections.{Vec}\n"
            "fn take_first(items: Vec[Vec[i64]]) -> Vec[i64] {\n"
            "    let first = items[0]\n"
            "    return first\n"
            "}\n"
            "fn main() -> i64 { return 0 }\n",
        )
        self.assertNotEqual(code, 0, out)
        self.assertIn("E0713", out)
        self.assertIn("container[i].field", out)
        self.assertIn("`[]T` / `[]mut T`", out)
        self.assertIn(".as_slice()", out)
        self.assertIn("kova query --recipe zero-copy-view --format=agent", out)
        self.assert_no_fake_slice_syntax(out)

    def test_e0120_rust_ref_and_mut_ref_hints(self) -> None:
        for name, sig in (
            ("rust_ref", "fn f(x: &i64) -> i64 { return 0 }"),
            ("rust_mut_ref", "fn f(x: &mut i64) -> i64 { return 0 }"),
        ):
            with self.subTest(case=name):
                code, out = self.check_source(
                    name,
                    f"{sig}\nfn main() -> i64 {{ return 0 }}\n",
                )
                self.assertNotEqual(code, 0, out)
                self.assertIn("E0120", out)
                self.assertIn("Kova borrows parameters by default", out)
                self.assertIn("`[]T` / `[]mut T`", out)
                self.assertIn("kova query --recipe zero-copy-view --format=agent", out)
                self.assert_no_fake_slice_syntax(out)

    def test_w0960_loop_clone_triggers_for_vec_string_and_struct(self) -> None:
        cases = {
            "vec_clone": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let copy = v.clone()\n"
                "        total += copy.len()\n"
                "    }\n"
                "    return if total == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "string_field_derive_clone": (
                "import std.derive.{derive_clone}\n"
                "@derive(Clone)\n"
                "struct Label {\n"
                "    text: String,\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let label = Label { text: \"hello\" }\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let copy = label.clone()\n"
                "        total += copy.text.len()\n"
                "    }\n"
                "    return if total == 20 { 0 } else { 1 }\n"
                "}\n"
            ),
            "struct_with_vec_clone": (
                "import std.collections.{Vec}\n"
                "struct Holder {\n"
                "    items: Vec[i64],\n"
                "}\n"
                "impl Holder {\n"
                "    pub fn clone(self) -> Holder {\n"
                "        return Holder { items: self.items.clone() }\n"
                "    }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let mut items = Vec[i64].with_capacity(1)\n"
                "    items.push(7)\n"
                "    let h = Holder { items: items }\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..3 {\n"
                "        let copy = h.clone()\n"
                "        total += copy.items.len()\n"
                "    }\n"
                "    return if total == 3 { 0 } else { 1 }\n"
                "}\n"
            ),
            "nested_string_struct_derive_clone": (
                "import std.derive.{derive_clone}\n"
                "@derive(Clone)\n"
                "struct Inner {\n"
                "    text: String,\n"
                "}\n"
                "@derive(Clone)\n"
                "struct Outer {\n"
                "    inner: Inner,\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let o = Outer { inner: Inner { text: \"nested\" } }\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..3 {\n"
                "        let copy = o.clone()\n"
                "        total += copy.inner.text.len()\n"
                "    }\n"
                "    return if total == 18 { 0 } else { 1 }\n"
                "}\n"
            ),
            "some_payload_clone_in_loop": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..3 {\n"
                "        let opt = Some(v.clone())\n"
                "        if let Some(copy) = opt { total += copy.len() }\n"
                "    }\n"
                "    return if total == 3 { 0 } else { 1 }\n"
                "}\n"
            ),
            "while_let_cond_clone": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut i: i64 = 0\n"
                "    while let Some(copy) = Some(v.clone()) {\n"
                "        i += copy.len()\n"
                "        if i >= 2 { break }\n"
                "    }\n"
                "    return if i == 2 { 0 } else { 1 }\n"
                "}\n"
            ),
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                code, out = self.check_source(name, source)
                self.assertEqual(code, 0, f"{name}:\n{out}")
                self.assertIn("W0960", out, f"{name}:\n{out}")
                self.assertIn("`[]T` / `[]mut T`", out, f"{name}:\n{out}")
                self.assertIn("kova query --recipe avoid-loop-clone --format=agent", out, f"{name}:\n{out}")
                self.assert_no_fake_slice_syntax(out)

                jcode, jout = self.check_source(name + "_json", source, json_output=True)
                self.assertEqual(jcode, 0, f"{name}_json:\n{jout}")
                diags = json.loads(jout.strip())["targets"][0]["diagnostics"]
                self.assertTrue(any(d["code"] == "W0960" and d["severity"] == "warning" for d in diags), diags)

    def test_w0960_silent_on_i64_outside_loop_and_allow(self) -> None:
        cases = {
            "i64_copy_struct_in_loop": (
                "import std.derive.{derive_clone}\n"
                "@derive(Clone)\n"
                "struct Counter {\n"
                "    value: i64,\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let x = Counter { value: 42 }\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let y = x.clone()\n"
                "        total += y.value\n"
                "    }\n"
                "    return if total == 168 { 0 } else { 1 }\n"
                "}\n"
            ),
            "generic_i64_clone_in_loop": (
                "fn clone_in_loop[T: Clone](x: T) -> i64 {\n"
                "    for _ in 0..4 {\n"
                "        let _ = x.clone()\n"
                "    }\n"
                "    return 0\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    return clone_in_loop[i64](42)\n"
                "}\n"
            ),
            "vec_outside_loop": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let copy = v.clone()\n"
                "    return if copy.len() == 1 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_w0960": (
                "import std.collections.{Vec}\n"
                "@allow(W0960, reason: \"intentional small copy in test\")\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let copy = v.clone()\n"
                "        total += copy.len()\n"
                "    }\n"
                "    return if total == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_loop_clone_slug": (
                "import std.collections.{Vec}\n"
                "@allow(loop_clone, reason: \"intentional small copy in test\")\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let copy = v.clone()\n"
                "        total += copy.len()\n"
                "    }\n"
                "    return if total == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_w0960_on_for_loop": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut total: i64 = 0\n"
                "    @allow(W0960, reason: \"intentional per-loop clone\")\n"
                "    for _ in 0..4 {\n"
                "        let copy = v.clone()\n"
                "        total += copy.len()\n"
                "    }\n"
                "    return if total == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_w0960_on_while_loop": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].with_capacity(1)\n"
                "    v.push(1)\n"
                "    let mut i: i64 = 0\n"
                "    @allow(W0960, reason: \"intentional per-loop clone\")\n"
                "    while let Some(copy) = Some(v.clone()) {\n"
                "        i += copy.len()\n"
                "        if i >= 2 { break }\n"
                "    }\n"
                "    return if i == 2 { 0 } else { 1 }\n"
                "}\n"
            ),
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                code, out = self.check_source(name, source)
                self.assertEqual(code, 0, f"{name}:\n{out}")
                self.assertNotIn("W0960", out, f"{name} unexpectedly warned:\n{out}")

    def test_w0961_hot_loop_alloc_triggers_for_vec_bytes_and_string_plus(self) -> None:
        cases = {
            "vec_new_in_loop": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for i in 0..4 {\n"
                "        let mut buf = Vec[i64].new()\n"
                "        buf.push(i)\n"
                "        total += buf.len()\n"
                "    }\n"
                "    return if total == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "bytes_new_in_loop": (
                "import std.bytes.{Bytes}\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let buf = Bytes.new()\n"
                "        total += buf.len()\n"
                "    }\n"
                "    return total\n"
                "}\n"
            ),
            "string_plus_in_loop": (
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let s = \"row-\" + \"item\"\n"
                "        total += s.len()\n"
                "    }\n"
                "    return if total == 32 { 0 } else { 1 }\n"
                "}\n"
            ),
            "string_plus_eq_in_loop": (
                "fn main() -> i64 {\n"
                "    let mut s = \"\"\n"
                "    for _ in 0..4 {\n"
                "        s += \"x\"\n"
                "    }\n"
                "    return if s.len() == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "ok_vec_new_in_loop": (
                "import std.collections.{Vec}\n"
                "fn make_ok() -> Result[Vec[i64], i64] {\n"
                "    return Ok(Vec[i64].new())\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..3 {\n"
                "        let r: Result[Vec[i64], i64] = Ok(Vec[i64].new())\n"
                "        let v = r catch { Vec[i64].with_capacity(0) }\n"
                "        total += v.len()\n"
                "    }\n"
                "    let _ = make_ok() catch { Vec[i64].with_capacity(0) }\n"
                "    return total\n"
                "}\n"
            ),
            "err_string_plus_in_loop": (
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..3 {\n"
                "        let r: Result[i64, String] = Err(\"a\" + \"b\")\n"
                "        let n = r catch { 1 }\n"
                "        total += n\n"
                "    }\n"
                "    return if total == 3 { 0 } else { 1 }\n"
                "}\n"
            ),
            "while_cond_string_plus": (
                "fn main() -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    while (\"a\" + \"b\").len() > i {\n"
                "        i += 1\n"
                "    }\n"
                "    return if i == 2 { 0 } else { 1 }\n"
                "}\n"
            ),
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                code, out = self.check_source(name, source)
                self.assertEqual(code, 0, f"{name}:\n{out}")
                self.assertIn("W0961", out, f"{name}:\n{out}")
                self.assertIn("`[]mut T`", out, f"{name}:\n{out}")
                self.assertIn("WriteBuf", out, f"{name}:\n{out}")
                self.assertIn("ScopeArena.scoped(...)", out, f"{name}:\n{out}")
                self.assertIn("kova query --recipe hot-loop-alloc --format=agent", out, f"{name}:\n{out}")
                self.assert_no_fake_slice_syntax(out)

                jcode, jout = self.check_source(name + "_json", source, json_output=True)
                self.assertEqual(jcode, 0, f"{name}_json:\n{jout}")
                diags = json.loads(jout.strip())["targets"][0]["diagnostics"]
                self.assertTrue(any(d["code"] == "W0961" and d["severity"] == "warning" for d in diags), diags)

    def test_w0961_silent_outside_loop_inside_scoped_arena_and_allow(self) -> None:
        cases = {
            "vec_new_outside_loop": (
                "import std.collections.{Vec}\n"
                "fn main() -> i64 {\n"
                "    let mut buf = Vec[i64].new()\n"
                "    for i in 0..4 {\n"
                "        buf.push(i)\n"
                "    }\n"
                "    return if buf.len() == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "inside_scope_arena_scoped": (
                "import std.mem.scope_arena.{ScopeArena}\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let n = ScopeArena.scoped(65536, || -> i64 {\n"
                "            let s = \"row-\" + \"ok\"\n"
                "            return s.len()\n"
                "        })\n"
                "        total += n\n"
                "    }\n"
                "    return if total == 24 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_w0961": (
                "import std.collections.{Vec}\n"
                "@allow(W0961, reason: \"intentional allocation in test\")\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for i in 0..4 {\n"
                "        let mut buf = Vec[i64].new()\n"
                "        buf.push(i)\n"
                "        total += buf.len()\n"
                "    }\n"
                "    return if total == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_hot_loop_alloc_slug": (
                "import std.bytes.{Bytes}\n"
                "@allow(hot_loop_alloc, reason: \"intentional allocation in test\")\n"
                "fn main() -> i64 {\n"
                "    let mut total: i64 = 0\n"
                "    for _ in 0..4 {\n"
                "        let buf = Bytes.new()\n"
                "        total += buf.len()\n"
                "    }\n"
                "    return total\n"
                "}\n"
            ),
            "inside_with_mem_arena": (
                "import std.mem.{ArenaMgr, ByteSize}\n"
                "fn main() -> i64 {\n"
                "    let arena = ArenaMgr.new(ByteSize.b(65536))\n"
                "    defer arena.destroy()\n"
                "    let mut total: i64 = 0\n"
                "    with (mem: arena) {\n"
                "        @allow(W0952, reason: \"testing W0961 suppression under with mem\")\n"
                "        for _ in 0..4 {\n"
                "            let s = \"row-\" + \"ok\"\n"
                "            total += s.len()\n"
                "        }\n"
                "    }\n"
                "    return if total == 24 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_w0961_on_for_loop": (
                "fn main() -> i64 {\n"
                "    let mut s = \"\"\n"
                "    @allow(W0961, reason: \"intentional per-loop alloc\")\n"
                "    for _ in 0..4 {\n"
                "        s += \"x\"\n"
                "    }\n"
                "    return if s.len() == 4 { 0 } else { 1 }\n"
                "}\n"
            ),
            "unit_enum_ok_err_in_loop": (
                "import std.collections.{Vec}\n"
                "enum Status { Ok, Err }\n"
                "fn main() -> i64 {\n"
                "    let mut v = Vec[i64].new()\n"
                "    v.push(1)\n"
                "    let _ = v.clone()\n"
                "    let mut count: i64 = 0\n"
                "    for i in 0..4 {\n"
                "        let st = if i == 0 { Status.Ok } else { Status.Err }\n"
                "        match st {\n"
                "            Status.Ok => { count += 1 },\n"
                "            Status.Err => { count += 2 },\n"
                "        }\n"
                "    }\n"
                "    return if count == 7 { 0 } else { 1 }\n"
                "}\n"
            ),
            "allow_w0961_on_while_loop": (
                "fn main() -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @allow(W0961, reason: \"intentional per-loop alloc\")\n"
                "    while (\"a\" + \"b\").len() > i {\n"
                "        i += 1\n"
                "    }\n"
                "    return if i == 2 { 0 } else { 1 }\n"
                "}\n"
            ),
        }
        for name, source in cases.items():
            with self.subTest(case=name):
                code, out = self.check_source(name, source)
                self.assertEqual(code, 0, f"{name}:\n{out}")
                self.assertNotIn("W0961", out, f"{name} unexpectedly warned:\n{out}")


if __name__ == "__main__":
    unittest.main()
