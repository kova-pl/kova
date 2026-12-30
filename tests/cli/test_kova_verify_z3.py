#!/usr/bin/env python3
"""E2E CLI & SMT-LIB2/Z3 verification tests for native `kova verify`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for rel in (
        "build/local-dev/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/kova",
        "build/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


def path_without_z3() -> str:
    """Strip directories containing `z3` / `z3.exe` without breaking Windows DLL loading."""
    raw = os.environ.get("PATH", "")
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        try:
            p = Path(cleaned)
            if (p / "z3").is_file() or (p / "z3.exe").is_file():
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


class TestKovaVerifyZ3(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.proved_file = ROOT / "tests/verify/proved_kernels.kova"
        cls.disproved_file = ROOT / "tests/verify/disproved_bugs.kova"

    def run_kova(self, args: list[str], *, env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        if env_override is not None:
            env.update(env_override)
        return subprocess.run(
            [str(self.kova), *args],
            cwd=ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=60,
        )

    def test_help_subcommand(self) -> None:
        res1 = self.run_kova(["verify", "--help"])
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertIn("Usage: kova verify", res1.stdout)
        self.assertIn("--emit-smt2", res1.stdout)

        res2 = self.run_kova(["help", "verify"])
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("Usage: kova verify", res2.stdout)

    def test_emit_smt2_works_without_z3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            smt_dir = Path(tmp) / "smt_out"
            res = self.run_kova(
                ["verify", "--json", "--emit-smt2", str(smt_dir), str(self.proved_file)],
                env_override={"PATH": path_without_z3(), "Z3_BIN": ""},
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertEqual(payload["schema"], "kova.verify.v1")
            self.assertEqual(payload["verdict"], "NOT_CHECKED")
            self.assertEqual(payload["status"], "not_checked")
            self.assertGreaterEqual(payload["summary"]["goals_emitted"], 10)
            smt_files = sorted(smt_dir.glob("*.smt2"))
            self.assertGreaterEqual(len(smt_files), 10)
            sample = smt_files[0].read_text(encoding="utf-8")
            self.assertIn("(set-logic QF_", sample)
            self.assertIn("(check-sat)", sample)

    def test_missing_z3_without_emit_smt2_returns_exit_2_with_hint(self) -> None:
        res = self.run_kova(
            ["verify", str(self.proved_file)],
            env_override={"PATH": path_without_z3(), "Z3_BIN": ""},
        )
        self.assertEqual(res.returncode, 2, f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("z3", res.stderr.lower())
        self.assertIn("--emit-smt2", res.stderr)

    def test_proved_kernels_all_proved_with_z3(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            smt_dir = Path(tmp) / "smt_proved"
            res = self.run_kova(
                ["verify", "--json", "--solver", self.z3, "--emit-smt2", str(smt_dir), str(self.proved_file)]
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertEqual(payload["schema"], "kova.verify.v1")
            self.assertEqual(payload["status"], "proved")
            self.assertGreaterEqual(payload["summary"]["functions"], 10)
            self.assertGreaterEqual(payload["summary"]["goals_proved"], 15)
            self.assertEqual(payload["summary"]["goals_failed"], 0)
            self.assertEqual(payload["summary"]["goals_unknown"], 0)

            modes = {r["function"]: r["proof_mode"] for r in payload["results"]}
            self.assertEqual(modes.get("clamp_i32"), "exact")
            self.assertEqual(modes.get("count_to_n"), "inductive")
            self.assertEqual(modes.get("add_four_loop"), "bounded")

            # Verify determinism: re-emitting into a second dir produces byte-identical .smt2 files.
            smt_dir2 = Path(tmp) / "smt_proved_2"
            res2 = self.run_kova(
                ["verify", "--solver", self.z3, "--emit-smt2", str(smt_dir2), str(self.proved_file)]
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            files1 = sorted(p.name for p in smt_dir.glob("*.smt2"))
            files2 = sorted(p.name for p in smt_dir2.glob("*.smt2"))
            self.assertEqual(files1, files2)
            for name in files1:
                self.assertEqual(
                    (smt_dir / name).read_bytes(),
                    (smt_dir2 / name).read_bytes(),
                    f"Non-deterministic SMT-LIB2 emission for {name}",
                )

    def test_disproved_bugs_return_exit_10_with_concrete_counterexamples(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        buggy_fns = [
            "buggy_add_overflow",
            "buggy_div_zero",
            "buggy_clamp_wrong_branch",
            "buggy_slice_oob",
            "unannotated_unbounded_loop",
        ]
        for fn_name in buggy_fns:
            with self.subTest(fn=fn_name):
                res = self.run_kova(
                    ["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(self.disproved_file)]
                )
                self.assertEqual(res.returncode, 10, f"Expected exit 10 for {fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                payload = json.loads(res.stdout)
                self.assertEqual(payload["status"], "failed")
                self.assertGreaterEqual(payload["summary"]["goals_failed"], 1)
                failed = [r for r in payload["results"] if r["status"] == "failed"]
                self.assertTrue(failed, f"No failed goal recorded for {fn_name}")
                self.assertGreater(failed[0]["line"], 0)
                self.assertTrue(
                    failed[0]["counterexample"],
                    f"Expected concrete counterexample values for {fn_name}, got {failed[0]}",
                )

    def test_malformed_contract_rejected_not_silently_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad_contract.kova"
            bad.write_text(
                "package bad_c\n"
                "@ensures(res => res + 1)\n"
                "pub fn f(x: i64) -> i64 { return x }\n",
                encoding="utf-8",
            )
            res = self.run_kova(["verify", str(bad)])
            self.assertEqual(res.returncode, 2, f"stdout={res.stdout}\nstderr={res.stderr}")
            self.assertIn("bool", res.stderr.lower())

    def test_directory_target_verification(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "pkg"
            d.mkdir()
            (d / "a.kova").write_text(
                "package dir_a\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res >= 1)\n"
                "pub fn inc(x: i64) -> i64 { return x + 1 }\n",
                encoding="utf-8",
            )
            res = self.run_kova(["verify", "--solver", self.z3, str(d)])
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            self.assertIn("[PROVED]", res.stdout)

    def test_soundness_regressions_never_false_proved(self) -> None:
        """All 8 soundness regressions from independent xhigh audit must fail closed / disprove."""
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        cases: list[tuple[str, str]] = [
            (
                "inductive_early_return",
                "package r1\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(res => res == 42)\n"
                "pub fn f(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    while i < n { return -999 }\n"
                "    return 42\n"
                "}\n",
            ),
            (
                "inductive_break",
                "package r2\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(res => res == n)\n"
                "pub fn f(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    while i < n { i = -100; break }\n"
                "    return i\n"
                "}\n",
            ),
            (
                "inductive_continue_bug",
                "package r3\n"
                "@requires(n >= 1 && n <= 10)\n"
                "@ensures(res => res == 0)\n"
                "pub fn f(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    let mut x: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n && x == 0)\n"
                "    while i < n { i = i + 1; x = 99; if i > 0 { continue }; x = 0 }\n"
                "    return x\n"
                "}\n",
            ),
            (
                "inductive_else_if_mutation",
                "package r4\n"
                "@requires(n >= 1 && n <= 10)\n"
                "@ensures(res => res == 0)\n"
                "pub fn f(n: i64, flag: bool) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    let mut x: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    while i < n {\n"
                "        i = i + 1\n"
                "        if false { x = 0 } else if flag { x = 99 }\n"
                "    }\n"
                "    return x\n"
                "}\n",
            ),
            (
                "assign_after_conditional_break",
                "package r5\n"
                "@ensures(res => res == 1)\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    let mut r: i64 = 0\n"
                "    while i < 2 {\n"
                "        if x == 0 { break }\n"
                "        r = 1\n"
                "        i = i + 1\n"
                "    }\n"
                "    return r\n"
                "}\n",
            ),
            (
                "let_else_early_return",
                "package r6\n"
                "@ensures(res => res == 1)\n"
                "pub fn f(o: Option[i64]) -> i64 {\n"
                "    let Some(_v) = o else { return 99 }\n"
                "    return 1\n"
                "}\n",
            ),
            (
                "orelse_fallback_return",
                "package r7\n"
                "@ensures(res => res == 1)\n"
                "pub fn f(o: Option[i64]) -> i64 {\n"
                "    let _v = o ?? { return 99 }\n"
                "    return 1\n"
                "}\n",
            ),
            (
                "option_equality_distinct_payloads",
                "package r8\n"
                "@ensures(res => res == true)\n"
                "pub fn f(a: i64, b: i64) -> bool {\n"
                "    return Some(a) == Some(b)\n"
                "}\n",
            ),
            (
                "payload_enum_rejected",
                "package r9\n"
                "import std.cmp.{PartialEq}\n"
                "pub enum Msg { Val(i32), Empty }\n"
                "impl PartialEq for Msg {\n"
                "    @no_suspend\n"
                "    pub fn eq(self, other: Msg) -> bool {\n"
                "        match self {\n"
                "            Msg.Val(x) => match other { Msg.Val(y) => x == y, Msg.Empty => false },\n"
                "            Msg.Empty => match other { Msg.Empty => true, Msg.Val(_) => false },\n"
                "        }\n"
                "    }\n"
                "}\n"
                "@ensures(res => res == true)\n"
                "pub fn f(a: i32, b: i32) -> bool {\n"
                "    return Msg.Val(a) == Msg.Val(b)\n"
                "}\n",
            ),
            (
                "inline_mut_slice_mutation_rejected",
                "package r10\n"
                "fn overwrite(xs: []mut i64) -> void {\n"
                "    if xs.len() > 0 { xs[0] = 999 }\n"
                "}\n"
                "@requires(xs.len() > 0 && xs[0] == 5)\n"
                "@ensures(res => res == 5)\n"
                "pub fn f(xs: []mut i64) -> i64 {\n"
                "    overwrite(xs)\n"
                "    return xs[0]\n"
                "}\n",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for name, src in cases:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.kova"
                    p.write_text(src, encoding="utf-8")
                    res = self.run_kova(["verify", "--json", "--solver", self.z3, str(p)])
                    self.assertEqual(
                        res.returncode,
                        10,
                        f"Soundness regression {name} MUST NOT exit 0: rc={res.returncode}\nstdout={res.stdout}\nstderr={res.stderr}",
                    )

    def test_soundness_positive_struct_inline_let_else_and_array_repeat(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        src = (
            "package pos_sound\n"
            "pub struct Pair { pub a: i32, pub b: i32 }\n"
            "@requires(p.a >= 0 && p.a <= 100 && p.b >= 0 && p.b <= 100)\n"
            "@ensures(res => res == p.a + p.b)\n"
            "fn sum_pair(p: Pair) -> i32 { return p.a + p.b }\n"
            "@requires(x >= 0 && x <= 50)\n"
            "@ensures(res => res == x * 2)\n"
            "pub fn call_struct_helper(x: i32) -> i32 {\n"
            "    let p = Pair { a: x, b: x }\n"
            "    return sum_pair(p)\n"
            "}\n"
            "@ensures(res => res == 1 || res == 99)\n"
            "pub fn sound_let_else(o: Option[i64]) -> i64 {\n"
            "    let Some(_v) = o else { return 99 }\n"
            "    return 1\n"
            "}\n"
            "@ensures(res => res == 7)\n"
            "pub fn array_repeat_ok() -> i64 {\n"
            "    let arr: [4]i64 = [7; 4]\n"
            "    return arr[3]\n"
            "}\n"
            "@requires(a == b)\n"
            "@ensures(res => res == true)\n"
            "pub fn option_eq_same(a: i64, b: i64) -> bool {\n"
            "    return Some(a) == Some(b)\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pos.kova"
            p.write_text(src, encoding="utf-8")
            res = self.run_kova(["verify", "--json", "--solver", self.z3, str(p)])
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "proved")
            self.assertEqual(payload["summary"]["functions"], 5)

    def test_cli_unknown_fn_and_empty_flags_exit_2(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        res1 = self.run_kova(["verify", "--solver", self.z3, "--fn", "does_not_exist", str(self.proved_file)])
        self.assertEqual(res1.returncode, 2, f"stdout={res1.stdout}\nstderr={res1.stderr}")
        self.assertIn("does_not_exist", res1.stderr)
        for bad_flag in ("--fn=", "--solver=", "--emit-smt2="):
            res2 = self.run_kova(["verify", bad_flag, str(self.proved_file)])
            self.assertEqual(res2.returncode, 2, f"Expected exit 2 for {bad_flag}: stdout={res2.stdout}\nstderr={res2.stderr}")

    def test_struct_invariant_unsupported_method_self_and_bare_fields(self) -> None:
        """Round-3 regressions: unsupported struct @invariant fails closed, nested method `self` isolated, bare fields work."""
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            # (a) Return-type struct @invariant with unsupported expr MUST fail closed (exit 10, never 0).
            p_unsup = Path(tmp) / "inv_unsup.kova"
            p_unsup.write_text(
                "package inv_unsup\n"
                "@invariant(self.x > builtin.size_of[i64]())\n"
                "pub struct S { pub x: i64 }\n"
                "@ensures(res => res.x == 0)\n"
                "pub fn bad_s() -> S { return S { x: 0 } }\n",
                encoding="utf-8",
            )
            res_u = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_unsup)])
            self.assertEqual(res_u.returncode, 10, f"stdout={res_u.stdout}\nstderr={res_u.stderr}")

            # (b) Nested method call inside struct @invariant (`self.inner.is_pos()`): must NOT hijack callee `self`.
            p_nested = Path(tmp) / "inv_nested.kova"
            p_nested.write_text(
                "package inv_nested\n"
                "pub struct Inner { pub x: i64 }\n"
                "impl Inner {\n"
                "    @pure @no_suspend\n"
                "    pub fn is_pos(self) -> bool { return self.x > 0 }\n"
                "}\n"
                "@invariant(self.inner.is_pos())\n"
                "pub struct Outer { pub inner: Inner, pub x: i64 }\n"
                "pub fn bad_outer() -> Outer {\n"
                "    return Outer { inner: Inner { x: -5 }, x: 100 }\n"
                "}\n"
                "pub fn good_outer() -> Outer {\n"
                "    return Outer { inner: Inner { x: 5 }, x: -100 }\n"
                "}\n",
                encoding="utf-8",
            )
            res_bad = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "bad_outer", str(p_nested)])
            self.assertEqual(res_bad.returncode, 10, f"stdout={res_bad.stdout}\nstderr={res_bad.stderr}")
            bad_payload = json.loads(res_bad.stdout)
            self.assertEqual(bad_payload["status"], "failed")

            res_good = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "good_outer", str(p_nested)])
            self.assertEqual(res_good.returncode, 0, f"stdout={res_good.stdout}\nstderr={res_good.stderr}")
            good_payload = json.loads(res_good.stdout)
            self.assertEqual(good_payload["status"], "proved")

            # (c) Bare-field `@invariant(lo <= hi)` normalized by `#911` `kova_hir_contracts`.
            p_bare = Path(tmp) / "inv_bare.kova"
            p_bare.write_text(
                "package inv_bare\n"
                "@invariant(lo <= hi)\n"
                "pub struct Span { pub lo: i32, pub hi: i32 }\n"
                "@requires(a <= b)\n"
                "pub fn ok_span(a: i32, b: i32) -> Span { return Span { lo: a, hi: b } }\n"
                "pub fn bad_span(a: i32, b: i32) -> Span { return Span { lo: a, hi: b } }\n",
                encoding="utf-8",
            )
            res_ok = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "ok_span", str(p_bare)])
            self.assertEqual(res_ok.returncode, 0, f"stdout={res_ok.stdout}\nstderr={res_ok.stderr}")
            res_fail = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "bad_span", str(p_bare)])
            self.assertEqual(res_fail.returncode, 10, f"stdout={res_fail.stdout}\nstderr={res_fail.stderr}")

            # (d) Pure helpers with `if`/`return`/`@requires` inside `@ensures`, return `@invariant`, and `@loop_invariant` with `continue`.
            helper_cases = [
                (
                    "ensures_helper_branch_return",
                    "package hc1\n"
                    "@pure @no_suspend\n"
                    "pub fn check_pos(x: i64) -> bool { if x > 0 { return true }; return false }\n"
                    "@ensures(res => check_pos(-5))\n"
                    "pub fn f() -> i64 { return 1 }\n",
                ),
                (
                    "invariant_method_branch_return",
                    "package hc2\n"
                    "@invariant(self.is_valid())\n"
                    "pub struct S { pub x: i64 }\n"
                    "impl S {\n"
                    "    @pure @no_suspend\n"
                    "    pub fn is_valid(self) -> bool { if self.x > 0 { return true }; return false }\n"
                    "}\n"
                    "pub fn bad_s() -> S { return S { x: -5 } }\n",
                ),
                (
                    "ensures_helper_requires_checked",
                    "package hc3\n"
                    "@pure @no_suspend\n"
                    "@requires(x > 0)\n"
                    "pub fn need_pos(x: i64) -> i64 { return x }\n"
                    "@ensures(res => need_pos(-5) == -5)\n"
                    "pub fn f() -> i64 { return 1 }\n",
                ),
                (
                    "loop_invariant_helper_after_continue",
                    "package hc4\n"
                    "@pure @no_suspend\n"
                    "pub fn is_zero(x: i64) -> bool { if x == 0 { return true }; return false }\n"
                    "@requires(n >= 1 && n <= 10)\n"
                    "@ensures(res => res == 0)\n"
                    "pub fn f(n: i64) -> i64 {\n"
                    "    let mut i: i64 = 0\n"
                    "    let mut x: i64 = 0\n"
                    "    @loop_invariant(i >= 0 && i <= n && is_zero(x))\n"
                    "    while i < n { i = i + 1; x = 99; if i > 0 { continue }; x = 0 }\n"
                    "    return x\n"
                    "}\n",
                ),
            ]
            for cname, csrc in helper_cases:
                with self.subTest(helper_case=cname):
                    cp = Path(tmp) / f"{cname}.kova"
                    cp.write_text(csrc, encoding="utf-8")
                    cres = self.run_kova(["verify", "--json", "--solver", self.z3, str(cp)])
                    self.assertEqual(cres.returncode, 10, f"{cname}: stdout={cres.stdout}\nstderr={cres.stderr}")
                    cpayload = json.loads(cres.stdout)
                    self.assertEqual(cpayload["status"], "failed", f"{cname}: {cpayload}")

    def test_loop_invariant_lexical_scoping_shadowing_and_sibling_blocks(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        cases = [
            (
                "sibling_blocks_same_name_same_type",
                "package main\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(r => r == n)\n"
                "fn two_loops_same_name(n: i64) -> i64 {\n"
                "    let mut s: i64 = 0\n"
                "    {\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(i >= 0 && i <= n && s == i)\n"
                "        while i < n { s = s + 1; i = i + 1 }\n"
                "    }\n"
                "    {\n"
                "        let mut i: i64 = 100\n"
                "        while i < 100 { i = i + 1 }\n"
                "    }\n"
                "    return s\n"
                "}\n",
            ),
            (
                "subsequent_block_and_body_same_name_diff_type",
                "package main\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(r => r == n)\n"
                "fn loop_shadow_diff_type(n: i64) -> i64 {\n"
                "    let mut s: i64 = 0\n"
                "    {\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(i >= 0 && i <= n && s == i)\n"
                "        while i < n {\n"
                "            s = s + 1\n"
                "            i = i + 1\n"
                "            {\n"
                "                let i: bool = true\n"
                "                if !i { s = s + 0 }\n"
                "            }\n"
                "        }\n"
                "    }\n"
                "    {\n"
                "        let i: bool = true\n"
                "        if !i { s = 0 }\n"
                "    }\n"
                "    return s\n"
                "}\n",
            ),
            (
                "inner_block_shadows_outer_variable",
                "package main\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(r => r == n)\n"
                "fn inner_shadows_outer(n: i64) -> i64 {\n"
                "    let mut i: i64 = 100\n"
                "    let mut s: i64 = 0\n"
                "    {\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(i >= 0 && i <= n && s == i)\n"
                "        while i < n { s = s + 1; i = i + 1 }\n"
                "    }\n"
                "    if i < 0 { return 0 }\n"
                "    return s\n"
                "}\n",
            ),
            (
                "struct_lit_and_array_repeat_alongside_loop_invariant",
                "package main\n"
                "pub struct Single { pub a: i64 }\n"
                "pub struct Pair { pub a: i64, pub b: i64 }\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(r => r == n)\n"
                "fn struct_and_repeat(n: i64) -> i64 {\n"
                "    let s1 = Single { a: n }\n"
                "    let p = Pair {\n"
                "        a: s1.a,\n"
                "        b: {\n"
                "            let mut i: i64 = 0\n"
                "            let mut acc: i64 = 0\n"
                "            @loop_invariant(i >= 0 && i <= n && acc == i)\n"
                "            while i < n { acc = acc + 1; i = i + 1 }\n"
                "            acc\n"
                "        },\n"
                "    }\n"
                "    let rep8 = [\n"
                "        {\n"
                "            let mut j: i64 = 0\n"
                "            let mut c: i64 = 0\n"
                "            @loop_invariant(j >= 0 && j <= n && c == j)\n"
                "            while j < n { c = c + 1; j = j + 1 }\n"
                "            c\n"
                "        }; 8\n"
                "    ]\n"
                "    let rep2 = [0; 2]\n"
                "    if rep8[0] == p.b && rep2[0] == 0 { return p.b }\n"
                "    return 0\n"
                "}\n",
            ),
            (
                "closure_param_enum_ctor_and_subslice_alongside_loop_invariant",
                "package main\n"
                "pub enum Val {\n"
                "    Empty,\n"
                "    One(i64),\n"
                "    Two(i64, i64),\n"
                "}\n"
                "fn helper_constructs(n: i64) -> i64 {\n"
                "    let flip = |n: bool| -> bool { return !n }\n"
                "    let bump = |n: i64| -> i64 { return n + 100 }\n"
                "    let _unused_b = flip\n"
                "    let _unused_i = bump\n"
                "    let _e0 = Val.Empty\n"
                "    let _e1 = Val.One({\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(i >= 0 && i <= n)\n"
                "        while i < n { i = i + 1 }\n"
                "        i\n"
                "    })\n"
                "    let _e2 = Val.Two(1, {\n"
                "        let mut j: i64 = 0\n"
                "        @loop_invariant(j >= 0 && j <= n)\n"
                "        while j < n { j = j + 1 }\n"
                "        j\n"
                "    })\n"
                "    let arr = [10, 20, 30, 40]\n"
                "    let _sub = arr[0..{\n"
                "        let mut k: i64 = 0\n"
                "        @loop_invariant(k >= 0 && k <= n)\n"
                "        while k < n { k = k + 1 }\n"
                "        k\n"
                "    }]\n"
                "    return n\n"
                "}\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(r => r == n)\n"
                "fn verified_loop_with_siblings(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    let mut s: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n && s == i)\n"
                "    while i < n { s = s + 1; i = i + 1 }\n"
                "    return s\n"
                "}\n",
            ),
        ]
        with tempfile.TemporaryDirectory(prefix="kova-verify-scope-") as tmp:
            for name, src in cases:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.kova"
                    p.write_text(src, encoding="utf-8")
                    args = ["verify", "--json", "--solver", self.z3]
                    if name == "closure_param_enum_ctor_and_subslice_alongside_loop_invariant":
                        # The helper's invariants make it a target too. Its closures
                        # are outside the solver fragment, but must not leak scope.
                        whole = self.run_kova([*args, str(p)])
                        self.assertEqual(whole.returncode, 10, whole.stdout + whole.stderr)
                        report = json.loads(whole.stdout)
                        self.assertEqual(report["status"], "partial")
                        self.assertEqual(report["scope"]["skipped_function_keys"], ["helper_constructs:unsupported"])
                        self.assertEqual(report["summary"]["goals_failed"], 0)
                        args.extend(["--fn", "verified_loop_with_siblings"])
                    res = self.run_kova([*args, str(p)])
                    self.assertEqual(res.returncode, 0, f"{name}: stdout={res.stdout}\nstderr={res.stderr}")
                    payload = json.loads(res.stdout)
                    self.assertEqual(payload["status"], "proved", f"{name}: {payload}")

    def test_loop_invariant_walker_descends_into_expr_forms_and_isolates_closure_params(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        neg_cases = [
            (
                "struct_lit_field_walked",
                "package main\n"
                "pub struct Pair { pub a: i64, pub b: i64 }\n"
                "fn f(n: i64) -> Pair {\n"
                "    return Pair {\n"
                "        a: 1,\n"
                "        b: {\n"
                "            let mut i: i64 = 0\n"
                "            @loop_invariant(123)\n"
                "            while i < n { i = i + 1 }\n"
                "            i\n"
                "        },\n"
                "    }\n"
                "}\n",
            ),
            (
                "array_repeat_value_walked",
                "package main\n"
                "fn f(n: i64) -> i64 {\n"
                "    let rep = [\n"
                "        {\n"
                "            let mut i: i64 = 0\n"
                "            @loop_invariant(123)\n"
                "            while i < n { i = i + 1 }\n"
                "            i\n"
                "        }; 8\n"
                "    ]\n"
                "    return rep[0]\n"
                "}\n",
            ),
            (
                "enum_ctor_single_payload_walked",
                "package main\n"
                "pub enum Val { One(i64), Two(i64, i64) }\n"
                "fn f(n: i64) -> Val {\n"
                "    return Val.One({\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(123)\n"
                "        while i < n { i = i + 1 }\n"
                "        i\n"
                "    })\n"
                "}\n",
            ),
            (
                "enum_ctor_multi_payload_walked",
                "package main\n"
                "pub enum Val { One(i64), Two(i64, i64) }\n"
                "fn f(n: i64) -> Val {\n"
                "    return Val.Two(1, {\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(123)\n"
                "        while i < n { i = i + 1 }\n"
                "        i\n"
                "    })\n"
                "}\n",
            ),
            (
                "subslice_end_expr_walked",
                "package main\n"
                "fn f(n: i64) -> i64 {\n"
                "    let arr = [10, 20, 30, 40]\n"
                "    let sub = arr[0..{\n"
                "        let mut i: i64 = 0\n"
                "        @loop_invariant(123)\n"
                "        while i < n { i = i + 1 }\n"
                "        i\n"
                "    }]\n"
                "    return sub.len()\n"
                "}\n",
            ),
            (
                "closure_bool_param_does_not_shadow_fn_i64_param",
                "package main\n"
                "fn f(n: i64) -> i64 {\n"
                "    let flip = |n: bool| -> bool { return !n }\n"
                "    let _u = flip\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(n)\n"
                "    while i < n { i = i + 1 }\n"
                "    return i\n"
                "}\n",
            ),
        ]
        with tempfile.TemporaryDirectory(prefix="kova-verify-walk-neg-") as tmp:
            for name, src in neg_cases:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.kova"
                    p.write_text(src, encoding="utf-8")
                    res = self.run_kova(["verify", "--json", "--solver", self.z3, str(p)])
                    self.assertEqual(res.returncode, 2, f"{name}: stdout={res.stdout}\nstderr={res.stderr}")
                    combined = res.stdout + res.stderr
                    self.assertIn(
                        "@loop_invariant contract expression must have type `bool`",
                        combined,
                        f"{name}: {combined}",
                    )

    def test_verify_upstream_diamond_reverse_import_and_mismatched_pkg_name(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory(prefix="kova-verify-deps-") as tmp:
            root = Path(tmp)
            # Case 1: Diamond / reverse BFS order: main imports b then a; a imports b.
            d1 = root / "diamond"
            d1.mkdir()
            (d1 / "b.kova").write_text(
                "package b\n"
                "pub struct Boxed { pub v: i64 }\n",
                encoding="utf-8",
            )
            (d1 / "a.kova").write_text(
                "package a\n"
                "import b.{Boxed}\n"
                "pub struct Wrap { pub inner: Boxed }\n",
                encoding="utf-8",
            )
            m1 = d1 / "main.kova"
            m1.write_text(
                "package main\n"
                "import b.{Boxed}\n"
                "import a.{Wrap}\n"
                "@requires(x >= 0 && x < 1000)\n"
                "@ensures(r => r == x + 1)\n"
                "fn check_diamond(x: i64) -> i64 {\n"
                "    let w = Wrap { inner: Boxed { v: x } }\n"
                "    return w.inner.v + 1\n"
                "}\n",
                encoding="utf-8",
            )
            r1 = self.run_kova(["verify", "--json", "--solver", self.z3, str(m1)])
            self.assertEqual(r1.returncode, 0, f"diamond: stdout={r1.stdout}\nstderr={r1.stderr}")
            p1 = json.loads(r1.stdout)
            self.assertEqual(p1["status"], "proved", p1)

            # Case 2: Import path differs from declared package name (sub/util.kova -> package my_util).
            d2 = root / "mismatch"
            (d2 / "sub").mkdir(parents=True)
            (d2 / "sub" / "util.kova").write_text(
                "package my_util\n"
                "pub struct Tag { pub id: i64 }\n",
                encoding="utf-8",
            )
            (d2 / "mid.kova").write_text(
                "package mid\n"
                "import sub.util.{Tag}\n"
                "pub struct Holder { pub t: Tag }\n",
                encoding="utf-8",
            )
            m2 = d2 / "main.kova"
            m2.write_text(
                "package main\n"
                "import sub.util.{Tag}\n"
                "import mid.{Holder}\n"
                "@requires(x >= 0 && x < 1000)\n"
                "@ensures(r => r == x + 2)\n"
                "fn check_mismatch(x: i64) -> i64 {\n"
                "    let h = Holder { t: Tag { id: x } }\n"
                "    return h.t.id + 2\n"
                "}\n",
                encoding="utf-8",
            )
            r2 = self.run_kova(["verify", "--json", "--solver", self.z3, str(m2)])
            self.assertEqual(r2.returncode, 0, f"mismatch: stdout={r2.stdout}\nstderr={r2.stderr}")
            p2 = json.loads(r2.stdout)
            self.assertEqual(p2["status"], "proved", p2)


if __name__ == "__main__":
    unittest.main()
