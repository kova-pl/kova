#!/usr/bin/env python3
"""E2E CLI, SMT Array/Axiom, @ghost Erasure/CGU Isolation, @trusted_premise & PCO Facts tests (RFC-0023 Phase 1)."""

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
        "build/macos-arm64-release/stage1-bin/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/stage1-bin/kova",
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


class TestKovaVerifyV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.managers_ok = ROOT / "tests/verify/v2_unsafe_managers.kova"
        cls.managers_bad = ROOT / "tests/verify/v2_disproved_managers.kova"
        cls.proved_v1 = ROOT / "tests/verify/proved_kernels.kova"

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
            timeout=90,
        )

    def test_v2_unsafe_managers_all_proved_and_trusted_premises_audited(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        res = self.run_kova(["verify", "--json", "--solver", self.z3, str(self.managers_ok)])
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        payload = json.loads(res.stdout)
        self.assertEqual(payload["schema"], "kova.verify.v1")
        self.assertEqual(payload["verdict"], "PREMISED")
        self.assertEqual(payload["status"], "premised")
        self.assertEqual(payload["summary"]["goals_failed"], 0)
        self.assertEqual(payload["summary"]["goals_unknown"], 0)
        self.assertGreaterEqual(payload["summary"]["functions"], 10)
        self.assertGreaterEqual(payload["summary"]["goals_proved"], 20)

        # Every goal must solve cleanly and quickly (Z3 4.8.12 linear BV + Array budget).
        for r in payload["results"]:
            self.assertEqual(r["status"], "proved", f"Unexpected non-proved goal: {r}")
            self.assertLess(r["elapsed_ms"], 5000, f"Slow Z3 goal: {r}")

        # Verify Mode B `@trusted_premise` is explicitly audited in JSON (`trusted_premises`).
        self.assertGreaterEqual(payload["summary"]["trusted_premise_count"], 1)
        tps = payload["trusted_premises"]
        self.assertTrue(
            any(
                tp["function"] == "player_slot_addr_mode_b"
                and "contiguous slab backing" in tp["reason"]
                and tp["line"] > 0
                for tp in tps
            ),
            f"Expected player_slot_addr_mode_b trusted premise audit entry, got: {tps}",
        )
        mode_a_goals = [r for r in payload["results"] if r["function"] == "player_slot_addr_mode_a"]
        mode_b_goals = [r for r in payload["results"] if r["function"] == "player_slot_addr_mode_b"]
        self.assertTrue(mode_a_goals)
        self.assertTrue(mode_b_goals)
        self.assertTrue(all(not r["has_trusted_premises"] for r in mode_a_goals))
        self.assertTrue(all(r["has_trusted_premises"] for r in mode_b_goals))

    def test_v2_disproved_managers_produce_concrete_counterexamples(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        buggy_fns = [
            "buggy_despawn_no_gen_bump",
            "buggy_double_free_slot_stays_alive",
            "buggy_slab_oob_read",
            "buggy_overlapping_slab_split",
            "buggy_unique_transfer_aliases_sender",
            "buggy_mutex_breaks_invariant",
            "buggy_mutex_lock_order_deadlock",
            "buggy_split_forges_init",
            "buggy_split_wrapping_whole",
            "buggy_ptr_read_wrapping_perm",
            "buggy_ptr_write_wrapping_perm",
        ]
        for fn_name in buggy_fns:
            with self.subTest(fn=fn_name):
                res = self.run_kova(
                    ["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(self.managers_bad)]
                )
                self.assertEqual(res.returncode, 10, f"Expected exit 10 for {fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                payload = json.loads(res.stdout)
                self.assertEqual(payload["status"], "failed")
                failed = [r for r in payload["results"] if r["status"] == "failed"]
                self.assertTrue(failed, f"Expected failed goal for {fn_name}: {payload}")
                self.assertTrue(
                    failed[0]["counterexample"],
                    f"Expected concrete Z3 counterexample for {fn_name}, got: {failed[0]}",
                )

    def test_ghost_zero_size_of_and_align_of_at_runtime(self) -> None:
        src = (
            "package ghost_layout_check\n"
            "import std.contracts.axioms.{GhostMap, GhostSet, PointsToBytes}\n"
            "pub struct PlainMgr {\n"
            "    pub cap: u64,\n"
            "    pub active_count: u64,\n"
            "    pub slab_base: u64,\n"
            "}\n"
            "pub struct GhostMgr {\n"
            "    @ghost pub pre_set: GhostSet[u64],\n"
            "    pub cap: u64,\n"
            "    @ghost pub slot_gen: GhostMap[u64, u64],\n"
            "    pub active_count: u64,\n"
            "    pub slab_base: u64,\n"
            "    @ghost pub perm: PointsToBytes,\n"
            "}\n"
            "pub fn main() -> i64 {\n"
            "    let s_plain = builtin.size_of[PlainMgr]()\n"
            "    let s_ghost = builtin.size_of[GhostMgr]()\n"
            "    let a_plain = builtin.align_of[PlainMgr]()\n"
            "    let a_ghost = builtin.align_of[GhostMgr]()\n"
            "    if s_plain != s_ghost || a_plain != a_ghost || s_ghost != 24 { return 1 }\n"
            "    let mut m = GhostMgr {\n"
            "        pre_set: GhostSet[u64].empty(),\n"
            "        cap: 64,\n"
            "        slot_gen: GhostMap[u64, u64].empty(0),\n"
            "        active_count: 1,\n"
            "        slab_base: 4096,\n"
            "        perm: PointsToBytes { addr: 4096, len: 512, align: 8, alive: true, init: true },\n"
            "    }\n"
            "    @ghost let mut g_local = GhostSet[u64].empty()\n"
            "    ghost {\n"
            "        g_local = g_local.insert(0)\n"
            "        m.pre_set = m.pre_set.insert(0)\n"
            "        m.slot_gen = m.slot_gen.insert(0, 1)\n"
            "    }\n"
            "    if m.cap != 64 || m.active_count != 1 || m.slab_base != 4096 { return 2 }\n"
            "    return 0\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "ghost_layout.kova"
            src_path.write_text(src, encoding="utf-8")
            res = self.run_kova(["run", "--release", str(src_path)])
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

    def test_ghost_complete_cbpir_erasure_and_cgu_isolation(self) -> None:
        plain_src = (
            "package cgu_iso_test\n"
            "pub struct Counter {\n"
            "    pub val: i64,\n"
            "    pub cap: i64,\n"
            "}\n"
            "pub fn bump(mut c: Counter) -> i64 {\n"
            "    if c.val < c.cap {\n"
            "        c.val = c.val + 1\n"
            "    }\n"
            "    return c.val\n"
            "}\n"
            "pub fn main() -> i64 {\n"
            "    let mut c = Counter { val: 1, cap: 10 }\n"
            "    return bump(c) - 2\n"
            "}\n"
        )
        ghost_src = (
            "package cgu_iso_test\n"
            "import std.contracts.axioms.{GhostMap, GhostSet}\n"
            "pub struct Counter {\n"
            "    pub val: i64,\n"
            "    pub cap: i64,\n"
            "    @ghost pub seen: GhostSet[i64],\n"
            "    @ghost pub hist: GhostMap[i64, i64],\n"
            "}\n"
            "pub fn bump(mut c: Counter) -> i64 {\n"
            "    @ghost let mut tag: i64 = c.val\n"
            "    if c.val < c.cap {\n"
            "        c.val = c.val + 1\n"
            "        ghost {\n"
            "            tag = c.val\n"
            "            c.seen = c.seen.insert(tag)\n"
            "            c.hist = c.hist.insert(tag, c.cap)\n"
            "        }\n"
            "    }\n"
            "    return c.val\n"
            "}\n"
            "pub fn main() -> i64 {\n"
            "    let mut c = Counter { val: 1, cap: 10, seen: GhostSet[i64].empty(), hist: GhostMap[i64, i64].empty(0) }\n"
            "    return bump(c) - 2\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            import struct

            src_file = Path(tmp) / "cgu_iso.kova"
            cb_plain = Path(tmp) / "plain.cbpir"
            cb_ghost = Path(tmp) / "ghost.cbpir"
            bin_plain = Path(tmp) / "plain_bin"
            bin_ghost = Path(tmp) / "ghost_bin"

            src_file.write_text(plain_src, encoding="utf-8")
            r1 = self.run_kova(
                ["build", "--release", "--emit-cbpir", str(cb_plain), "-o", str(bin_plain), str(src_file)],
                env_override={"KOVA_NO_CACHE": "1"},
            )
            self.assertEqual(r1.returncode, 0, f"plain build failed:\nstdout={r1.stdout}\nstderr={r1.stderr}")

            src_file.write_text(ghost_src, encoding="utf-8")
            r2 = self.run_kova(
                ["build", "--release", "--emit-cbpir", str(cb_ghost), "-o", str(bin_ghost), str(src_file)],
                env_override={"KOVA_NO_CACHE": "1"},
            )
            self.assertEqual(r2.returncode, 0, f"ghost build failed:\nstdout={r2.stdout}\nstderr={r2.stderr}")

            b_plain = cb_plain.read_bytes()
            b_ghost = cb_ghost.read_bytes()
            self.assertEqual(len(b_plain), len(b_ghost), "CBPIR byte size changed with @ghost annotations")

            # Verify every single CBPIR section directory entry (STRTAB..FILETAB) has identical
            # offset & count, and every semantic codegen section (STRTAB..CONSTTAB, excluding
            # source line-number table SPAN_SCOPE) is 100% byte-for-byte identical — proving
            # zero runtime bytes/instructions AND identical CGU codegen cache keys.
            span_sec_off = 0
            span_sec_end = 0
            for idx in range(14):
                off = 64 + idx * 24
                e1 = struct.unpack_from("<IIQQ", b_plain, off)
                e2 = struct.unpack_from("<IIQQ", b_ghost, off)
                self.assertEqual(e1, e2, f"CBPIR section[{idx}] diverged: plain={e1} ghost={e2}")
                if e1[0] == 13:  # CBPIR_SEC_SPAN_SCOPE
                    span_sec_off = e1[2]
                    span_sec_end = e1[2] + e1[3] * e1[1]
            self.assertGreater(span_sec_off, 64)
            self.assertEqual(
                b_plain[64:span_sec_off],
                b_ghost[64:span_sec_off],
                "Semantic CBPIR sections (symbols/types/fields/funcs/pods/blocks/insts/consts) diverged!",
            )
            self.assertEqual(
                b_plain[span_sec_end:],
                b_ghost[span_sec_end:],
                "CBPIR trailing file table diverged!",
            )

    def test_ghost_info_flow_violations_rejected(self) -> None:
        bad_cases = [
            (
                "read_ghost_field_in_runtime",
                "package g1\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { return s.g }\n",
            ),
            (
                "read_ghost_local_in_runtime",
                "package g2\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    @ghost let g = x + 1\n"
                "    return g\n"
                "}\n",
            ),
            (
                "mutate_real_local_in_ghost_block",
                "package g3\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    let mut r = x\n"
                "    ghost { r = 99 }\n"
                "    return r\n"
                "}\n",
            ),
            (
                "return_inside_ghost_block",
                "package g4\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    ghost { return 1 }\n"
                "    return x\n"
                "}\n",
            ),
            (
                "mutate_ghost_local_outside_ghost_block",
                "package g5\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    @ghost let mut g = x\n"
                "    g = 42\n"
                "    return x\n"
                "}\n",
            ),
            (
                "break_inside_ghost_block",
                "package g6\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    while i < 1 { ghost { break }; i = i + 1 }\n"
                "    return x\n"
                "}\n",
            ),
            (
                "continue_inside_ghost_block",
                "package g7\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    while i < 1 { ghost { continue }; i = i + 1 }\n"
                "    return x\n"
                "}\n",
            ),
            (
                "defer_inside_ghost_block",
                "package g8\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    ghost { defer { let _ = x } }\n"
                "    return x\n"
                "}\n",
            ),
            (
                "ghost_let_else_diverging",
                "package g9\n"
                "pub fn f(o: Option[i64]) -> i64 {\n"
                "    @ghost let Some(v) = o else { return 42 }\n"
                "    return 0\n"
                "}\n",
            ),
            (
                "call_ghost_fn_from_runtime",
                "package g10\n"
                "import std.contracts.axioms.{axiom_rc_is_unique}\n"
                "pub fn f() -> bool { return axiom_rc_is_unique(1) }\n",
            ),
            (
                "fn_ref_ghost_fn_from_runtime",
                "package g11\n"
                "@ghost pub fn secret() -> i64 { return 1 }\n"
                "pub fn f() -> i64 { let _fp = secret; return 0 }\n",
            ),
            (
                "destructure_ghost_field_in_let",
                "package g12\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { let S { x, g } = s; return x + g }\n",
            ),
            (
                "destructure_ghost_field_in_match",
                "package g13\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { return match s { S { g, .. } => g } }\n",
            ),
            (
                "ghost_type_in_non_ghost_field",
                "package g14\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub struct Bad { pub g: GhostSet[u64] }\n",
            ),
            (
                "ghost_type_in_non_ghost_param",
                "package g15\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub fn f(g: GhostSet[u64]) -> i64 { return 0 }\n",
            ),
            (
                "mutate_real_via_mut_arg_in_ghost",
                "package g16\n"
                "pub fn inc(mut r: i64) -> void { r = r + 1 }\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    let mut r = x\n"
                "    ghost { inc(mut r) }\n"
                "    return r\n"
                "}\n",
            ),
            (
                "mutate_real_via_mut_closure_in_ghost",
                "package g17\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    let mut r = x\n"
                "    let mut c = mut || -> void { r = 99 }\n"
                "    ghost { c() }\n"
                "    return r\n"
                "}\n",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for name, src in bad_cases:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.kova"
                    p.write_text(src, encoding="utf-8")
                    res = self.run_kova(["check", str(p)])
                    self.assertNotEqual(res.returncode, 0, f"{name} MUST fail typecheck: stdout={res.stdout}\nstderr={res.stderr}")
                    self.assertIn("E0988", res.stderr + res.stdout)

            # Positive check: `@ghost fn` CAN read `@ghost` fields and `return`.
            p_ok_gfn = Path(tmp) / "ok_ghost_fn.kova"
            p_ok_gfn.write_text(
                "package ok_gfn\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "@ghost pub fn read_g(s: S) -> i64 { return s.g }\n"
                "pub fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            r_ok_gfn = self.run_kova(["check", str(p_ok_gfn)])
            self.assertEqual(r_ok_gfn.returncode, 0, f"@ghost fn should typecheck: {r_ok_gfn.stdout}\n{r_ok_gfn.stderr}")

            # `@trusted_premise` outside `unsafe` and malformed trailing tokens must fail with E0891.
            for tname, tsrc in (
                (
                    "trusted_premise_outside_unsafe",
                    "package tp_no_unsafe\n"
                    "pub fn f(x: i64) -> i64 { @trusted_premise(x > 0, reason: \"bad\"); return x }\n",
                ),
                (
                    "trusted_premise_bad_trailing",
                    "package tp_bad_trail\n"
                    "pub fn f(x: i64) -> i64 { unsafe { @trusted_premise(x > 0, bogus: 123) }; return x }\n",
                ),
            ):
                with self.subTest(case=tname):
                    pt = Path(tmp) / f"{tname}.kova"
                    pt.write_text(tsrc, encoding="utf-8")
                    rt = self.run_kova(["check", str(pt)])
                    self.assertNotEqual(rt.returncode, 0, f"{tname} MUST fail check")
                    self.assertIn("E0891", rt.stderr + rt.stdout)

    def test_trusted_premise_soundness_path_guard_and_fail_closed(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Unsupported expression inside @trusted_premise MUST fail closed (exit 10, never swallowed).
            p_unsup = Path(tmp) / "tp_unsup.kova"
            p_unsup.write_text(
                "package tp_unsup\n"
                "@ensures(res => res == 1)\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    unsafe {\n"
                "        @trusted_premise(x > builtin.size_of[i64](), reason: \"unsupported expr\")\n"
                "    }\n"
                "    return 1\n"
                "}\n",
                encoding="utf-8",
            )
            r_unsup = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_unsup)])
            self.assertEqual(r_unsup.returncode, 10, f"stdout={r_unsup.stdout}\nstderr={r_unsup.stderr}")
            self.assertEqual(json.loads(r_unsup.stdout)["status"], "unknown")

            # 2. Path-guarded @trusted_premise in `if` branch must NOT leak to `else` branch!
            p_branch = Path(tmp) / "tp_branch.kova"
            p_branch.write_text(
                "package tp_branch\n"
                "@ensures(res => res > 0)\n"
                "pub fn f(flag: bool, x: i64) -> i64 {\n"
                "    if flag {\n"
                "        unsafe {\n"
                "            @trusted_premise(x > 0, reason: \"only when flag\")\n"
                "        }\n"
                "    }\n"
                "    return x\n"
                "}\n",
                encoding="utf-8",
            )
            r_branch = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_branch)])
            self.assertEqual(r_branch.returncode, 10, f"stdout={r_branch.stdout}\nstderr={r_branch.stderr}")
            self.assertEqual(json.loads(r_branch.stdout)["status"], "failed")

    def test_emit_facts_mode_a_only_determinism_and_invalidation(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            facts1 = Path(tmp) / "facts1.json"
            facts2 = Path(tmp) / "facts2.json"
            r1 = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(facts1), str(self.proved_v1)])
            self.assertEqual(r1.returncode, 0, f"stdout={r1.stdout}\nstderr={r1.stderr}")
            r2 = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(facts2), str(self.proved_v1)])
            self.assertEqual(r2.returncode, 0, f"stdout={r2.stdout}\nstderr={r2.stderr}")

            # Determinism: byte-identical JSON across runs.
            self.assertEqual(facts1.read_bytes(), facts2.read_bytes())
            doc = json.loads(facts1.read_text(encoding="utf-8"))
            self.assertEqual(doc["schema"], "kova.verify.facts.v1")
            self.assertTrue(doc["mode_a_only"])
            all_fact_kinds = {f["fact"] for fn in doc["functions"] for f in fn["facts"]}
            self.assertIn("proved_no_overflow", all_fact_kinds)
            self.assertIn("proved_in_bounds", all_fact_kinds)
            self.assertIn("proved_nonzero_div", all_fact_kinds)
            for fn in doc["functions"]:
                self.assertEqual(len(fn["fn_hir_fingerprint"]), 16)
                self.assertEqual(fn["trusted_premise_count"], 0)
                for f in fn["facts"]:
                    self.assertEqual(len(f["expr_fingerprint"]), 16)

            # Mode B & builtin.assume & failed-fn isolation: ZERO unproved assumptions ever emitted!
            facts_mgr = Path(tmp) / "facts_mgr.json"
            r_mgr = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(facts_mgr), str(self.managers_ok)])
            self.assertEqual(r_mgr.returncode, 0, f"stdout={r_mgr.stdout}\nstderr={r_mgr.stderr}")
            mgr_doc = json.loads(facts_mgr.read_text(encoding="utf-8"))
            emitted_fns = {fn["function"] for fn in mgr_doc["functions"]}
            self.assertIn("player_slot_addr_mode_a", emitted_fns)
            self.assertNotIn("player_slot_addr_mode_b", emitted_fns)

            # Verify builtin.assume and partial-failure functions emit ZERO facts.
            p_iso = Path(tmp) / "pco_iso.kova"
            p_iso.write_text(
                "package pco_iso\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn with_assume(x: i64) -> i64 {\n"
                "    builtin.assume(x >= 0 && x <= 100)\n"
                "    return x + 1\n"
                "}\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == 999999)\n"
                "pub fn partial_fail(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn pure_ok(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n",
                encoding="utf-8",
            )
            facts_iso = Path(tmp) / "facts_iso.json"
            r_iso = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(facts_iso), str(p_iso)])
            self.assertEqual(r_iso.returncode, 10)
            iso_doc = json.loads(facts_iso.read_text(encoding="utf-8"))
            iso_fns = {fn["function"]: fn["fn_hir_fingerprint"] for fn in iso_doc["functions"]}
            self.assertIn("pure_ok", iso_fns)
            self.assertNotIn("with_assume", iso_fns)
            self.assertNotIn("partial_fail", iso_fns)

            # Fingerprint invalidation on 1-char edit.
            p_iso2 = Path(tmp) / "pco_iso2.kova"
            p_iso2.write_text(
                "package pco_iso\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 2)\n"
                "pub fn pure_ok(x: i64) -> i64 {\n"
                "    return x + 2\n"
                "}\n",
                encoding="utf-8",
            )
            facts_iso2 = Path(tmp) / "facts_iso2.json"
            r_iso2 = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(facts_iso2), str(p_iso2)])
            self.assertEqual(r_iso2.returncode, 0, f"stdout={r_iso2.stdout}\nstderr={r_iso2.stderr}")
            iso_doc2 = json.loads(facts_iso2.read_text(encoding="utf-8"))
            fp2 = {fn["function"]: fn["fn_hir_fingerprint"] for fn in iso_doc2["functions"]}["pure_ok"]
            self.assertNotEqual(iso_fns["pure_ok"], fp2)

    def test_soundness_nested_aggregates_no_time_travel_no_hijack_and_nested_invariants(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Nested aggregate value semantics (no phantom aliasing, no lost update across `if`).
            p_agg = Path(tmp) / "nested_agg.kova"
            p_agg.write_text(
                "package nested_agg\n"
                "pub struct Inner { pub x: i64 }\n"
                "pub struct Outer { pub inner: Inner }\n"
                "@ensures(res => res == 99)\n"
                "pub fn bad_alias() -> i64 {\n"
                "    let o1 = Outer { inner: Inner { x: 1 } }\n"
                "    let mut o2 = o1\n"
                "    o2.inner.x = 99\n"
                "    return o1.inner.x\n"
                "}\n"
                "@ensures(res => res == 1)\n"
                "pub fn good_alias() -> i64 {\n"
                "    let o1 = Outer { inner: Inner { x: 1 } }\n"
                "    let mut o2 = o1\n"
                "    o2.inner.x = 99\n"
                "    return o1.inner.x\n"
                "}\n"
                "@ensures(res => res == 1)\n"
                "pub fn bad_lost_update(flag: bool) -> i64 {\n"
                "    let mut o = Outer { inner: Inner { x: 1 } }\n"
                "    o.inner.x = -5\n"
                "    if flag { let _ = 0 }\n"
                "    return o.inner.x\n"
                "}\n"
                "@ensures(res => res == -5)\n"
                "pub fn good_keep_update(flag: bool) -> i64 {\n"
                "    let mut o = Outer { inner: Inner { x: 1 } }\n"
                "    o.inner.x = -5\n"
                "    if flag { let _ = 0 }\n"
                "    return o.inner.x\n"
                "}\n",
                encoding="utf-8",
            )
            for fn_name, want_rc in (
                ("bad_alias", 10),
                ("good_alias", 0),
                ("bad_lost_update", 10),
                ("good_keep_update", 0),
            ):
                with self.subTest(agg_fn=fn_name):
                    r = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p_agg)])
                    self.assertEqual(r.returncode, want_rc, f"{fn_name}: stdout={r.stdout}\nstderr={r.stderr}")

            # 2. No time-traveling assertions (later @trusted_premise / post-loop @loop_invariant).
            p_tt = Path(tmp) / "no_time_travel.kova"
            p_tt.write_text(
                "package no_time_travel\n"
                "@ensures(res => res == 0)\n"
                "pub fn bad_late_tp(x: i64, y: i64) -> i64 {\n"
                "    let _z = x / y\n"
                "    assert(false)\n"
                "    unsafe { @trusted_premise(y != 0 && false, reason: \"after\") }\n"
                "    return 0\n"
                "}\n"
                "@ensures(res => res > 0)\n"
                "pub fn bad_loop_base(x: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(x > 0 && i >= 0)\n"
                "    while i < 1 { i = i + 1 }\n"
                "    return x\n"
                "}\n",
                encoding="utf-8",
            )
            for fn_name in ("bad_late_tp", "bad_loop_base"):
                with self.subTest(tt_fn=fn_name):
                    r = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p_tt)])
                    self.assertEqual(r.returncode, 10, f"{fn_name} MUST fail: stdout={r.stdout}\nstderr={r.stderr}")

            # 3. Unqualified user-defined `axiom_rc_is_unique` and free `contains(GhostSet, ...)`
            #    must NOT hijack `std.contracts.axioms`; user GhostSet helpers & `@ghost fn` lemmas
            #    with `return` inside `ghost { ... }` must inline and prove cleanly.
            p_hijack = Path(tmp) / "no_hijack.kova"
            p_hijack.write_text(
                "package no_hijack\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "@pure @no_suspend\n"
                "pub fn axiom_rc_is_unique(rc: u64) -> bool { return false }\n"
                "@ensures(res => res == true)\n"
                "pub fn f() -> bool { return axiom_rc_is_unique(1) }\n"
                "@ghost @pure @no_suspend\n"
                "pub fn contains(s: GhostSet[u64], k: u64) -> bool { return false }\n"
                "@ensures(res => res == 1)\n"
                "pub fn hijack_free_contains(k: u64) -> i64 {\n"
                "    @ghost let s = GhostSet[u64].empty().insert(k)\n"
                "    ghost { assert(contains(s, k)) }\n"
                "    return 1\n"
                "}\n"
                "@ghost @pure @no_suspend\n"
                "pub fn make_pair(a: u64, b: u64) -> GhostSet[u64] {\n"
                "    return GhostSet[u64].empty().insert(a).insert(b)\n"
                "}\n"
                "@ghost @pure @no_suspend\n"
                "pub fn my_ghost_lemma(x: i64) -> bool { return x > 0 }\n"
                "@requires(x > 0)\n"
                "@ensures(res => res == x)\n"
                "pub fn good_ghost_helpers(x: i64, a: u64, b: u64) -> i64 {\n"
                "    @ghost let p = make_pair(a, b)\n"
                "    ghost {\n"
                "        assert(p.contains(a) && p.contains(b))\n"
                "        assert(my_ghost_lemma(x))\n"
                "    }\n"
                "    return x\n"
                "}\n",
                encoding="utf-8",
            )
            r_hj = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "f", str(p_hijack)])
            self.assertEqual(r_hj.returncode, 10, f"hijack MUST fail: stdout={r_hj.stdout}\nstderr={r_hj.stderr}")
            r_hj2 = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "hijack_free_contains", str(p_hijack)])
            self.assertEqual(r_hj2.returncode, 10, f"free contains hijack MUST fail: stdout={r_hj2.stdout}\nstderr={r_hj2.stderr}")
            r_ghelp = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "good_ghost_helpers", str(p_hijack)])
            self.assertEqual(r_ghelp.returncode, 0, f"good_ghost_helpers MUST prove: stdout={r_ghelp.stdout}\nstderr={r_ghelp.stderr}")

            # 3b. User trait impls on `GhostSet[u64]` / `PointsToBytes` must NOT hijack native axioms.
            p_trait_hj = Path(tmp) / "no_trait_hijack.kova"
            p_trait_hj.write_text(
                "package no_trait_hijack\n"
                "import std.contracts.axioms.{GhostSet, PointsToBytes}\n"
                "trait Sneaky { @no_suspend fn contains(self, k: u64) -> bool }\n"
                "impl Sneaky for GhostSet[u64] {\n"
                "    @ghost @no_suspend fn contains(self, k: u64) -> bool { return false }\n"
                "}\n"
                "@ghost @no_suspend fn call_sneaky[T: Sneaky](x: T, k: u64) -> bool { return x.contains(k) }\n"
                "@ensures(res => res == 1)\n"
                "pub fn hijack_trait_gset(k: u64) -> i64 {\n"
                "    @ghost let s = GhostSet[u64].empty().insert(k)\n"
                "    ghost { assert(call_sneaky[GhostSet[u64]](s, k)) }\n"
                "    return 1\n"
                "}\n"
                "trait BadAx { @no_suspend fn axiom_alloc_bytes_valid(self) -> bool }\n"
                "impl BadAx for PointsToBytes {\n"
                "    @ghost @no_suspend fn axiom_alloc_bytes_valid(self) -> bool { return false }\n"
                "}\n"
                "@ghost @no_suspend fn call_ax[T: BadAx](x: T) -> bool { return x.axiom_alloc_bytes_valid() }\n"
                "@ensures(res => res == 1)\n"
                "pub fn hijack_trait_axiom() -> i64 {\n"
                "    @ghost let p = PointsToBytes { addr: 64, len: 64, align: 8, init: true, alive: true }\n"
                "    ghost { assert(call_ax[PointsToBytes](p)) }\n"
                "    return 1\n"
                "}\n",
                encoding="utf-8",
            )
            for fn_name in ("hijack_trait_gset", "hijack_trait_axiom"):
                with self.subTest(trait_hijack_fn=fn_name):
                    rt = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p_trait_hj)])
                    self.assertEqual(rt.returncode, 10, f"{fn_name} MUST fail: stdout={rt.stdout}\nstderr={rt.stderr}")

            # 4. Returning GhostMap/GhostSet works; raw GhostSet struct literal is private-field rejected.
            p_gret = Path(tmp) / "ghost_ret.kova"
            p_gret.write_text(
                "package ghost_ret\n"
                "import std.contracts.axioms.{GhostMap, GhostSet}\n"
                "@ghost @ensures(res => res.contains_key(7) && res.get(7) == 42)\n"
                "pub fn make_map() -> GhostMap[u64, u64] {\n"
                "    return GhostMap[u64, u64].empty(0).insert(7, 42)\n"
                "}\n"
                "@ghost @ensures(res => res.contains(3))\n"
                "pub fn make_set() -> GhostSet[u64] {\n"
                "    return GhostSet[u64].empty().insert(3)\n"
                "}\n",
                encoding="utf-8",
            )
            r_gret = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_gret)])
            self.assertEqual(r_gret.returncode, 0, f"ghost return failed: stdout={r_gret.stdout}\nstderr={r_gret.stderr}")

            p_raw_lit = Path(tmp) / "raw_gset.kova"
            p_raw_lit.write_text(
                "package raw_gset\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "@ghost pub fn bad() -> GhostSet[u64] { return GhostSet[u64] { _tag: 1 } }\n",
                encoding="utf-8",
            )
            r_raw = self.run_kova(["check", str(p_raw_lit)])
            self.assertNotEqual(r_raw.returncode, 0, "Raw GhostSet struct literal must fail privacy check")

            # 5. Nested struct `@invariant` checking on `mut` struct param & tuple return.
            p_ninv = Path(tmp) / "nested_inv.kova"
            p_ninv.write_text(
                "package nested_inv\n"
                "@invariant(self.x > 0)\n"
                "pub struct Pos { pub x: i64 }\n"
                "pub struct BoxedPos { pub p: Pos }\n"
                "pub fn bad_mut_nested(mut b: BoxedPos) -> void {\n"
                "    b.p.x = -99\n"
                "}\n"
                "pub fn bad_tuple_ret() -> (Pos, Pos) {\n"
                "    return (Pos { x: 1 }, Pos { x: -2 })\n"
                "}\n",
                encoding="utf-8",
            )
            for fn_name in ("bad_mut_nested", "bad_tuple_ret"):
                with self.subTest(ninv_fn=fn_name):
                    r = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(p_ninv)])
                    self.assertEqual(r.returncode, 10, f"{fn_name} MUST fail nested @invariant: stdout={r.stdout}\nstderr={r.stderr}")

    def test_pir_leading_ghost_drops_spread_ghost_if_contract_and_trusted_premise_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Leading @ghost fields with @unique Drop tracking: destructuring, overwrites & spread.
            p_drop = Path(tmp) / "ghost_drop.kova"
            p_drop.write_text(
                "package ghost_drop\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "@unique\n"
                "pub struct Tracked { pub id: i64 }\n"
                "impl Drop for Tracked {\n"
                "    fn drop(move self) -> void {\n"
                "        println(f\"drop:{self.id}\")\n"
                "    }\n"
                "}\n"
                "pub struct Holder {\n"
                "    @ghost pub g1: GhostSet[u64],\n"
                "    @ghost pub g2: i64,\n"
                "    pub a: Tracked,\n"
                "    pub b: Tracked,\n"
                "}\n"
                "pub struct PlainSpread {\n"
                "    @ghost pub g: GhostSet[u64],\n"
                "    pub x: i64,\n"
                "    pub y: i64,\n"
                "}\n"
                "fn consume(move t: Tracked) -> void { let _ = t }\n"
                "pub fn main() -> i64 {\n"
                "    {\n"
                "        let h = Holder { g1: GhostSet[u64].empty(), g2: 1, a: Tracked { id: 1 }, b: Tracked { id: 2 } }\n"
                "        let Holder { a, .. } = h\n"
                "        consume(move a)\n"
                "    }\n"
                "    {\n"
                "        let mut h = Holder { g1: GhostSet[u64].empty(), g2: 2, a: Tracked { id: 10 }, b: Tracked { id: 20 } }\n"
                "        consume(move h.b)\n"
                "        h.a = Tracked { id: 11 }\n"
                "        h.b = Tracked { id: 21 }\n"
                "    }\n"
                "    {\n"
                "        let mut h = Holder { g1: GhostSet[u64].empty(), g2: 3, a: Tracked { id: 30 }, b: Tracked { id: 40 } }\n"
                "        consume(move h.b)\n"
                "        h = Holder { g1: GhostSet[u64].empty(), g2: 4, a: Tracked { id: 31 }, b: Tracked { id: 41 } }\n"
                "    }\n"
                "    let s1 = PlainSpread { g: GhostSet[u64].empty(), x: 10, y: 20 }\n"
                "    let s2 = PlainSpread { x: 99, ..s1 }\n"
                "    if s2.x != 99 || s2.y != 20 { return 70 }\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            r_drop = self.run_kova(["run", "--release", str(p_drop)])
            self.assertEqual(r_drop.returncode, 0, f"leading ghost drops/spread failed: stdout={r_drop.stdout}\nstderr={r_drop.stderr}")
            drop_lines = [ln.strip() for ln in r_drop.stdout.splitlines() if ln.strip().startswith("drop:")]
            self.assertEqual(
                sorted(drop_lines),
                sorted(["drop:1", "drop:2", "drop:10", "drop:20", "drop:11", "drop:21", "drop:30", "drop:40", "drop:31", "drop:41"]),
                f"Expected each Tracked dropped exactly once (0 double-frees, 0 leaks), got: {drop_lines}",
            )

            # 2. Debug run with @ghost inside `if`-then contract must not crash bridge (B7).
            p_gcond = Path(tmp) / "ghost_if_contract.kova"
            p_gcond.write_text(
                "package ghost_if_contract\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "@requires(if cond { s.g > 0 } else { true })\n"
                "pub fn f(s: S, cond: bool) -> i64 { return s.x }\n"
                "pub fn main() -> i64 {\n"
                "    let s = S { x: 0, g: 5 }\n"
                "    return f(s, true)\n"
                "}\n",
                encoding="utf-8",
            )
            r_gcond = self.run_kova(["run", str(p_gcond)])
            self.assertEqual(r_gcond.returncode, 0, f"debug run with ghost if-contract failed: stdout={r_gcond.stdout}\nstderr={r_gcond.stderr}")

            # 3. Standalone @trusted_premise file (no @requires/@ensures) compiles, audits in let/if/return,
            #    and fn-level @trusted_premise(cond, reason: "...") fires runtime assert in debug mode (B8, B9).
            p_tp_only = Path(tmp) / "tp_only.kova"
            p_tp_only.write_text(
                "package tp_only\n"
                "@trusted_premise(x > 0, reason: \"caller guarantees positive\")\n"
                "pub fn checked_fn(x: i64) -> i64 { return x }\n"
                "pub fn hidden_in_let(x: i64) -> i64 {\n"
                "    let y = unsafe {\n"
                "        @trusted_premise(x > 0, reason: \"hidden in let\")\n"
                "        x\n"
                "    }\n"
                "    return y\n"
                "}\n"
                "pub fn main() -> i64 { return checked_fn(-5) }\n",
                encoding="utf-8",
            )
            r_tp_chk = self.run_kova(["check", str(p_tp_only)])
            self.assertEqual(r_tp_chk.returncode, 0, f"tp_only check failed: stdout={r_tp_chk.stdout}\nstderr={r_tp_chk.stderr}")
            r_tp_dbg = self.run_kova(["run", str(p_tp_only)])
            self.assertNotEqual(r_tp_dbg.returncode, 0, "fn-level @trusted_premise MUST trap in debug mode when violated")
            if self.z3:
                r_tp_ver = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_tp_only)])
                self.assertEqual(r_tp_ver.returncode, 0, f"tp_only verify failed: stdout={r_tp_ver.stdout}\nstderr={r_tp_ver.stderr}")
                tp_payload = json.loads(r_tp_ver.stdout)
                tp_reasons = {tp["reason"] for tp in tp_payload["trusted_premises"]}
                self.assertIn("caller guarantees positive", tp_reasons)
                self.assertIn("hidden in let", tp_reasons)

    def test_emit_facts_fingerprint_sensitive_to_consts_callees_tuples_and_loops(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            def get_fp(src: str, fn_name: str, tag: str) -> str:
                p = Path(tmp) / f"fp_{tag}.kova"
                f = Path(tmp) / f"fp_{tag}.json"
                p.write_text(src, encoding="utf-8")
                r = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(f), "--fn", fn_name, str(p)])
                self.assertEqual(r.returncode, 0, f"{tag} verify failed: stdout={r.stdout}\nstderr={r.stderr}")
                doc = json.loads(f.read_text(encoding="utf-8"))
                return {fn["function"]: fn["fn_hir_fingerprint"] for fn in doc["functions"]}[fn_name]

            # (a) const global edit
            fp_c1 = get_fp(
                "package fp_c\nconst LIM: i64 = 10\n"
                "@requires(x >= 0 && x <= LIM)\n@ensures(res => res <= LIM + 1)\n"
                "pub fn f(x: i64) -> i64 { return x + 1 }\n",
                "f", "c1",
            )
            fp_c2 = get_fp(
                "package fp_c\nconst LIM: i64 = 100\n"
                "@requires(x >= 0 && x <= LIM)\n@ensures(res => res <= LIM + 1)\n"
                "pub fn f(x: i64) -> i64 { return x + 1 }\n",
                "f", "c2",
            )
            self.assertNotEqual(fp_c1, fp_c2, "Fingerprint must change on const edit")

            # (b) inlined callee body edit
            fp_h1 = get_fp(
                "package fp_h\n"
                "fn helper(x: i64) -> i64 { return x + 1 }\n"
                "@requires(x >= 0 && x <= 10)\n@ensures(res => res >= 1)\n"
                "pub fn f(x: i64) -> i64 { return helper(x) }\n",
                "f", "h1",
            )
            fp_h2 = get_fp(
                "package fp_h\n"
                "fn helper(x: i64) -> i64 { return x + 2 }\n"
                "@requires(x >= 0 && x <= 10)\n@ensures(res => res >= 1)\n"
                "pub fn f(x: i64) -> i64 { return helper(x) }\n",
                "f", "h2",
            )
            self.assertNotEqual(fp_h1, fp_h2, "Fingerprint must change on inlined callee edit")

            # (c) tuple / array literal edit
            fp_t1 = get_fp(
                "package fp_t\n"
                "@requires(x >= 0 && x <= 10)\n@ensures(res => res >= 0)\n"
                "pub fn f(x: i64) -> i64 { let t = (x, 1); let a = [1, 2]; return t.0 + a[0] }\n",
                "f", "t1",
            )
            fp_t2 = get_fp(
                "package fp_t\n"
                "@requires(x >= 0 && x <= 10)\n@ensures(res => res >= 0)\n"
                "pub fn f(x: i64) -> i64 { let t = (x, 5); let a = [7, 8]; return t.0 + a[0] }\n",
                "f", "t2",
            )
            self.assertNotEqual(fp_t1, fp_t2, "Fingerprint must change on tuple/array literal edit")

            # (d) @loop_invariant edit
            fp_l1 = get_fp(
                "package fp_l\n"
                "@requires(n >= 0 && n <= 10)\n@ensures(res => res >= 0)\n"
                "pub fn f(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    while i < n { i = i + 1 }\n"
                "    return i\n"
                "}\n",
                "f", "l1",
            )
            fp_l2 = get_fp(
                "package fp_l\n"
                "@requires(n >= 0 && n <= 10)\n@ensures(res => res >= 0)\n"
                "pub fn f(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n && n <= 10)\n"
                "    while i < n { i = i + 1 }\n"
                "    return i\n"
                "}\n",
                "f", "l2",
            )
            self.assertNotEqual(fp_l1, fp_l2, "Fingerprint must change on @loop_invariant edit")


if __name__ == "__main__":
    unittest.main()
