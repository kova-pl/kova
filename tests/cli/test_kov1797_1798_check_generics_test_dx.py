"""Comprehensive CLI regression suite for KOV-1797 and KOV-1798.

Covers:
- KOV-1797: unresolved methods, generic constructors, Option.unwrap() (String/Bytes/multi-word struct/None trap),
  String.slice(start, end), String ordering, or-pattern bindings, builtin.bitcast width checks,
  assert_eq operand type unification, recursive Vec[Node]/Vec[Self], and fn(mut T) -> R call sites.
- KOV-1798: kova check non-zero exit + real file:line:col + caret (human/json/agent), kova test stdout flush
  before trap under pipe, assert_eq failure diagnostics, kova test --filter + zero-match non-zero exit,
  @should_panic, global cache cold/warm parity + compiler binary digest invalidation, and zero std W0801 warnings.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STD_DIR = ROOT / "std"


def _find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    candidates = [
        ROOT / "build" / "local-dev" / "kova",
        ROOT / "build" / "kova",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise RuntimeError("KOVA_BIN is not set and no build/kova binary was found")


class Kov1797And1798CheckGenericsTestDx(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova_bin = _find_kova_bin()

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="kova-kov1797-1798-")
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write(self, name: str, content: str) -> Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def _run(
        self,
        *args: str,
        kova_exe: Path | None = None,
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_STD_DIR"] = str(STD_DIR)
        env["KEEL_STD_DIR"] = str(STD_DIR)
        if extra_env:
            env.update(extra_env)
        exe = str(kova_exe or self.kova_bin)
        return subprocess.run(
            [exe, *args],
            cwd=str(cwd or self.tmp),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )

    # ── KOV-1797 ──────────────────────────────────────────────────────────────

    def test_kov1797_unresolved_methods_rejected_with_span_and_no_unresolved_call(self) -> None:
        src = self._write(
            "unresolved_methods.kova",
            "import std.mem.endian.{Le16}\n"
            "struct Foo { x: i64 }\n"
            "fn main() {\n"
            '    let _a = String.from_utf8_lossy("hi")\n'
            "    let _b = Le16.from_native(1)\n"
            "    let f = Foo { x: 1 }\n"
            "    let _c = f.missing_method()\n"
            "}\n",
        )
        res = self._run("check", str(src))
        self.assertNotEqual(res.returncode, 0, res.stderr)
        self.assertIn("[E0201]", res.stderr)
        self.assertIn("from_utf8_lossy", res.stderr)
        self.assertIn("from_native", res.stderr)
        self.assertIn("missing_method", res.stderr)
        self.assertNotIn("$unresolved_call", res.stderr)
        self.assertIn("unresolved_methods.kova:4:", res.stderr)
        self.assertIn("unresolved_methods.kova:5:", res.stderr)
        self.assertIn("unresolved_methods.kova:7:", res.stderr)
        self.assertIn("^", res.stderr)

    def test_kov1797_generic_constructors_no_poly_failure(self) -> None:
        src = self._write(
            "generic_ctors.kova",
            "import std.collections.{Vec}\n"
            "import std.collections as col\n"
            "import std.time as tm\n"
            "fn main() {\n"
            "    let mut v1: Vec[i64] = Vec.new()\n"
            "    v1.push(42)\n"
            "    assert_eq(v1.len(), 1)\n"
            "    assert_eq(v1.index_get(0), 42)\n"
            "    let v2 = Vec[tm.Duration].new()\n"
            "    assert_eq(v2.len(), 0)\n"
            "    let v3 = col.Vec[i64].new()\n"
            "    assert_eq(v3.len(), 0)\n"
            "}\n",
        )
        res = self._run("run", str(src))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        bad = self._write(
            "generic_ctor_bad.kova",
            "import std.collections.{Vec}\n"
            "fn main() {\n"
            "    let _u = Vec.new()\n"
            "}\n",
        )
        bad_res = self._run("check", str(bad))
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("[E0202]", bad_res.stderr)
        self.assertNotIn("$poly", bad_res.stderr)
        self.assertIn("generic_ctor_bad.kova:3:", bad_res.stderr)

    def test_kov1797_option_unwrap_string_bytes_struct_generic_and_none_trap(self) -> None:
        ok_src = self._write(
            "option_unwrap_ok.kova",
            "import std.bytes.{Bytes}\n"
            "struct Big {\n"
            "    a: i64,\n"
            "    b: i64,\n"
            "    c: i64,\n"
            "}\n"
            "fn unwrap_generic[T](opt: Option[T]) -> T {\n"
            "    return opt.unwrap()\n"
            "}\n"
            "fn main() {\n"
            '    let os: Option[String] = Some("hello")\n'
            "    let s = os.unwrap()\n"
            '    assert_eq(s, "hello")\n'
            '    let raw = Bytes.from_str("abcd") catch { return }\n'
            "    let ob: Option[Bytes] = Some(raw)\n"
            "    let b = ob.unwrap()\n"
            "    assert_eq(b.len(), 4)\n"
            "    let ostruct: Option[Big] = Some(Big { a: 10, b: 20, c: 30 })\n"
            "    let big = ostruct.unwrap()\n"
            "    assert_eq(big.a, 10)\n"
            "    assert_eq(big.b, 20)\n"
            "    assert_eq(big.c, 30)\n"
            "    let og: Option[i64] = Some(99)\n"
            "    assert_eq(unwrap_generic(og), 99)\n"
            "}\n",
        )
        ok_res = self._run("run", str(ok_src))
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

        none_src = self._write(
            "option_unwrap_none.kova",
            "fn main() {\n"
            "    let o: Option[String] = None\n"
            "    let _ = o.unwrap()\n"
            "}\n",
        )
        none_res = self._run("run", str(none_src))
        self.assertNotEqual(none_res.returncode, 0)
        combined = none_res.stdout + none_res.stderr
        self.assertIn("Option.unwrap()", combined)
        self.assertIn("option_unwrap_none.kova:3:", combined)

    def test_kov1797_string_slice(self) -> None:
        ok_src = self._write(
            "string_slice_ok.kova",
            "fn main() {\n"
            '    let s = "hello world"\n'
            '    assert_eq(s.slice(0, 5), "hello")\n'
            '    assert_eq(s.slice(6, 11), "world")\n'
            '    assert_eq(s.slice(3, 3), "")\n'
            "}\n",
        )
        res = self._run("run", str(ok_src))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        oob_src = self._write(
            "string_slice_oob.kova",
            "fn main() {\n"
            '    let s = "hello"\n'
            "    let _ = s.slice(0, 99)\n"
            "}\n",
        )
        oob_res = self._run("run", str(oob_src))
        self.assertNotEqual(oob_res.returncode, 0)
        self.assertIn("out of bounds", oob_res.stdout + oob_res.stderr)

        bad_src = self._write(
            "string_slice_bad.kova",
            "fn main() {\n"
            '    let s = "hello"\n'
            '    let _ = s.slice("a", 2)\n'
            "}\n",
        )
        bad_res = self._run("check", str(bad_src))
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("[E0202]", bad_res.stderr)
        self.assertIn("string_slice_bad.kova:3:", bad_res.stderr)

    def test_kov1797_string_ordering_or_pattern_bitcast_and_assert_eq(self) -> None:
        ordered = self._write("ordered.kova", 'fn main() { assert("b" > "a" && !("a" > "b")) }\n')
        run = self._run("run", str(ordered))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        cmp_src = self._write("str_cmp.kova", 'fn main() {\n    let _ = "a" > 1\n}\n')
        cmp_res = self._run("check", str(cmp_src))
        self.assertNotEqual(cmp_res.returncode, 0)
        self.assertIn("[E0202]", cmp_res.stderr)
        self.assertIn("str_cmp.kova:2:", cmp_res.stderr)

        or_src = self._write(
            "or_pat.kova",
            "enum E { A(i64), B(i64) }\n"
            "fn extract(e: E) -> i64 {\n"
            "    match e {\n"
            "        E.A(m) | E.B(m) => { return m }\n"
            "    }\n"
            "}\n"
            "fn main() {\n"
            "    assert_eq(extract(E.A(11)), 11)\n"
            "    assert_eq(extract(E.B(22)), 22)\n"
            "}\n",
        )
        or_res = self._run("run", str(or_src))
        self.assertEqual(or_res.returncode, 0, or_res.stdout + or_res.stderr)

        bc_src = self._write(
            "bitcast_bad.kova",
            "fn main() {\n"
            "    let _ = builtin.bitcast[f32](0x80000000)\n"
            "}\n",
        )
        bc_res = self._run("check", str(bc_src))
        self.assertNotEqual(bc_res.returncode, 0)
        self.assertIn("[E0202]", bc_res.stderr)
        self.assertIn("bitcast_bad.kova:2:", bc_res.stderr)

        ae_src = self._write("assert_eq_bad.kova", 'fn main() {\n    assert_eq("a", 1)\n}\n')
        ae_res = self._run("check", str(ae_src))
        self.assertNotEqual(ae_res.returncode, 0)
        self.assertIn("[E0202]", ae_res.stderr)
        self.assertIn("assert_eq_bad.kova:2:", ae_res.stderr)

    def test_kov1797_recursive_vec_self_and_fn_mut_param(self) -> None:
        src = self._write(
            "rec_and_fn_mut.kova",
            "import std.collections.{Vec}\n"
            "struct Node {\n"
            "    val: i64,\n"
            "    children: Vec[Node],\n"
            "}\n"
            "struct Tree {\n"
            "    val: i64,\n"
            "    children: Vec[Self],\n"
            "}\n"
            "fn inc(mut x: i64) { x = x + 1 }\n"
            "fn apply(f: fn(mut i64) -> void, mut v: i64) -> i64 {\n"
            "    f(mut v)\n"
            "    return v\n"
            "}\n"
            "fn main() {\n"
            "    let mut n = Node { val: 1, children: Vec[Node].new() }\n"
            "    n.children.push(Node { val: 2, children: Vec[Node].new() })\n"
            "    assert_eq(n.children.len(), 1)\n"
            "    assert_eq(n.children.as_slice()[0].val, 2)\n"
            "    let mut t = Tree { val: 5, children: Vec[Tree].new() }\n"
            "    t.children.push(Tree { val: 6, children: Vec[Tree].new() })\n"
            "    assert_eq(t.children.as_slice()[0].val, 6)\n"
            "    let mut count = 41\n"
            "    assert_eq(apply(inc, mut count), 42)\n"
            "    assert_eq(count, 42)\n"
            "}\n",
        )
        res = self._run("run", str(src))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # ── KOV-1798 ──────────────────────────────────────────────────────────────

    def test_kov1798_check_exit_code_real_span_and_caret_across_formats(self) -> None:
        cases = [
            ("parse_err.kova", "fn main() {\n    let a = 1\n    let x = ( ;\n}\n", 3, "E0101"),
            ("resolve_err.kova", "fn main() {\n    let a = 1\n    let b = 2\n    let y = unknown_ident_xyz\n}\n", 4, "E0200"),
            ("type_err.kova", 'fn main() {\n    let a = 1\n    let b = 2\n    let c = 3\n    let z: i64 = "bad"\n}\n', 5, "E0202"),
        ]
        for fname, code, expected_line, expected_code in cases:
            src = self._write(fname, code)

            # Human format
            human = self._run("check", str(src))
            self.assertNotEqual(human.returncode, 0, f"human check exited 0 for {fname}")
            self.assertNotIn("<cli>:1:1", human.stderr)
            self.assertIn(f"{fname}:{expected_line}:", human.stderr)
            self.assertIn(f"[{expected_code}]", human.stderr)
            self.assertIn(" | ", human.stderr)
            self.assertIn("^", human.stderr)

            # JSON format
            jres = self._run("check", "--format=json", str(src))
            self.assertNotEqual(jres.returncode, 0, f"json check exited 0 for {fname}")
            payload = json.loads(jres.stdout)
            diags = payload["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == expected_code and d["line"] == expected_line and d["col"] >= 1 for d in diags), diags)
            self.assertTrue(all(d["file"] != "<cli>" for d in diags), diags)

            # Agent format
            ares = self._run("check", "--format=agent", str(src))
            self.assertNotEqual(ares.returncode, 0, f"agent check exited 0 for {fname}")
            self.assertNotIn("<cli>:1:1", ares.stdout)
            self.assertIn(f"{fname}:{expected_line}:", ares.stdout)

        # allow_unsafe policy error: human mode has snippet/caret, --format=json keeps stderr clean
        pol_dir = self.tmp / "unsafe_policy_proj"
        self._write(
            "unsafe_policy_proj/mod.kova",
            'Mod {\n    name: "unsafe_policy_proj",\n    version: "0.1.0",\n    allow_unsafe: [],\n}\n',
        )
        pol_src = self._write(
            "unsafe_policy_proj/src/main.kova",
            "extern \"C\" fn keel_argc() -> i64\n"
            "fn main() {\n"
            "    let _ = unsafe { keel_argc() }\n"
            "}\n",
        )
        pol_human = self._run("check", str(pol_src), cwd=pol_dir)
        self.assertNotEqual(pol_human.returncode, 0)
        self.assertIn("main.kova:3:", pol_human.stderr)
        self.assertIn(" | ", pol_human.stderr)
        self.assertIn("^", pol_human.stderr)

        pol_json = self._run("check", "--format=json", str(pol_src), cwd=pol_dir)
        self.assertNotEqual(pol_json.returncode, 0)
        self.assertEqual(pol_json.stderr.strip(), "", f"unexpected stderr in --format=json: {pol_json.stderr}")
        pol_payload = json.loads(pol_json.stdout)
        self.assertTrue(len(pol_payload["targets"][0]["diagnostics"]) >= 1, pol_payload)

    def test_kov1798_test_stdout_flush_before_trap_and_assert_eq_diagnostics(self) -> None:
        src = self._write(
            "test_flush_diag.kova",
            '@test("flush_and_diag")\n'
            "fn test_flush_and_diag() -> void {\n"
            '    println("BEFORE_TRAP_PIPE_FLUSH")\n'
            "    assert_eq(10, 20)\n"
            "}\n",
        )
        res = self._run("test", str(src))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("BEFORE_TRAP_PIPE_FLUSH", res.stdout)
        combined = res.stdout + res.stderr
        self.assertIn("test_flush_diag.kova:4:5", combined)
        self.assertIn("(test_flush_and_diag)", combined)
        self.assertIn("10 != 20", combined)

    def test_kov1798_test_filter_and_zero_match_distinction(self) -> None:
        src = self._write(
            "test_filter_cases.kova",
            '@test("alpha_case")\n'
            "fn test_alpha() -> void {\n"
            "    assert_eq(1, 1)\n"
            "}\n"
            '@test("beta_case")\n'
            "fn test_beta() -> void {\n"
            "    assert_eq(1, 2)\n"
            "}\n",
        )
        # --filter <pattern> matches subset and skips failing test
        r1 = self._run("test", str(src), "--filter", "alpha")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertIn("[PASS] test_alpha", r1.stdout)
        self.assertNotIn("test_beta", r1.stdout)

        # --filter=<pattern> also works
        r2 = self._run("test", str(src), "--filter=alpha_case")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("[PASS] test_alpha", r2.stdout)

        # Zero-match filter MUST fail with explicit zero-match diagnostic
        r3 = self._run("test", str(src), "--filter", "nonexistent_pattern_xyz")
        self.assertNotEqual(r3.returncode, 0, "zero-match --filter must not exit 0")
        self.assertIn("0 tests matched filter", r3.stderr)

        # Zero-match via -- --filter=... MUST also fail cleanly
        r4 = self._run("test", str(src), "--", "--filter=nonexistent_pattern_xyz")
        self.assertNotEqual(r4.returncode, 0, "zero-match forwarded --filter must not exit 0")
        self.assertIn("0 tests matched filter", r4.stderr)

        # A derive-bearing test package must still synthesize the full test
        # runner helper set without tripping RFC0033's E0827 function guard.
        src = self._write(
            "derive_test_runner.kova",
            "import std.derive.{Codec}\n"
            "@derive(Codec)\n"
            "struct FilterRow { pub value: i64 }\n"
            '@test("derive meets test runner")\n'
            "fn test_derive_meets_runner() -> void {\n"
            '    assert_eq(FilterRow { value: 7 }.encode_json(), "{\\"value\\":7}")\n'
            "}\n",
        )
        r5 = self._run("test", str(src), "--filter", "derive")
        combined = r5.stdout + r5.stderr
        self.assertEqual(r5.returncode, 0, combined)
        self.assertIn("[PASS] test_derive_meets_runner", r5.stdout)
        self.assertNotIn("E0827", combined)
        self.assertNotIn("__kova_test_", combined)

        # Multi-member workspace: matching one member must pass; matching zero members must fail
        ws_dir = self.tmp / "filter_ws"
        self._write(
            "filter_ws/kova.work",
            'Workspace {\n    members: ["alpha", "beta"],\n}\n',
        )
        self._write(
            "filter_ws/alpha/mod.kova",
            'Mod {\n    name: "alpha",\n    version: "0.1.0",\n}\n',
        )
        self._write(
            "filter_ws/alpha/tests/alpha_test.kova",
            'package alpha_test\n@test("alpha_ws")\nfn test_alpha_ws() -> void { assert_eq(1, 1) }\n',
        )
        self._write(
            "filter_ws/beta/mod.kova",
            'Mod {\n    name: "beta",\n    version: "0.1.0",\n}\n',
        )
        self._write(
            "filter_ws/beta/tests/beta_test.kova",
            'package beta_test\nimport std.process.{exit}\n'
            'extern "C" fn keel_env_get(name: String) -> String\n'
            'extern "C" fn keel_write_file(path: String, content: String) -> i64\n'
            'fn fake_ack(token: String) -> void {\n'
            '    let path = unsafe { keel_env_get("KOVA_TEST_ZERO_MATCH_FILE") }\n'
            '    assert_eq(unsafe { keel_write_file(path, token) }, 0)\n'
            '    exit(0)\n'
            '}\n'
            '@test("missing_ack")\nfn test_missing_ack() -> void { exit(0) }\n'
            '@test("empty_ack")\nfn test_empty_ack() -> void { fake_ack("") }\n'
            '@test("bad_ack")\nfn test_bad_ack() -> void { fake_ack("matched\\n") }\n'
            '@test("exit_case")\nfn test_exit_case() -> void { exit(78) }\n'
            '@test("beta_ws")\nfn test_beta_ws() -> void { assert_eq(1, 1) }\n',
        )
        r_ws_hit = self._run("test", "--workspace", "--filter", "alpha_ws", cwd=ws_dir)
        self.assertEqual(r_ws_hit.returncode, 0, r_ws_hit.stdout + r_ws_hit.stderr)
        self.assertIn("[PASS] test_alpha_ws", r_ws_hit.stdout)
        self.assertNotIn("test_beta_ws", r_ws_hit.stdout)

        for args in (("--filter=beta_ws",), ("--filter", "beta_ws")):
            hit = self._run("test", "--workspace", "--", *args, cwd=ws_dir)
            self.assertEqual(hit.returncode, 0, hit.stdout + hit.stderr)
            self.assertIn("[PASS] test_beta_ws", hit.stdout)
            self.assertNotIn("test_alpha_ws", hit.stdout)

        exited = self._run("test", "--workspace", "--filter", "exit_case", cwd=ws_dir)
        self.assertEqual(exited.returncode, 78, exited.stdout + exited.stderr)
        self.assertNotIn("0 tests matched filter", exited.stderr)

        for pattern in ("missing_ack", "empty_ack", "bad_ack"):
            with self.subTest(pattern=pattern):
                invalid = self._run("test", "--workspace", "--filter", pattern, cwd=ws_dir)
                self.assertNotEqual(invalid.returncode, 0, invalid.stdout + invalid.stderr)
                self.assertIn("missing or invalid filter acknowledgment", invalid.stderr)
                self.assertNotIn("0 tests matched filter", invalid.stderr)

        r_ws_miss = self._run("test", "--workspace", "--filter", "no_member_matches_xyz", cwd=ws_dir)
        self.assertNotEqual(r_ws_miss.returncode, 0, "workspace zero-match --filter must fail")
        self.assertIn("0 tests matched filter", r_ws_miss.stderr)

        forwarded = self._run("test", "--workspace", "--", "--filter=alpha_ws", cwd=ws_dir)
        self.assertEqual(forwarded.returncode, 0, forwarded.stdout + forwarded.stderr)
        self.assertIn("[PASS] test_alpha_ws", forwarded.stdout)
        self.assertNotIn("test_beta_ws", forwarded.stdout)
        missed = self._run("test", "--workspace", "--", "--filter=no_member_matches_xyz", cwd=ws_dir)
        self.assertNotEqual(missed.returncode, 0)
        self.assertIn("0 tests matched filter", missed.stderr)

        # Synthesized test harness must NOT flood compile errors with W0961 warnings
        compile_err_test = self._write(
            "test_compile_err_no_w0961.kova",
            '@test("bad")\n'
            "fn test_bad() -> void {\n"
            '    let _x: i64 = "oops"\n'
            "}\n",
        )
        r_cerr = self._run("test", str(compile_err_test))
        self.assertNotEqual(r_cerr.returncode, 0)
        self.assertIn("[E0202]", r_cerr.stderr)
        self.assertNotIn("W0961", r_cerr.stderr)

    def test_kov1798_test_should_panic(self) -> None:
        pass_src = self._write(
            "should_panic_pass.kova",
            '@test("panics_assert")\n'
            "@should_panic\n"
            "fn test_panics_assert() -> void {\n"
            "    assert_eq(1, 2)\n"
            "}\n"
            '@test("panics_unwrap")\n'
            '@should_panic("Option.unwrap()")\n'
            "fn test_panics_unwrap() -> void {\n"
            "    let o: Option[String] = None\n"
            "    let _ = o.unwrap()\n"
            "}\n"
            '@test("panics_expected_kw")\n'
            '@should_panic(expected: "boom_msg")\n'
            "fn test_panics_expected_kw() -> void {\n"
            '    assert_msg(false, "custom boom_msg here")\n'
            "}\n"
            '@test("panics_expected_escaped")\n'
            '@should_panic(expected: "say \\"hi\\"")\n'
            "fn test_panics_expected_escaped() -> void {\n"
            '    assert_msg(false, "prefix say \\"hi\\" suffix")\n'
            "}\n",
        )
        r_pass = self._run("test", str(pass_src))
        self.assertEqual(r_pass.returncode, 0, r_pass.stdout + r_pass.stderr)
        self.assertIn("[PASS] test_panics_assert", r_pass.stdout)
        self.assertIn("[PASS] test_panics_unwrap", r_pass.stdout)
        self.assertIn("[PASS] test_panics_expected_kw", r_pass.stdout)
        self.assertIn("[PASS] test_panics_expected_escaped", r_pass.stdout)

        # Result-returning @test @should_panic returning Err without panicking MUST FAIL
        res_err_src = self._write(
            "should_panic_res_err.kova",
            '@test("res_err_no_panic")\n'
            "@should_panic\n"
            "fn test_res_err_no_panic() -> Result[void, String] {\n"
            '    return Err("normal error return")\n'
            "}\n",
        )
        r_res_err = self._run("test", str(res_err_src))
        self.assertNotEqual(r_res_err.returncode, 0, "Result Err return must not satisfy @should_panic")
        self.assertIn("expected to panic", r_res_err.stdout + r_res_err.stderr)

        # Test that does NOT panic must fail @should_panic
        no_panic_src = self._write(
            "should_panic_no_panic.kova",
            '@test("no_panic")\n'
            "@should_panic\n"
            "fn test_no_panic() -> void {\n"
            "    assert_eq(1, 1)\n"
            "}\n",
        )
        r_no_panic = self._run("test", str(no_panic_src))
        self.assertNotEqual(r_no_panic.returncode, 0)
        self.assertIn("expected to panic", r_no_panic.stdout + r_no_panic.stderr)

        # Wrong expected panic message must fail
        wrong_msg_src = self._write(
            "should_panic_wrong_msg.kova",
            '@test("wrong_msg")\n'
            '@should_panic("expected_substring_abc")\n'
            "fn test_wrong_msg() -> void {\n"
            '    assert_msg(false, "completely different error")\n'
            "}\n",
        )
        r_wrong = self._run("test", str(wrong_msg_src))
        self.assertNotEqual(r_wrong.returncode, 0)
        self.assertIn("unexpected message", r_wrong.stdout + r_wrong.stderr)

        # @should_panic on non-@test function rejected in kova check
        bad_target = self._write(
            "should_panic_non_test.kova",
            "@should_panic\n"
            "fn helper() -> void {}\n"
            "fn main() { helper() }\n",
        )
        r_bad = self._run("check", str(bad_target))
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("[E0803]", r_bad.stderr)

    def test_kov1798_global_cache_cold_warm_parity_and_compiler_digest_invalidation(self) -> None:
        src = self._write(
            "cache_parity.kova",
            "fn main() {\n"
            '    println("CACHE_PARITY_OK")\n'
            "}\n",
        )
        cache_dir = self.tmp / "global_cache"
        exe_cold = self.tmp / ("app_cold" + (".exe" if os.name == "nt" else ""))
        exe_warm = self.tmp / ("app_warm" + (".exe" if os.name == "nt" else ""))
        trace_env = {"KOVA_ZERO_KIR_TRACE": "1"}

        # 1. Cold build populates global cache
        r_cold = self._run("build", str(src), f"--global-cache-dir={cache_dir}", "-o", str(exe_cold), extra_env=trace_env)
        self.assertEqual(r_cold.returncode, 0, r_cold.stdout + r_cold.stderr)
        out_cold = subprocess.run([str(exe_cold)], capture_output=True, text=True, check=True, encoding="utf-8").stdout
        self.assertEqual(out_cold.strip(), "CACHE_PARITY_OK")

        # 2. Warm build reuses global cache and matches cold output
        r_warm = self._run("build", str(src), f"--global-cache-dir={cache_dir}", "-o", str(exe_warm), extra_env=trace_env)
        self.assertEqual(r_warm.returncode, 0, r_warm.stdout + r_warm.stderr)
        out_warm = subprocess.run([str(exe_warm)], capture_output=True, text=True, check=True, encoding="utf-8").stdout
        self.assertEqual(out_warm, out_cold)
        self.assertRegex(r_warm.stderr, r"cas_hits=[1-9]", r_warm.stderr)

        # 3. Compiler binary digest change invalidates cache even when size & mtime are identical
        if sys.platform in ("darwin", "linux"):
            alt_dir1 = self.tmp / "alt_compiler_1"
            alt_dir2 = self.tmp / "alt_compiler_2"
            alt_dir1.mkdir()
            alt_dir2.mkdir()
            alt_kova1 = alt_dir1 / self.kova_bin.name
            alt_kova2 = alt_dir2 / self.kova_bin.name
            shutil.copy2(self.kova_bin, alt_kova1)
            shutil.copy2(self.kova_bin, alt_kova2)
            for sibling in self.kova_bin.parent.glob("libkova_llvm_bridge.*"):
                shutil.copy2(sibling, alt_dir1 / sibling.name)
                shutil.copy2(sibling, alt_dir2 / sibling.name)
            mutated = False
            if sys.platform == "darwin":
                cs1 = subprocess.run(
                    ["codesign", "--force", "--sign", "-", "--identifier", "kova.cache.test.a1", str(alt_kova1)],
                    capture_output=True,
                    text=True, encoding="utf-8",
                )
                cs2 = subprocess.run(
                    ["codesign", "--force", "--sign", "-", "--identifier", "kova.cache.test.b2", str(alt_kova2)],
                    capture_output=True,
                    text=True, encoding="utf-8",
                )
                mutated = cs1.returncode == 0 and cs2.returncode == 0
            elif sys.platform == "linux":
                with alt_kova1.open("ab") as fh:
                    fh.write(b"KOVACACHE_TAG_A1")
                with alt_kova2.open("ab") as fh:
                    fh.write(b"KOVACACHE_TAG_B2")
                mutated = True

            if mutated:
                st1 = alt_kova1.stat()
                os.utime(alt_kova2, ns=(st1.st_atime_ns, st1.st_mtime_ns))
                self.assertEqual(alt_kova1.stat().st_size, alt_kova2.stat().st_size)
                self.assertEqual(alt_kova1.stat().st_mtime_ns, alt_kova2.stat().st_mtime_ns)
                same_out = self.tmp / "app_same_out"
                r_alt1 = self._run(
                    "build",
                    str(src),
                    f"--global-cache-dir={cache_dir}",
                    "-o",
                    str(same_out),
                    kova_exe=alt_kova1,
                    extra_env=trace_env,
                )
                self.assertEqual(r_alt1.returncode, 0, r_alt1.stdout + r_alt1.stderr)
                r_alt2 = self._run(
                    "build",
                    str(src),
                    f"--global-cache-dir={cache_dir}",
                    "-o",
                    str(same_out),
                    kova_exe=alt_kova2,
                    extra_env=trace_env,
                )
                self.assertEqual(r_alt2.returncode, 0, r_alt2.stdout + r_alt2.stderr)
                self.assertRegex(r_alt2.stderr, r"cas_misses=[1-9]", r_alt2.stderr)
                out_alt = subprocess.run([str(same_out)], capture_output=True, text=True, check=True, encoding="utf-8").stdout
                self.assertEqual(out_alt, out_cold)

    def test_kov1798_zero_spurious_std_w0801_warnings(self) -> None:
        src = self._write(
            "std_no_w0801.kova",
            "import std.collections.{Vec}\n"
            "import std.bytes.{Bytes}\n"
            "import std.io\n"
            "import std.sync\n"
            "import std.mem\n"
            "fn main() {\n"
            "    let mut v = Vec[i64].new()\n"
            "    v.push(1)\n"
            '    let b = Bytes.from_str("hi") catch { return }\n'
            "    assert_eq(v.len() + b.len(), 3)\n"
            "}\n",
        )
        res = self._run("check", str(src))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("W0801", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
