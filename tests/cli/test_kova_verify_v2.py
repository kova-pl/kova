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
        self.assertEqual(payload["status"], "proved")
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
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for name, src in bad_cases:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.kova"
                    p.write_text(src, encoding="utf-8")
                    res = self.run_kova(["check", str(p)])
                    self.assertNotEqual(res.returncode, 0, f"{name} MUST fail typecheck: stdout={res.stdout}\nstderr={res.stderr}")
                    self.assertIn("E0988", res.stderr + res.stdout)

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


if __name__ == "__main__":
    unittest.main()
