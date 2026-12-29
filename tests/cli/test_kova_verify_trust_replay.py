#!/usr/bin/env python3
"""E2E tests for Verify TCB/Axiom Manifest (KOV-1873), Human Premises & Cross-Function
Propagation (KOV-1874), and Solver Failures/Timeouts/Counterexample Replay (KOV-1877)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.cli import test_kova_verify_honesty as honesty


ROOT = Path(__file__).resolve().parents[2]
EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for rel in (
        f"build/local-dev/kova{EXE_SUFFIX}",
        f"build/macos-arm64-release/stage1-bin/kova{EXE_SUFFIX}",
        f"build/macos-arm64-release/kova{EXE_SUFFIX}",
        f"build/linux-x64-release/stage1-bin/kova{EXE_SUFFIX}",
        f"build/linux-x64-release/kova{EXE_SUFFIX}",
        f"build/kova{EXE_SUFFIX}",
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
    """Remove directories containing `z3` / `z3.exe` from PATH without breaking Windows DLL loading."""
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


MOCK_SOLVER_SOURCE = """package mock_solver
import std.io.{BufReader, Stdin, eprintln, stdin}
import std.process.{current_args, env_or}
import std.text.{contains}

pub fn main() -> i64 {
    let args = current_args()
    let mut i: i64 = 1
    while i < args.len() {
        if args[i] == "--version" {
            println("MockSolver version 1.0.0-kov1877")
            return 0
        }
        i = i + 1
    }
    let mut sin = BufReader[Stdin].new(stdin(), 4096)
    let mut saw_get_value = false
    let mut saw_reason = false
    let mut saw_premise = false
    while true {
        let line_opt = sin.read_line(65536) catch { break }
        let Some(line) = line_opt else { break }
        if contains(line, "(get-value ") { saw_get_value = true }
        if contains(line, "(get-info :reason-unknown)") { saw_reason = true }
        if contains(line, "premise_consistency") || contains(line, "(assert (not false))") { saw_premise = true }
    }
    let mode = env_or("MOCK_SOLVER_MODE", "unsat")
    if mode == "unsat" {
        if saw_premise {
            println("sat")
        } else {
            println("unsat")
        }
        return 0
    }
    if mode == "timeout" {
        println("timeout")
        return 0
    }
    if mode == "rlimit" {
        println("unknown")
        if saw_reason {
            println("(:reason-unknown \\"max. resource limit exceeded\\")")
        }
        return 0
    }
    if mode == "unknown_incomplete" {
        println("unknown")
        if saw_reason {
            println("(:reason-unknown \\"incomplete quantifiers\\")")
        }
        return 0
    }
    if mode == "malformed_garbage" {
        println("PROVED_BY_MAGIC_BANANA")
        return 0
    }
    if mode == "malformed_trailing_error" {
        println("unsat")
        println("(error \\"corrupted solver state\\")")
        return 0
    }
    if mode == "malformed_contradictory" {
        println("unsat")
        println("sat")
        return 0
    }
    if mode == "sat_nonzero" {
        println("sat")
        return 1
    }
    if mode == "unsat_stderr_error" {
        println("unsat")
        eprintln("(error \\"fatal internal bug\\")")
        return 0
    }
    if mode == "unknown_nonzero" {
        println("unknown")
        return 2
    }
    if mode == "sat_model" {
        println("sat")
        if saw_get_value {
            let model_txt = env_or("MOCK_MODEL_OUT", "()")
            println(model_txt)
        }
        return 0
    }
    println("(error \\"unknown mock mode\\")")
    return 1
}
"""


def extract_smt_decl_names(smt_text: str) -> dict[str, str]:
    """Map logical prefix (e.g. 'p_x', 'result') to declared SMT symbol name."""
    out: dict[str, str] = {}
    for m in re.finditer(r"\(declare-const\s+([A-Za-z0-9_]+)\s+", smt_text):
        sym = m.group(1)
        base = re.sub(r"_[0-9]+$", "", sym)
        out[base] = sym
    return out


class TestKovaVerifyTrustReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.tmp_obj = tempfile.TemporaryDirectory(prefix="kova_verify_trust_replay_")
        cls.tmp_dir = Path(cls.tmp_obj.name)
        cls.mock_solver = cls._build_mock_solver()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp_obj.cleanup()

    @classmethod
    def _build_mock_solver(cls) -> Path:
        src = cls.tmp_dir / "mock_solver.kova"
        out_bin = cls.tmp_dir / f"mock_solver{EXE_SUFFIX}"
        src.write_text(MOCK_SOLVER_SOURCE, encoding="utf-8", newline="\n")
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KOVA_NO_CACHE"] = "1"
        res = subprocess.run(
            [str(cls.kova), "build", str(src), "-o", str(out_bin)],
            cwd=ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        if res.returncode != 0 or not out_bin.is_file():
            raise RuntimeError(
                f"Failed to compile native Kova mock solver:\nstdout={res.stdout}\nstderr={res.stderr}"
            )
        return out_bin

    def run_kova(
        self,
        args: list[str],
        *,
        env_override: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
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

    # ── KOV-1873: Axiom & TCB Manifest, Per-Target Dependency Pinpointing ────

    def test_kov1873_axiom_kernel_manifest_and_unused_axioms_excluded(self) -> None:
        # 1. Reconcile actual std/contracts/axioms.kova symbols with the TCB manifest doc.
        axioms_path = ROOT / "std/contracts/axioms.kova"
        manifest_path = ROOT / "docs/architecture/verify-tcb-axiom-manifest.md"
        axioms_src = axioms_path.read_text(encoding="utf-8")
        manifest_txt = manifest_path.read_text(encoding="utf-8")
        impl_axioms = re.findall(r"pub fn (axiom_[a-z0-9_]+)\s*\(", axioms_src)
        self.assertEqual(len(impl_axioms), 24, f"Expected 24 axiom_* fns in axioms.kova, got {impl_axioms}")
        for sym in impl_axioms:
            self.assertIn(sym, manifest_txt, f"Manifest missing implemented axiom `{sym}`")
        for ghost_ty in ("GhostSet", "GhostMap", "PointsToBytes", "FrozenPerm", "ArenaToken", "InArena", "UniquePerm", "MutexGhost"):
            self.assertIn(ghost_ty, axioms_src)
            self.assertIn(ghost_ty, manifest_txt)

        # 2. Verify per-target used_axioms & trusted_entry_points export and unused-axiom exclusion.
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p = tdir / "axiom_usage.kova"
            # Imports 3 axioms (`axiom_rc_is_unique`, `axiom_decreases_step`, `axiom_suspend_barrier_valid`)
            # plus `GhostSet`:
            # - `use_rc` uses ONLY `axiom_rc_is_unique`
            # - `use_rank` uses ONLY `axiom_decreases_step`
            # - `use_none` uses ZERO axioms
            # - `axiom_suspend_barrier_valid` and `GhostSet` are imported but UNUSED!
            p.write_text(
                "package axiom_usage\n"
                "import std.contracts.axioms.{GhostSet, axiom_decreases_step, axiom_rc_is_unique, axiom_suspend_barrier_valid}\n"
                "@requires(rc == 1)\n"
                "@ensures(res => res == true && axiom_rc_is_unique(rc))\n"
                "pub fn use_rc(rc: u64) -> bool { return rc == 1 }\n"
                "@requires(n > 0)\n"
                "@ensures(res => res == n - 1 && axiom_decreases_step(n, res))\n"
                "pub fn use_rank(n: i64) -> i64 { return n - 1 }\n"
                "@requires(x >= 0 && x <= 10)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn use_none(x: i64) -> i64 { return x + 1 }\n",
                encoding="utf-8", newline="\n",
            )
            receipt_path = tdir / "axiom_usage.receipt.json"
            solver = self.z3 or str(self.mock_solver)
            res = self.run_kova([
                "verify", "--json", "--solver", solver,
                "--emit-receipt", str(receipt_path),
                str(p),
            ])
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            doc = json.loads(res.stdout)
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))

            for payload in (doc, rec):
                self.assertEqual(payload['receipt_digest'], honesty.compute_receipt_digest(payload))
                tcb = payload["tcb"]
                self.assertEqual(tcb["kernel_version"], "rfc0023-16-axiom-v1")
                self.assertEqual(tcb["rfc_axiom_count"], 16)
                self.assertEqual(tcb["implemented_axiom_symbols"], 24)
                self.assertTrue(tcb["unused_axioms_excluded"])
                used_by_sym = {u["symbol"]: u for u in tcb["used_axioms"]}
                self.assertEqual(
                    set(used_by_sym.keys()),
                    {
                        "std.contracts.axioms::axiom_rc_is_unique",
                        "std.contracts.axioms::axiom_decreases_step",
                    },
                )
                # Unused imported axioms MUST NOT be counted as used/verified!
                self.assertNotIn("std.contracts.axioms::axiom_suspend_barrier_valid", used_by_sym)
                self.assertFalse(any("GhostSet" in s for s in used_by_sym))
                self.assertEqual(used_by_sym["std.contracts.axioms::axiom_rc_is_unique"]["targets"], ["use_rc"])
                self.assertEqual(used_by_sym["std.contracts.axioms::axiom_decreases_step"]["targets"], ["use_rank"])
                self.assertEqual(len(used_by_sym["std.contracts.axioms::axiom_rc_is_unique"]["definition_digest"]), 64)

                targets_by_fn = {t["function"]: t for t in payload["targets"]}
                self.assertEqual([u["symbol"] for u in targets_by_fn["use_rc"]["used_axioms"]],
                                 ["std.contracts.axioms::axiom_rc_is_unique"])
                self.assertEqual([u["symbol"] for u in targets_by_fn["use_rank"]["used_axioms"]],
                                 ["std.contracts.axioms::axiom_decreases_step"])
                self.assertEqual(targets_by_fn["use_none"]["used_axioms"], [])
                self.assertIn("axiom_kernel", targets_by_fn["use_rc"]["trusted_entry_points"])
                self.assertNotIn("axiom_kernel", targets_by_fn["use_none"]["trusted_entry_points"])

    def test_kov1873_changing_or_removing_depended_axiom_pinpoints_only_affected_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Create isolated copy of std/contracts so we can mutate axioms.kova safely.
            custom_std = tdir / "std"
            shutil.copytree(ROOT / "std/contracts", custom_std / "contracts")
            axioms_copy = custom_std / "contracts/axioms.kova"

            # Replay a Windows checkout against LF edits, even on Unix.
            axioms_copy.write_bytes(axioms_copy.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))

            p = tdir / "dep_targets.kova"
            p.write_text(
                "package dep_targets\n"
                "import std.contracts.axioms.{axiom_decreases_step, axiom_rc_is_unique}\n"
                "@requires(rc == 1)\n"
                "@ensures(res => res == true && axiom_rc_is_unique(rc))\n"
                "pub fn target_rc(rc: u64) -> bool { return rc == 1 }\n"
                "@requires(n > 0)\n"
                "@ensures(res => res == n - 1 && axiom_decreases_step(n, res))\n"
                "pub fn target_rank(n: i64) -> i64 { return n - 1 }\n",
                encoding="utf-8", newline="\n",
            )
            rec_path = tdir / "dep.receipt.json"
            solver = self.z3 or str(self.mock_solver)
            env_std = {"KOVA_STD_DIR": str(custom_std)}

            r0 = self.run_kova(
                ["verify", "--json", "--solver", solver, "--emit-receipt", str(rec_path), str(p)],
                env_override=env_std,
            )
            self.assertEqual(r0.returncode, 0, f"stdout={r0.stdout}\nstderr={r0.stderr}")

            # 0. Tampering cached receipt to strip `tcb.used_axioms` MUST fail freshness as STALE!
            stripped_path = tdir / "stripped_axioms.receipt.json"
            stripped_doc = json.loads(rec_path.read_text(encoding="utf-8"))
            stripped_doc["tcb"]["used_axioms"] = []
            stripped_path.write_text(json.dumps(stripped_doc), encoding="utf-8", newline="\n")
            r_stripped = self.run_kova(
                ["verify", "--json", "--solver", solver, "--check-receipt", str(stripped_path), str(p)],
                env_override=env_std,
            )
            self.assertEqual(r_stripped.returncode, 11, f"stdout={r_stripped.stdout}\nstderr={r_stripped.stderr}")
            d_stripped = json.loads(r_stripped.stdout)
            self.assertEqual(d_stripped["verdict"], "STALE")
            self.assertTrue(
                any("missing live used tcb axiom" in m for m in d_stripped["stale_reasons"]),
                f"Expected missing live used tcb axiom error: {d_stripped['stale_reasons']}",
            )

            # 1. Modify an UNUSED axiom (`axiom_suspend_barrier_valid`): zero targets affected by axiom diff!
            orig_axioms = axioms_copy.read_bytes().decode("utf-8")

            def rewrite_axioms(text: str) -> None:
                # Keep unchanged definitions byte-identical for receipt digests on Windows.
                axioms_copy.write_bytes(text.encode("utf-8"))

            rewrite_axioms(
                orig_axioms.replace(
                    "return inv_restored && held_linear_perms == 0",
                    "return inv_restored && held_linear_perms <= 0",
                )
            )
            r_unused = self.run_kova(
                ["verify", "--json", "--solver", solver, "--check-receipt", str(rec_path), str(p)],
                env_override=env_std,
            )
            self.assertEqual(r_unused.returncode, 11, f"stdout={r_unused.stdout}\nstderr={r_unused.stderr}")
            d_unused = json.loads(r_unused.stdout)
            self.assertEqual(d_unused["verdict"], "STALE")
            self.assertEqual(
                d_unused["affected_targets"],
                [],
                f"Unused axiom edit must NOT blame any target in affected_targets: {d_unused}",
            )

            # 2. Modify DEPENDED axiom (`axiom_rc_is_unique`): MUST pinpoint ONLY `target_rc`!
            rewrite_axioms(
                orig_axioms.replace("return rc == 1", "return rc == 1 && rc > 0")
            )
            r_changed = self.run_kova(
                ["verify", "--json", "--solver", solver, "--check-receipt", str(rec_path), str(p)],
                env_override=env_std,
            )
            self.assertEqual(r_changed.returncode, 11, f"stdout={r_changed.stdout}\nstderr={r_changed.stderr}")
            d_changed = json.loads(r_changed.stdout)
            self.assertEqual(d_changed["verdict"], "STALE")
            self.assertEqual(d_changed["affected_targets"], ["target_rc"])
            self.assertTrue(
                any("axiom_rc_is_unique" in m and "target_rc" in m for m in d_changed["stale_reasons"]),
                f"Expected stale_reasons to pinpoint axiom_rc_is_unique -> target_rc: {d_changed['stale_reasons']}",
            )

            # 3. Remove DEPENDED axiom (`axiom_rc_is_unique`): compile fails AND receipt check pinpoints `target_rc`!
            rewrite_axioms(
                re.sub(
                    r"@ghost @pure @no_suspend\s*pub fn axiom_rc_is_unique\([^)]*\)\s*->\s*bool\s*\{[^}]*\}",
                    "",
                    orig_axioms,
                )
            )
            r_removed = self.run_kova(
                ["verify", "--json", "--solver", solver, "--check-receipt", str(rec_path), str(p)],
                env_override=env_std,
            )
            self.assertEqual(r_removed.returncode, 2, f"stdout={r_removed.stdout}\nstderr={r_removed.stderr}")
            d_removed = json.loads(r_removed.stdout)
            self.assertEqual(d_removed["verdict"], "INFRA_ERROR")
            self.assertEqual(d_removed["affected_targets"], ["target_rc"])
            self.assertTrue(
                any("removed" in m and "axiom_rc_is_unique" in m for m in d_removed["stale_reasons"]),
                f"Expected removed axiom diagnostic: {d_removed['stale_reasons']}",
            )

    # ── KOV-1874: Mode A vs Mode B, 4 Cases, Transitive Propagation & Debug Guards ──

    def test_kov1874_four_cases_transitive_premise_propagation_and_debug_guard_separation(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p = tdir / "premises_cases.kova"
            p.write_text(
                "package premises_cases\n"
                "// (a) Mode A: premise-free pure proof.\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn case_a_mode_a(x: i64) -> i64 { return x + 1 }\n\n"
                "// (b) Mode B: explicit human premise with reason & file:line.\n"
                "@ensures(res => res > 0)\n"
                "pub fn case_b_explicit_premise(x: i64) -> i64 {\n"
                "    unsafe {\n"
                "        @trusted_premise(x > 0, reason: \"hardware register guaranteed positive\")\n"
                "    }\n"
                "    return x\n"
                "}\n\n"
                "// (c) Unfulfilled obligation: missing premise/precondition -> MUST FAIL.\n"
                "@ensures(res => res > 0)\n"
                "pub fn case_c_unfulfilled(x: i64) -> i64 {\n"
                "    assert(x > 0)\n"
                "    return x\n"
                "}\n\n"
                "// (d) Transitive cross-function premise propagation (2-hop & fn-level + stmt-level + builtin.assume).\n"
                "@trusted_premise(x > 0, reason: \"leaf fn-level ffi contract\")\n"
                "pub fn leaf_fn_premise(x: i64) -> i64 { return x }\n\n"
                "pub fn mid_fn_premise(x: i64) -> i64 { return leaf_fn_premise(x) }\n\n"
                "@ensures(res => res > 0)\n"
                "pub fn case_d_caller_fn_premise(x: i64) -> i64 { return mid_fn_premise(x) }\n\n"
                "pub fn leaf_stmt_premise(x: i64) -> i64 {\n"
                "    unsafe {\n"
                "        @trusted_premise(x >= 10 && x <= 100, reason: \"leaf stmt unsafe invariant\")\n"
                "    }\n"
                "    return x\n"
                "}\n\n"
                "@ensures(res => res >= 10)\n"
                "pub fn case_d_caller_stmt_premise(x: i64) -> i64 { return leaf_stmt_premise(x) }\n\n"
                "pub fn leaf_assume(x: i64) -> i64 {\n"
                "    builtin.assume(x >= 0 && x <= 50)\n"
                "    return x + 1\n"
                "}\n\n"
                "@ensures(res => res >= 1)\n"
                "pub fn case_d_caller_assume(x: i64) -> i64 { return leaf_assume(x) }\n",
                encoding="utf-8", newline="\n",
            )

            # Case (a): Mode A (`proved`, zero trusted premises, eligible for Mode A PCO facts).
            facts_a = tdir / "facts_a.json"
            ra = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "case_a_mode_a", "--emit-facts", str(facts_a), str(p),
            ])
            self.assertEqual(ra.returncode, 0, f"stdout={ra.stdout}\nstderr={ra.stderr}")
            da = json.loads(ra.stdout)
            self.assertEqual(da["verdict"], "PROVED")
            self.assertEqual(da["trust_mode"], "mode_a")
            self.assertEqual(da["proof_classification"], "proved")
            self.assertEqual(da["targets"][0]["verdict"], "proved")
            self.assertEqual(da["targets"][0]["trust_mode"], "mode_a")
            self.assertTrue(all(r["goal_verdict"] == "proved" for r in da["results"]))
            self.assertEqual(da["trusted_premises"], [])
            # Evidence separates debug runtime guards from formal proofs!
            self.assertTrue(da["evidence"]["debug_runtime_guards_do_not_prove"])
            self.assertEqual(da["evidence"]["formal_proof"]["mode_a_targets"], 1)
            self.assertEqual(da["evidence"]["formal_proof"]["mode_b_targets"], 0)
            self.assertTrue(any(g["kind"] == "requires_debug_guard" and not g["proves_obligation"]
                                for g in da["evidence"]["debug_runtime_guards"]))
            facts_a_doc = json.loads(facts_a.read_text(encoding="utf-8"))
            self.assertEqual([fn["function"] for fn in facts_a_doc["functions"]], ["case_a_mode_a"])

            # Case (b): Mode B (`conditionally_proved`, explicit reason & file:line, barred from PCO facts).
            facts_b = tdir / "facts_b.json"
            rb = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "case_b_explicit_premise", "--emit-facts", str(facts_b), str(p),
            ])
            self.assertEqual(rb.returncode, 0, f"stdout={rb.stdout}\nstderr={rb.stderr}")
            db = json.loads(rb.stdout)
            self.assertEqual(db["verdict"], "PREMISED")
            self.assertEqual(db["status"], "premised")
            self.assertEqual(db["trust_mode"], "mode_b")
            self.assertEqual(db["proof_classification"], "conditionally_proved")
            self.assertEqual(db["targets"][0]["verdict"], "conditionally_proved")
            self.assertEqual(db["targets"][0]["trust_mode"], "mode_b")
            self.assertTrue(all(r["goal_verdict"] == "conditionally_proved" for r in db["results"]))
            self.assertEqual(len(db["trusted_premises"]), 1)
            tp_b = db["trusted_premises"][0]
            self.assertEqual(tp_b["function"], "case_b_explicit_premise")
            self.assertEqual(tp_b["origin_function"], "case_b_explicit_premise")
            self.assertFalse(tp_b["propagated"])
            self.assertEqual(tp_b["reason"], "hardware register guaranteed positive")
            self.assertGreater(tp_b["line"], 0)
            self.assertTrue(tp_b["has_debug_guard"])
            self.assertTrue(any(g["kind"] == "trusted_premise_debug_guard" and not g["proves_obligation"]
                                for g in db["evidence"]["debug_runtime_guards"]))
            self.assertEqual(json.loads(facts_b.read_text(encoding="utf-8"))["functions"], [])

            # Case (c): Unfulfilled obligation with runtime `assert(x > 0)` guard -> MUST FAIL, never upgrade!
            rc = self.run_kova(["verify", "--json", "--solver", self.z3, "--fn", "case_c_unfulfilled", str(p)])
            self.assertEqual(rc.returncode, 10, f"stdout={rc.stdout}\nstderr={rc.stderr}")
            dc = json.loads(rc.stdout)
            self.assertEqual(dc["verdict"], "FAILED")
            self.assertEqual(dc["targets"][0]["verdict"], "failed")
            self.assertEqual(dc["targets"][0]["trust_mode"], "unproved")
            # Runtime assert guard is recorded separately with proves_obligation=False and did NOT upgrade verdict!
            self.assertTrue(
                any(g["kind"] == "runtime_assert_guard" and not g["proves_obligation"]
                    for g in dc["evidence"]["debug_runtime_guards"]),
                f"Expected runtime_assert_guard in evidence: {dc['evidence']}",
            )

            # Case (d1): Transitive 2-hop fn-level `@trusted_premise` propagation (`case_d_caller_fn_premise -> mid -> leaf`).
            facts_d1 = tdir / "facts_d1.json"
            rd1 = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "case_d_caller_fn_premise", "--emit-facts", str(facts_d1), str(p),
            ])
            self.assertEqual(rd1.returncode, 0, f"stdout={rd1.stdout}\nstderr={rd1.stderr}")
            dd1 = json.loads(rd1.stdout)
            self.assertEqual(dd1["verdict"], "PREMISED")
            self.assertEqual(dd1["trust_mode"], "mode_b")
            self.assertEqual(dd1["proof_classification"], "conditionally_proved")
            self.assertEqual(dd1["targets"][0]["verdict"], "conditionally_proved")
            self.assertEqual(dd1["targets"][0]["trust_mode"], "mode_b")
            self.assertTrue(all(r["goal_verdict"] == "conditionally_proved" and r["has_trusted_premises"]
                                for r in dd1["results"]))
            self.assertEqual(len(dd1["trusted_premises"]), 1)
            tp_d1 = dd1["trusted_premises"][0]
            self.assertEqual(tp_d1["function"], "case_d_caller_fn_premise")
            self.assertEqual(tp_d1["origin_function"], "leaf_fn_premise")
            self.assertTrue(tp_d1["propagated"])
            self.assertEqual(tp_d1["call_chain"], "case_d_caller_fn_premise -> mid_fn_premise -> leaf_fn_premise")
            self.assertIn("leaf fn-level ffi contract", tp_d1["reason"])
            self.assertGreater(tp_d1["line"], 0)
            self.assertEqual(json.loads(facts_d1.read_text(encoding="utf-8"))["functions"], [])

            # Case (d2): Transitive stmt-level `unsafe { @trusted_premise(...) }` propagation (`caller -> leaf_stmt_premise`).
            rd2 = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "case_d_caller_stmt_premise", str(p),
            ])
            self.assertEqual(rd2.returncode, 0, f"stdout={rd2.stdout}\nstderr={rd2.stderr}")
            dd2 = json.loads(rd2.stdout)
            self.assertEqual(dd2["verdict"], "PREMISED")
            self.assertEqual(dd2["proof_classification"], "conditionally_proved")
            self.assertEqual(dd2["targets"][0]["verdict"], "conditionally_proved")
            self.assertEqual(len(dd2["trusted_premises"]), 1)
            tp_d2 = dd2["trusted_premises"][0]
            self.assertEqual(tp_d2["function"], "case_d_caller_stmt_premise")
            self.assertEqual(tp_d2["origin_function"], "leaf_stmt_premise")
            self.assertTrue(tp_d2["propagated"])
            self.assertEqual(tp_d2["call_chain"], "case_d_caller_stmt_premise -> leaf_stmt_premise")
            self.assertEqual(tp_d2["reason"], "leaf stmt unsafe invariant")

            # Case (d3): Transitive `builtin.assume` propagation (`caller -> leaf_assume`) -> Mode B `conditionally_proved`!
            facts_d3 = tdir / "facts_d3.json"
            rd3 = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "case_d_caller_assume", "--emit-facts", str(facts_d3), str(p),
            ])
            self.assertEqual(rd3.returncode, 0, f"stdout={rd3.stdout}\nstderr={rd3.stderr}")
            dd3 = json.loads(rd3.stdout)
            self.assertEqual(dd3["verdict"], "PREMISED")
            self.assertEqual(dd3["trust_mode"], "mode_b")
            self.assertEqual(dd3["proof_classification"], "conditionally_proved")
            self.assertEqual(dd3["targets"][0]["verdict"], "conditionally_proved")
            self.assertTrue(all(r["uses_builtin_assume"] and r["goal_verdict"] == "conditionally_proved"
                                for r in dd3["results"]))
            self.assertEqual(len(dd3["builtin_assumes"]), 1)
            ba = dd3["builtin_assumes"][0]
            self.assertEqual(ba["function"], "case_d_caller_assume")
            self.assertEqual(ba["origin_function"], "leaf_assume")
            self.assertTrue(ba["propagated"])
            self.assertEqual(ba["call_chain"], "case_d_caller_assume -> leaf_assume")
            self.assertEqual(json.loads(facts_d3.read_text(encoding="utf-8"))["functions"], [])

    # ── KOV-1877: Controlled Mock Solver, Real Z3 Parity & Counterexample Replay ──

    def test_kov1877_controlled_mock_solver_and_real_z3_failure_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p_ok = tdir / "simple_ok.kova"
            p_ok.write_text(
                "package simple_ok\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn inc_safe(x: i64) -> i64 { return x + 1 }\n",
                encoding="utf-8", newline="\n",
            )

            # 1. Mock solver: `timeout` -> TIMEOUT (exit 10), raw_verdict="timeout", solver_version preserved.
            rec_to = tdir / "timeout.receipt.json"
            r_to = self.run_kova(
                ["verify", "--json", "--solver", str(self.mock_solver), "--emit-receipt", str(rec_to), str(p_ok)],
                env_override={"MOCK_SOLVER_MODE": "timeout"},
            )
            self.assertEqual(r_to.returncode, 10, f"stdout={r_to.stdout}\nstderr={r_to.stderr}")
            d_to = json.loads(r_to.stdout)
            rec_to_doc = json.loads(rec_to.read_text(encoding="utf-8"))
            self.assertEqual(d_to["verdict"], "TIMEOUT")
            self.assertEqual(d_to["solver_version"], "MockSolver version 1.0.0-kov1877")
            self.assertEqual(rec_to_doc["solver_version"], "MockSolver version 1.0.0-kov1877")
            self.assertEqual(d_to["targets"][0]["raw_verdict"], "timeout")
            self.assertEqual(d_to["targets"][0]["inputs"][0]["name"], "x")
            self.assertEqual(d_to["targets"][0]["inputs"][0]["type"], "i64")
            self.assertEqual(rec_to_doc["targets"][0]["raw_verdict"], "timeout")
            self.assertEqual(rec_to_doc["targets"][0]["inputs"][0]["name"], "x")

            # 2. Mock solver: `rlimit` exceeded (`unknown` + `:reason-unknown "max. resource limit exceeded"`).
            r_rl = self.run_kova(
                ["verify", "--json", "--solver", str(self.mock_solver), "--rlimit", "50", str(p_ok)],
                env_override={"MOCK_SOLVER_MODE": "rlimit"},
            )
            self.assertEqual(r_rl.returncode, 10, f"stdout={r_rl.stdout}\nstderr={r_rl.stderr}")
            d_rl = json.loads(r_rl.stdout)
            self.assertEqual(d_rl["verdict"], "TIMEOUT")
            self.assertEqual(d_rl["identity"]["rlimit"], 50)
            self.assertEqual(d_rl["targets"][0]["raw_verdict"], "rlimit")
            self.assertTrue(any(r["raw_solver_verdict"] == "rlimit" for r in d_rl["results"]))

            # 3. Real Z3 comparison: real `--rlimit 50` on nonlinear 64-bit BV mul -> TIMEOUT + raw_verdict="rlimit"!
            if self.z3:
                p_hard = tdir / "hard_rlimit.kova"
                p_hard.write_text(
                    "package hard_rlimit\n"
                    "@requires(a > 1000000 && b > 1000000 && a < 2000000000 && b < 2000000000)\n"
                    "@ensures(res => res != 1311768467463790321)\n"
                    "pub fn hard_mul(a: u64, b: u64) -> u64 { return a * b }\n",
                    encoding="utf-8", newline="\n",
                )
                r_z3_rl = self.run_kova(["verify", "--json", "--solver", self.z3, "--rlimit", "50", str(p_hard)])
                self.assertEqual(r_z3_rl.returncode, 10, f"stdout={r_z3_rl.stdout}\nstderr={r_z3_rl.stderr}")
                d_z3_rl = json.loads(r_z3_rl.stdout)
                self.assertEqual(d_z3_rl["verdict"], "TIMEOUT")
                self.assertIn("Z3", d_z3_rl["solver_version"])
                self.assertTrue(
                    any(r["raw_solver_verdict"] == "rlimit" for r in d_z3_rl["results"]),
                    f"Expected real Z3 rlimit raw_solver_verdict, got: {d_z3_rl['results']}",
                )

            # 4. Missing solver binary -> INFRA_ERROR (exit 2), solver_version="none".
            r_miss = self.run_kova(["verify", "--json", "--solver", str(tdir / "no_such_solver_bin"), str(p_ok)])
            self.assertEqual(r_miss.returncode, 2, f"stdout={r_miss.stdout}\nstderr={r_miss.stderr}")
            d_miss = json.loads(r_miss.stdout)
            self.assertEqual(d_miss["verdict"], "INFRA_ERROR")
            self.assertEqual(d_miss["solver_version"], "none")

            # 5. `--emit-smt` alias export-only without Z3 -> NOT_CHECKED (exit 0), raw_verdict="not_run".
            smt_dir = tdir / "emit_smt_alias"
            r_emit = self.run_kova(
                ["verify", "--json", "--emit-smt", str(smt_dir), str(p_ok)],
                env_override={"PATH": path_without_z3(), "Z3_BIN": ""},
            )
            self.assertEqual(r_emit.returncode, 0, f"stdout={r_emit.stdout}\nstderr={r_emit.stderr}")
            d_emit = json.loads(r_emit.stdout)
            self.assertEqual(d_emit["verdict"], "NOT_CHECKED")
            self.assertEqual(d_emit["targets"][0]["raw_verdict"], "not_run")
            self.assertGreaterEqual(len(list(smt_dir.glob("*.smt2"))), 1)

            # 6. Malformed / illegal solver stdout responses -> INFRA_ERROR (exit 2), raw_verdict="malformed"!
            for bad_mode in ("malformed_garbage", "malformed_trailing_error", "malformed_contradictory", "sat_nonzero"):
                with self.subTest(malformed_mode=bad_mode):
                    r_bad = self.run_kova(
                        ["verify", "--json", "--solver", str(self.mock_solver), str(p_ok)],
                        env_override={"MOCK_SOLVER_MODE": bad_mode},
                    )
                    self.assertEqual(r_bad.returncode, 2, f"{bad_mode}: stdout={r_bad.stdout}\nstderr={r_bad.stderr}")
                    d_bad = json.loads(r_bad.stdout)
                    self.assertEqual(d_bad["verdict"], "INFRA_ERROR")
                    self.assertEqual(d_bad["targets"][0]["raw_verdict"], "malformed")
                    self.assertTrue(any(r["raw_solver_verdict"] == "malformed" for r in d_bad["results"]))

    def test_kov1877_counterexample_source_mapping_and_replay_confirmed_vs_model_divergence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p_bug = tdir / "replay_cases.kova"
            p_bug.write_text(
                "package replay_cases\n"
                "@requires(lo <= hi)\n"
                "@ensures(res => res >= lo && res <= hi)\n"
                "pub fn clamp_bug(x: i32, lo: i32, hi: i32) -> i32 {\n"
                "    if x < lo { return hi + 1 }\n"
                "    if x > hi { return hi }\n"
                "    return x\n"
                "}\n\n"
                "@requires(a >= 0)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn div_bug(a: i64, b: i64) -> i64 { return a / b }\n\n"
                "@requires(a >= 0)\n"
                "@ensures(res => res >= 0)\n"
                "fn priv_div_bug(a: i64, b: i64) -> i64 { return a / b }\n\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn safe_inc(x: i64) -> i64 { return x + 1 }\n",
                encoding="utf-8", newline="\n",
            )

            # 1. Real Z3 counterexample + source location mapping + runtime replay CONFIRMED!
            if self.z3:
                r_conf = self.run_kova([
                    "verify", "--json", "--solver", self.z3,
                    "--replay-counterexamples", "--fn", "clamp_bug", str(p_bug),
                ])
                self.assertEqual(r_conf.returncode, 10, f"stdout={r_conf.stdout}\nstderr={r_conf.stderr}")
                d_conf = json.loads(r_conf.stdout)
                self.assertEqual(d_conf["verdict"], "FAILED")
                self.assertFalse(d_conf["model_divergence"])
                self.assertGreaterEqual(d_conf["summary"]["replay_confirmed"], 1)
                self.assertEqual(d_conf["summary"]["replay_diverged"], 0)
                failed_goals = [r for r in d_conf["results"] if r["status"] == "failed"]
                self.assertTrue(failed_goals)
                g0 = failed_goals[0]
                self.assertEqual(g0["raw_solver_verdict"], "sat")
                self.assertEqual(g0["replay"]["status"], "confirmed")
                self.assertFalse(g0["replay"]["model_divergence"])
                # Every counterexample binding carries source file:line:col and kind!
                for b in g0["counterexample"]:
                    self.assertIn(b["kind"], ("param", "result", "field"))
                    self.assertTrue(b["file"].endswith("replay_cases.kova"))
                    self.assertGreater(b["line"], 0)
                    self.assertGreater(b["col"], 0)

                # Real Z3 div-by-zero counterexample (including private non-`pub` fn!) -> runtime replay traps & confirms!
                for div_fn in ("div_bug", "priv_div_bug"):
                    with self.subTest(div_fn=div_fn):
                        r_div = self.run_kova([
                            "verify", "--json", "--solver", self.z3,
                            "--replay-counterexamples", "--fn", div_fn, str(p_bug),
                        ])
                        self.assertEqual(r_div.returncode, 10, f"stdout={r_div.stdout}\nstderr={r_div.stderr}")
                        d_div = json.loads(r_div.stdout)
                        self.assertFalse(d_div["model_divergence"])
                        div_failed = [r for r in d_div["results"] if r["status"] == "failed"]
                        self.assertTrue(any(r["replay"]["status"] == "confirmed" for r in div_failed))

            # 1b. Controlled mock solver claiming `div_bug(10, 2)` fails safety (div_by_zero), yet runtime returns 5 cleanly -> model_divergence!
            smt_div_dir = tdir / "smt_div_names"
            r_em_div = self.run_kova(["verify", "--emit-only", "--emit-smt", str(smt_div_dir), "--fn", "div_bug", str(p_bug)])
            self.assertEqual(r_em_div.returncode, 0, r_em_div.stderr)
            div_decls = extract_smt_decl_names(sorted(smt_div_dir.glob("*.smt2"))[0].read_text(encoding="utf-8"))
            div_bogus = f"(({div_decls['p_a']} #x000000000000000a) ({div_decls['p_b']} #x0000000000000002))"
            r_div_bogus = self.run_kova(
                [
                    "verify", "--json", "--solver", str(self.mock_solver),
                    "--replay-counterexamples", "--fn", "div_bug", str(p_bug),
                ],
                env_override={"MOCK_SOLVER_MODE": "sat_model", "MOCK_MODEL_OUT": div_bogus},
            )
            self.assertEqual(r_div_bogus.returncode, 10, f"stdout={r_div_bogus.stdout}\nstderr={r_div_bogus.stderr}")
            d_div_bogus = json.loads(r_div_bogus.stdout)
            self.assertTrue(d_div_bogus["model_divergence"], f"Expected safety model_divergence: {d_div_bogus}")
            self.assertTrue(
                any(r["kind"] == "safety" and r["replay"]["status"] == "model_divergence"
                    and r["replay"]["runtime_result"] == "5" for r in d_div_bogus["results"]),
                f"Expected runtime_result='5' safety model_divergence: {d_div_bogus['results']}",
            )

            # 2. Controlled mock solver returning bogus `sat` model on `safe_inc`:
            #    Runtime replay executes `safe_inc(5)` -> returns `6` cleanly (passing @ensures & safety),
            #    disagreeing with bogus SMT model (`result = 999`) -> MUST flag `model_divergence: true`!
            smt_dir = tdir / "smt_names"
            r_em = self.run_kova(["verify", "--emit-smt", str(smt_dir), "--fn", "safe_inc", str(p_bug)])
            self.assertEqual(r_em.returncode, 0, r_em.stderr)
            smt_files = sorted(smt_dir.glob("*.smt2"))
            self.assertTrue(smt_files)
            decls = extract_smt_decl_names(smt_files[0].read_text(encoding="utf-8"))
            px_sym = decls["p_x"]
            res_sym = decls.get("result", "result_2")

            bogus_model = f"(({px_sym} #x0000000000000005) ({res_sym} #x00000000000003e7))"
            r_div1 = self.run_kova(
                [
                    "verify", "--json", "--solver", str(self.mock_solver),
                    "--replay-counterexamples", "--fn", "safe_inc", str(p_bug),
                ],
                env_override={"MOCK_SOLVER_MODE": "sat_model", "MOCK_MODEL_OUT": bogus_model},
            )
            self.assertEqual(r_div1.returncode, 10, f"stdout={r_div1.stdout}\nstderr={r_div1.stderr}")
            d_div1 = json.loads(r_div1.stdout)
            self.assertEqual(d_div1["verdict"], "FAILED")
            self.assertTrue(d_div1["model_divergence"], f"Expected model_divergence=True, got: {d_div1}")
            self.assertGreaterEqual(d_div1["summary"]["replay_diverged"], 1)
            self.assertTrue(d_div1["targets"][0]["model_divergence"])
            self.assertTrue(
                any(r["replay"]["status"] == "model_divergence" and r["replay"]["model_divergence"]
                    and r["replay"]["runtime_result"] == "6" for r in d_div1["results"]),
                f"Expected runtime_result='6' model_divergence entry: {d_div1['results']}",
            )

            # 3. Controlled mock solver returning model that violates `@requires(x >= 0 && x <= 100)` (`x = -5`):
            #    Runtime replay traps on `@requires` -> MUST flag `model_divergence: true`!
            bad_req_model = f"(({px_sym} #xfffffffffffffffb) ({res_sym} #xfffffffffffffffc))"
            r_div2 = self.run_kova(
                [
                    "verify", "--json", "--solver", str(self.mock_solver),
                    "--replay-counterexamples", "--fn", "safe_inc", str(p_bug),
                ],
                env_override={"MOCK_SOLVER_MODE": "sat_model", "MOCK_MODEL_OUT": bad_req_model},
            )
            self.assertEqual(r_div2.returncode, 10, f"stdout={r_div2.stdout}\nstderr={r_div2.stderr}")
            d_div2 = json.loads(r_div2.stdout)
            self.assertTrue(d_div2["model_divergence"], f"Expected @requires violation to flag model_divergence: {d_div2}")
            self.assertTrue(
                any(r["replay"]["status"] == "model_divergence" and "@requires" in r["replay"]["detail"]
                    for r in d_div2["results"]),
                f"Expected @requires model_divergence detail: {d_div2['results']}",
            )

            # Human output also surfaces MODEL_DIVERGENCE explicitly!
            r_div_h = self.run_kova(
                [
                    "verify", "--solver", str(self.mock_solver),
                    "--replay-counterexamples", "--fn", "safe_inc", str(p_bug),
                ],
                env_override={"MOCK_SOLVER_MODE": "sat_model", "MOCK_MODEL_OUT": bogus_model},
            )
            self.assertEqual(r_div_h.returncode, 10)
            self.assertIn("MODEL_DIVERGENCE", r_div_h.stdout)

    def test_round2_hardening_replay_injection_build_separation_and_divergence_precision(self) -> None:
        """Regressions for Round-1 blockers #1, #2, #3, #5 and nits."""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # Blocker #1: Code injection payload in solver model -> MUST be rejected as skipped_unreplayable!
            p_inj = tdir / "inj.kova"
            p_inj.write_text(
                "package inj\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn inc_only(x: i64) -> i64 { return x + 1 }\n",
                encoding="utf-8", newline="\n",
            )
            smt_inj = tdir / "smt_inj"
            r_em = self.run_kova(["verify", "--emit-only", "--emit-smt", str(smt_inj), str(p_inj)])
            self.assertEqual(r_em.returncode, 0, r_em.stderr)
            decls = extract_smt_decl_names(sorted(smt_inj.glob("*.smt2"))[0].read_text(encoding="utf-8"))
            px = decls["p_x"]
            res_s = decls.get("result", "result_2")

            inj_model = f'(({px} {{ println("__KOVA_REPLAY_OK__:999"); 5 }}) ({res_s} #x00000000000003e7))'
            r_inj = self.run_kova(
                [
                    "verify", "--json", "--solver", str(self.mock_solver),
                    "--replay-counterexamples", str(p_inj),
                ],
                env_override={"MOCK_SOLVER_MODE": "sat_model", "MOCK_MODEL_OUT": inj_model},
            )
            self.assertEqual(r_inj.returncode, 10, f"stdout={r_inj.stdout}\nstderr={r_inj.stderr}")
            d_inj = json.loads(r_inj.stdout)
            self.assertEqual(d_inj["summary"]["replay_confirmed"], 0)
            self.assertEqual(d_inj["summary"]["replay_diverged"], 0)
            self.assertTrue(
                all(r["replay"]["status"] == "skipped_unreplayable" and r["replay"]["runtime_result"] == ""
                    for r in d_inj["results"]),
                f"Expected skipped_unreplayable on injection payload: {d_inj['results']}",
            )

            # Blocker #1b: SMT-LIB2 indexed BV `(_ bv5 64)` decodes cleanly and replays!
            bv_idx_model = f"(({px} (_ bv5 64)) ({res_s} (_ bv999 64)))"
            r_bvi = self.run_kova(
                [
                    "verify", "--json", "--solver", str(self.mock_solver),
                    "--replay-counterexamples", str(p_inj),
                ],
                env_override={"MOCK_SOLVER_MODE": "sat_model", "MOCK_MODEL_OUT": bv_idx_model},
            )
            self.assertEqual(r_bvi.returncode, 10, f"stdout={r_bvi.stdout}\nstderr={r_bvi.stderr}")
            d_bvi = json.loads(r_bvi.stdout)
            self.assertTrue(d_bvi["model_divergence"])
            self.assertTrue(
                any(r["replay"]["status"] == "model_divergence" and r["replay"]["runtime_result"] == "6"
                    for r in d_bvi["results"]),
                f"Expected decoded (_ bv5 64) replay runtime_result=6: {d_bvi['results']}",
            )

            # Blocker #5: Solver stderr `(error ...)` on `unsat` AND `unknown` with exit != 0 -> INFRA_ERROR!
            for bad_mode in ("unsat_stderr_error", "unknown_nonzero"):
                with self.subTest(bad_mode=bad_mode):
                    r_bad = self.run_kova(
                        ["verify", "--json", "--solver", str(self.mock_solver), str(p_inj)],
                        env_override={"MOCK_SOLVER_MODE": bad_mode},
                    )
                    self.assertEqual(r_bad.returncode, 2, f"mode={bad_mode} stdout={r_bad.stdout}\nstderr={r_bad.stderr}")
                    d_bad = json.loads(r_bad.stdout)
                    self.assertEqual(d_bad["verdict"], "INFRA_ERROR")
                    self.assertTrue(all(r["raw_solver_verdict"] == "malformed" for r in d_bad["results"]))

            # Blocker #2: Uncompilable replay harness (missing sibling import in replay tmpdir) -> `replay_error`, NEVER `confirmed`!
            p_dep = tdir / "sib_mod.kova"
            p_dep.write_text("package sib_mod\npub const K: i64 = 7\n", encoding="utf-8", newline="\n")
            p_uses_dep = tdir / "uses_sib.kova"
            p_uses_dep.write_text(
                "package uses_sib\n"
                "import sib_mod.{K}\n"
                "@requires(x >= 0 && x <= 10)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn bad_with_dep(x: i64) -> i64 { return x + K }\n",
                encoding="utf-8", newline="\n",
            )
            if self.z3:
                r_uncomp = self.run_kova([
                    "verify", "--json", "--solver", self.z3,
                    "--replay-counterexamples", str(p_uses_dep),
                ])
                self.assertEqual(r_uncomp.returncode, 10, f"stdout={r_uncomp.stdout}\nstderr={r_uncomp.stderr}")
                d_uncomp = json.loads(r_uncomp.stdout)
                failed_u = [r for r in d_uncomp["results"] if r["status"] == "failed"]
                self.assertTrue(failed_u)
                self.assertTrue(
                    all(r["replay"]["status"] == "replay_error" for r in failed_u),
                    f"Compile failure in replay MUST be replay_error, never confirmed: {failed_u}",
                )

                # Blocker #2: i32::MIN / i16::MIN / i8::MIN, non-scalar return, and `fn main()` replay cleanly!
                p_edge = tdir / "replay_edges.kova"
                p_edge.write_text(
                    "package replay_edges\n"
                    "@requires(x == -2147483648)\n"
                    "@ensures(res => res > 0)\n"
                    "pub fn hit_i32_min(x: i32) -> i32 { return x }\n\n"
                    "@requires(x == -128)\n"
                    "@ensures(res => res > 0)\n"
                    "pub fn hit_i8_min(x: i8) -> i8 { return x }\n\n"
                    "@requires(x >= 0 && x <= 10)\n"
                    "@ensures(res => res.0 > 100)\n"
                    "pub fn hit_tuple_ret(x: i64) -> (i64, i64) { return (x, x) }\n\n"
                    "@ensures(res => res == 1)\n"
                    "pub fn main() -> i64 { return 0 }\n",
                    encoding="utf-8", newline="\n",
                )
                for fn_name in ("hit_i32_min", "hit_i8_min", "hit_tuple_ret", "main"):
                    with self.subTest(edge_fn=fn_name):
                        r_ed = self.run_kova([
                            "verify", "--json", "--solver", self.z3,
                            "--replay-counterexamples", "--fn", fn_name, str(p_edge),
                        ])
                        self.assertEqual(r_ed.returncode, 10, f"fn={fn_name} stdout={r_ed.stdout}\nstderr={r_ed.stderr}")
                        d_ed = json.loads(r_ed.stdout)
                        failed_ed = [r for r in d_ed["results"] if r["status"] == "failed"]
                        self.assertTrue(failed_ed, f"Expected failed goal for {fn_name}")
                        self.assertTrue(
                            all(r["replay"]["status"] == "confirmed" and not r["replay"]["model_divergence"]
                                for r in failed_ed),
                            f"Expected clean confirmed replay for {fn_name}: {failed_ed}",
                        )

                # Blocker #3: `call_requires_<callee>` AND ghost `@ensures` alongside passing debug `@ensures`!
                p_prec = tdir / "replay_precision.kova"
                p_prec.write_text(
                    "package replay_precision\n"
                    "import std.contracts.axioms.{GhostSet}\n\n"
                    "@requires(x > 0)\n"
                    "@ensures(res => res == x)\n"
                    "pub fn must_pos(x: i64) -> i64 { return x }\n\n"
                    "@requires(x >= 0 && x <= 10)\n"
                    "@ensures(res => res >= 0)\n"
                    "pub fn caller_bad_arg(x: i64) -> i64 { return must_pos(x) }\n\n"
                    "@requires(x >= 0 && x <= 10)\n"
                    "@ensures(res => res >= 0)\n"
                    "@ensures(res => GhostSet[i64].empty().contains(res))\n"
                    "pub fn ghost_ensures_fail(x: i64) -> i64 { return x }\n",
                    encoding="utf-8", newline="\n",
                )
                for fn_name in ("caller_bad_arg", "ghost_ensures_fail"):
                    with self.subTest(prec_fn=fn_name):
                        r_pr = self.run_kova([
                            "verify", "--json", "--solver", self.z3,
                            "--replay-counterexamples", "--fn", fn_name, str(p_prec),
                        ])
                        self.assertEqual(r_pr.returncode, 10, f"fn={fn_name} stdout={r_pr.stdout}\nstderr={r_pr.stderr}")
                        d_pr = json.loads(r_pr.stdout)
                        self.assertFalse(d_pr["model_divergence"], f"Unexpected model_divergence for {fn_name}: {d_pr}")
                        failed_pr = [r for r in d_pr["results"] if r["status"] == "failed"]
                        self.assertTrue(failed_pr)
                        self.assertTrue(
                            all(r["replay"]["status"] == "confirmed" and not r["replay"]["model_divergence"]
                                for r in failed_pr),
                            f"Expected confirmed replay (no false model_divergence) for {fn_name}: {failed_pr}",
                        )

                # Nit: deduplicated builtin.assume across loop unrolls!
                p_loop_ba = tdir / "loop_ba.kova"
                p_loop_ba.write_text(
                    "package loop_ba\n"
                    "@requires(x >= 0 && x <= 5)\n"
                    "@ensures(res => res >= 0)\n"
                    "pub fn loop_with_assume(x: i64) -> i64 {\n"
                    "    let mut i: i64 = 0\n"
                    "    let mut acc: i64 = x\n"
                    "    while i < 3 {\n"
                    "        builtin.assume(acc <= 100)\n"
                    "        acc = acc + 1\n"
                    "        i = i + 1\n"
                    "    }\n"
                    "    return acc\n"
                    "}\n",
                    encoding="utf-8", newline="\n",
                )
                r_lba = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_loop_ba)])
                self.assertEqual(r_lba.returncode, 0, f"stdout={r_lba.stdout}\nstderr={r_lba.stderr}")
                d_lba = json.loads(r_lba.stdout)
                self.assertEqual(d_lba["summary"]["builtin_assume_count"], 1)
                self.assertEqual(len(d_lba["builtin_assumes"]), 1)
                self.assertEqual(d_lba["targets"][0]["builtin_assume_count"], 1)

    def test_round2_hardening_receipt_tcb_tampering_and_axiom_parser(self) -> None:
        """Regressions for Round-1 blocker #4 (TCB/evidence receipt digest binding & axiom parser)."""
        if not self.z3:
            self.skipTest("z3 not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            std_copy = tdir / "std_copy"
            shutil.copytree(ROOT / "std", std_copy)
            p_src = tdir / "tcb_hard.kova"
            p_src.write_text(
                "package tcb_hard\n"
                "import std.contracts.axioms.{GhostSet, axiom_rc_is_unique}\n\n"
                "@requires(rc == 1)\n"
                "@ensures(res => res && axiom_rc_is_unique(rc))\n"
                "pub fn uses_rc(rc: u64) -> bool { return rc == 1 }\n\n"
                "@ensures(res => !GhostSet[i64].empty().insert(k).remove(k).contains(k))\n"
                "pub fn uses_gset_remove(k: i64) -> bool { return true }\n",
                encoding="utf-8", newline="\n",
            )
            rec_path = tdir / "tcb_hard.receipt.json"
            r_emit = self.run_kova(
                ["verify", "--json", "--solver", self.z3, "--emit-receipt", str(rec_path), str(p_src)],
                env_override={"KOVA_STD_DIR": str(std_copy)},
            )
            self.assertEqual(r_emit.returncode, 0, f"stdout={r_emit.stdout}\nstderr={r_emit.stderr}")
            base_rec = json.loads(rec_path.read_text(encoding="utf-8"))

            # 1. Tampering ANY TCB/evidence/targets field MUST fail --check-receipt with STALE (exit 11)!
            tamper_cases: list[tuple[str, dict]] = []
            c1 = json.loads(json.dumps(base_rec))
            c1["tcb"]["used_axioms"][0]["targets"] = ["fake_target"]
            tamper_cases.append(("used_axioms.targets", c1))

            c2 = json.loads(json.dumps(base_rec))
            c2["tcb"]["used_axioms"][0]["axiom_id"] = "FAKE"
            tamper_cases.append(("used_axioms.axiom_id", c2))

            c3 = json.loads(json.dumps(base_rec))
            c3["tcb"]["trusted_entry_points"] = []
            tamper_cases.append(("trusted_entry_points", c3))

            c4 = json.loads(json.dumps(base_rec))
            c4["targets"] = []
            tamper_cases.append(("targets_empty", c4))

            c5 = json.loads(json.dumps(base_rec))
            c5["evidence"]["debug_runtime_guards_do_not_prove"] = False
            tamper_cases.append(("debug_guards_flag", c5))

            for label, doc in tamper_cases:
                with self.subTest(tamper=label):
                    tp = tdir / f"tampered_{label}.json"
                    tp.write_text(json.dumps(doc), encoding="utf-8", newline="\n")
                    r_t = self.run_kova(
                        ["verify", "--json", "--solver", self.z3, "--check-receipt", str(tp), str(p_src)],
                        env_override={"KOVA_STD_DIR": str(std_copy)},
                    )
                    self.assertEqual(r_t.returncode, 11, f"Tamper `{label}` must be STALE! stdout={r_t.stdout}")
                    d_t = json.loads(r_t.stdout)
                    self.assertEqual(d_t["verdict"], "STALE")
                    self.assertFalse(d_t["receipt_fresh"])

            # 2. Deleting `GhostSet.remove` MUST report `"removed"` (NOT fall through to `GhostMap.remove` as `"changed"`)!
            ax_path = std_copy / "contracts" / "axioms.kova"
            orig_ax = ax_path.read_bytes().decode("utf-8")
            newline = "\r\n" if "\r\n" in orig_ax else "\n"

            def replace_once(old: str, new: str) -> str:
                return orig_ax.replace(old.replace("\n", newline), new.replace("\n", newline), 1)

            try:
                no_gset_remove = replace_once(
                    "    @ghost @pure @no_suspend\n"
                    "    pub fn remove(self, key: K) -> GhostSet[K] { return GhostSet[K] { _tag: 0 } }\n",
                    "",
                )
                self.assertNotEqual(no_gset_remove, orig_ax)
                ax_path.write_bytes(no_gset_remove.encode("utf-8"))
                r_rem = self.run_kova(
                    ["verify", "--json", "--solver", self.z3, "--check-receipt", str(rec_path), str(p_src)],
                    env_override={"KOVA_STD_DIR": str(std_copy)},
                )
                self.assertIn(r_rem.returncode, (2, 11), f"stdout={r_rem.stdout}\nstderr={r_rem.stderr}")
                d_rem = json.loads(r_rem.stdout)
                self.assertIn("uses_gset_remove", d_rem["affected_targets"])
                self.assertTrue(
                    any("tcb axiom removed:" in s and "GhostSet.remove" in s for s in d_rem["stale_reasons"]),
                    f"Expected `removed` (not fall-through to GhostMap.remove): {d_rem['stale_reasons']}",
                )

                # 3. Comment spoofing old `axiom_rc_is_unique` before a mutated body MUST STILL detect drift!
                spoofed = replace_once(
                    "@ghost @pure @no_suspend\n"
                    "pub fn axiom_rc_is_unique(rc: u64) -> bool {\n"
                    "    return rc == 1\n"
                    "}",
                    "/* pub fn axiom_rc_is_unique(rc: u64) -> bool { return rc == 1 } */\n"
                    "@ghost @pure @no_suspend\n"
                    "pub fn axiom_rc_is_unique(rc: u64) -> bool {\n"
                    "    return rc <= 2\n"
                    "}",
                )
                ax_path.write_bytes(spoofed.encode("utf-8"))
                r_sp = self.run_kova(
                    ["verify", "--json", "--solver", self.z3, "--check-receipt", str(rec_path), str(p_src)],
                    env_override={"KOVA_STD_DIR": str(std_copy)},
                )
                self.assertEqual(r_sp.returncode, 11, f"stdout={r_sp.stdout}\nstderr={r_sp.stderr}")
                d_sp = json.loads(r_sp.stdout)
                self.assertIn("uses_rc", d_sp["affected_targets"])
                self.assertTrue(
                    any("tcb axiom changed:" in s and "axiom_rc_is_unique" in s for s in d_sp["stale_reasons"]),
                    f"Comment spoofing must not bypass axiom digest: {d_sp['stale_reasons']}",
                )

                # 4. Space before `(` (`pub fn axiom_rc_is_unique (`) MUST still locate the definition cleanly!
                spaced = orig_ax.replace(
                    "pub fn axiom_rc_is_unique(rc: u64)",
                    "pub fn axiom_rc_is_unique (rc: u64)",
                    1,
                )
                ax_path.write_bytes(spaced.encode("utf-8"))
                rec_spaced = tdir / "spaced.receipt.json"
                r_em_sp = self.run_kova(
                    ["verify", "--json", "--solver", self.z3, "--emit-receipt", str(rec_spaced), str(p_src)],
                    env_override={"KOVA_STD_DIR": str(std_copy)},
                )
                self.assertEqual(r_em_sp.returncode, 0, f"stdout={r_em_sp.stdout}\nstderr={r_em_sp.stderr}")
                d_em_sp = json.loads(r_em_sp.stdout)
                rc_ax = [u for u in d_em_sp["tcb"]["used_axioms"] if u["symbol"].endswith("axiom_rc_is_unique")][0]
                self.assertNotEqual(rc_ax["definition_digest"], "MISSING")
                self.assertEqual(len(rc_ax["definition_digest"]), 64)
            finally:
                ax_path.write_bytes(orig_ax.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
