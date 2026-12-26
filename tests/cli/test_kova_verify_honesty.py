#!/usr/bin/env python3
"""E2E CLI, JSON, receipt, and exit-code honesty tests for `kova verify` (KOV-1817 / RFC 0012)."""

from __future__ import annotations

import hashlib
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
        "build/kova.exe",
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


def compute_tcb_evidence_digest(doc: dict) -> str:
    tcb = doc['tcb']
    evidence = doc['evidence']
    proof = evidence['formal_proof']
    lines = [
        'tcb_evidence:v1',
        f"kernel_version={tcb['kernel_version']}",
        f"used_axioms_count={tcb['used_axioms_count']}",
        f"unused_axioms_excluded={int(tcb['unused_axioms_excluded'])}",
        f"debug_runtime_guards_do_not_prove={int(evidence['debug_runtime_guards_do_not_prove'])}",
    ]
    for key in ('goals_total', 'goals_proved', 'goals_failed', 'goals_timeout',
                'goals_unknown', 'goals_unsupported', 'goals_emitted',
                'mode_a_targets', 'mode_b_targets', 'unverified_targets'):
        lines.append(f'fp_{key}={proof[key]}')

    def row(record, keys):
        def encode(value):
            if isinstance(value, bool):
                return str(int(value))
            if isinstance(value, list):
                return ','.join(value)
            return str(value)
        return '|'.join(encode(record[key]) for key in keys.split())

    lines.append('[used_axioms]')
    for axiom in tcb['used_axioms']:
        lines.append(row(axiom, 'axiom_id symbol definition_digest targets'))
    lines.append('[trusted_entry_points]')
    for entry in tcb['trusted_entry_points']:
        lines.append(row(entry, 'kind name version used_count'))
    lines.append('[debug_runtime_guards]')
    for guard in evidence['debug_runtime_guards']:
        lines.append(row(guard, 'function kind expr file line col enforced_in_debug '
                                'enforced_in_release proves_obligation'))
    lines.append('[targets]')
    for target in doc['targets']:
        target = dict(target, used_axioms=[axiom['symbol'] for axiom in target['used_axioms']])
        lines.append(row(target, 'function ret_type file line col proof_mode trust_mode '
                                 'verdict raw_verdict solver_version goals_total goals_proved '
                                 'goals_failed trusted_premise_count builtin_assume_count '
                                 'debug_guard_count model_divergence used_axioms trusted_entry_points'))
    return hashlib.sha256('\n'.join(lines).encode('utf-8')).hexdigest()


def compute_receipt_digest(doc: dict) -> str:
    s = doc["summary"]
    payload = (
        f"receipt_integrity:v2\nverdict={doc['verdict']}\nstatus={doc['status']}\n"
        f"exit_code={doc['exit_code']}\nfunctions={s['functions']}\ngoals_total={s['goals_total']}\n"
        f"goals_proved={s['goals_proved']}\ngoals_failed={s['goals_failed']}\n"
        f"goals_timeout={s['goals_timeout']}\ngoals_unknown={s['goals_unknown']}\n"
        f"goals_unsupported={s['goals_unsupported']}\ngoals_emitted={s['goals_emitted']}\n"
        f"goals_infra_error={s['goals_infra_error']}\nskipped_targets={s['skipped_targets']}\n"
        f"trusted_premise_count={s['trusted_premise_count']}\n"
        f"builtin_assume_count={s['builtin_assume_count']}\n"
        f"invalidation_digest={doc['invalidation']['invalidation_digest']}"
        f"\ntcb_evidence_digest={compute_tcb_evidence_digest(doc)}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TestKovaVerifyHonesty(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.proved_file = ROOT / "tests/verify/proved_kernels.kova"
        cls.disproved_file = ROOT / "tests/verify/disproved_bugs.kova"
        cls.managers_ok = ROOT / "tests/verify/v2_unsafe_managers.kova"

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

    def test_help_documents_verdicts_and_exit_codes(self) -> None:
        res = self.run_kova(["verify", "--help"])
        self.assertEqual(res.returncode, 0, res.stderr)
        for token in (
            "--filter",
            "--emit-only",
            "--dry-run",
            "--emit-receipt",
            "--check-receipt",
            "--assertion-profile",
            "PROVED",
            "PREMISED",
            "NOT_CHECKED",
            "NO_GOALS",
            "PARTIAL",
            "STALE",
            "TIMEOUT",
            "UNKNOWN",
            "FAILED",
            "INFRA_ERROR",
        ):
            self.assertIn(token, res.stdout)

    def test_scenario_1_no_contracts_file_reports_no_goals_never_proved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "plain.kova"
            p.write_text(
                "package plain_no_contracts\n"
                "pub fn add(a: i64, b: i64) -> i64 { return a + b }\n"
                "pub fn main() -> i64 { return add(1, 2) }\n",
                encoding="utf-8",
            )
            env_no_z3 = {"PATH": path_without_z3(), "Z3_BIN": ""}
            # Works even in export-only mode (no z3 needed for CI portability).
            res_json = self.run_kova(["verify", "--json", "--emit-only", str(p)], env_override=env_no_z3)
            self.assertEqual(res_json.returncode, 0, f"stdout={res_json.stdout}\nstderr={res_json.stderr}")
            payload = json.loads(res_json.stdout)
            self.assertEqual(payload["verdict"], "NO_GOALS")
            self.assertEqual(payload["status"], "no_goals")
            self.assertNotEqual(payload["status"], "proved")
            self.assertEqual(payload["exit_code"], 0)
            self.assertEqual(payload["summary"]["goals_total"], 0)
            self.assertEqual(payload["summary"]["goals_proved"], 0)

            res_human = self.run_kova(["verify", "--emit-only", str(p)], env_override=env_no_z3)
            self.assertEqual(res_human.returncode, 0, f"stdout={res_human.stdout}\nstderr={res_human.stderr}")
            self.assertIn("NO_GOALS", res_human.stdout)
            self.assertNotIn("PROVED", res_human.stdout)

            if self.z3:
                res_z3 = self.run_kova(["verify", "--json", "--solver", self.z3, str(p)])
                self.assertEqual(res_z3.returncode, 0, f"stdout={res_z3.stdout}\nstderr={res_z3.stderr}")
                p_z3 = json.loads(res_z3.stdout)
                self.assertEqual(p_z3["verdict"], "NO_GOALS")
                self.assertEqual(p_z3["status"], "no_goals")
                self.assertEqual(p_z3["summary"]["goals_total"], 0)

    def test_scenario_2_filter_zero_match_reports_no_goals_and_glob_match_works(self) -> None:
        env_no_z3 = {"PATH": path_without_z3(), "Z3_BIN": ""}
        res_zero = self.run_kova(
            ["verify", "--json", "--emit-only", "--filter", "no_such_target_*", str(self.proved_file)],
            env_override=env_no_z3,
        )
        self.assertEqual(res_zero.returncode, 0, f"stdout={res_zero.stdout}\nstderr={res_zero.stderr}")
        payload = json.loads(res_zero.stdout)
        self.assertEqual(payload["verdict"], "NO_GOALS")
        self.assertEqual(payload["status"], "no_goals")
        self.assertNotEqual(payload["status"], "proved")
        self.assertEqual(payload["summary"]["functions"], 0)
        self.assertEqual(payload["summary"]["goals_total"], 0)
        self.assertEqual(payload["scope"]["pattern_filter"], "no_such_target_*")

        res_human = self.run_kova(
            ["verify", "--emit-only", "--filter", "definitely_absent", str(self.proved_file)],
            env_override=env_no_z3,
        )
        self.assertEqual(res_human.returncode, 0, f"stdout={res_human.stdout}\nstderr={res_human.stderr}")
        self.assertIn("NO_GOALS", res_human.stdout)
        self.assertNotIn("PROVED", res_human.stdout)

        if self.z3:
            res_z3_zero = self.run_kova(
                ["verify", "--json", "--solver", self.z3, "--filter", "no_such_target", str(self.proved_file)]
            )
            self.assertEqual(res_z3_zero.returncode, 0, f"stdout={res_z3_zero.stdout}\nstderr={res_z3_zero.stderr}")
            p_zero = json.loads(res_z3_zero.stdout)
            self.assertEqual(p_zero["verdict"], "NO_GOALS")
            self.assertEqual(p_zero["status"], "no_goals")

            res_glob = self.run_kova(
                ["verify", "--json", "--solver", self.z3, "--filter", "clamp*", str(self.proved_file)]
            )
            self.assertEqual(res_glob.returncode, 0, f"stdout={res_glob.stdout}\nstderr={res_glob.stderr}")
            p_glob = json.loads(res_glob.stdout)
            self.assertEqual(p_glob["verdict"], "PROVED")
            self.assertEqual(p_glob["status"], "proved")
            self.assertGreaterEqual(p_glob["summary"]["goals_proved"], 1)
            self.assertTrue(all(r["function"].startswith("clamp") for r in p_glob["results"]))

    def test_scenario_3_uninstantiated_generic_reports_no_goals_with_traceable_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "uninst_generic.kova"
            p.write_text(
                "package uninst_gen\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res == n + 1)\n"
                "pub fn generic_inc[T](_tag: T, n: i64) -> i64 {\n"
                "    return n + 1\n"
                "}\n",
                encoding="utf-8",
            )
            env_no_z3 = {"PATH": path_without_z3(), "Z3_BIN": ""}
            res = self.run_kova(["verify", "--json", "--emit-only", str(p)], env_override=env_no_z3)
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            payload = json.loads(res.stdout)
            self.assertEqual(payload["verdict"], "NO_GOALS")
            self.assertEqual(payload["status"], "no_goals")
            self.assertEqual(payload["summary"]["goals_total"], 0)
            self.assertEqual(payload["summary"]["skipped_targets"], 1)
            skips = payload["skipped_targets"]
            self.assertEqual(len(skips), 1)
            self.assertEqual(skips[0]["function"], "generic_inc")
            self.assertEqual(skips[0]["reason"], "uninstantiated_generic")
            self.assertGreater(skips[0]["line"], 0)
            self.assertIn("generic_inc", skips[0]["detail"])

            res_human = self.run_kova(["verify", "--emit-only", str(p)], env_override=env_no_z3)
            self.assertEqual(res_human.returncode, 0, f"stdout={res_human.stdout}\nstderr={res_human.stderr}")
            self.assertIn("[SKIPPED]", res_human.stdout)
            self.assertIn("uninstantiated_generic", res_human.stdout)
            self.assertIn("NO_GOALS", res_human.stdout)

            # Positive control: once instantiated, the concrete specialization is verified & PROVED.
            if self.z3:
                p_inst = Path(tmp) / "inst_generic.kova"
                p_inst.write_text(
                    "package inst_gen\n"
                    "@requires(n >= 0 && n <= 100)\n"
                    "@ensures(res => res == n + 1)\n"
                    "pub fn generic_inc[T](_tag: T, n: i64) -> i64 {\n"
                    "    return n + 1\n"
                    "}\n"
                    "@requires(x >= 0 && x <= 50)\n"
                    "@ensures(res => res == x + 1)\n"
                    "pub fn call_inst(x: i64) -> i64 {\n"
                    "    return generic_inc[i64](0, x)\n"
                    "}\n",
                    encoding="utf-8",
                )
                r_inst = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_inst)])
                self.assertEqual(r_inst.returncode, 0, f"stdout={r_inst.stdout}\nstderr={r_inst.stderr}")
                p_i = json.loads(r_inst.stdout)
                self.assertEqual(p_i["verdict"], "PROVED")
                self.assertEqual(p_i["status"], "proved")
                self.assertEqual(p_i["summary"]["skipped_targets"], 0)
                self.assertGreaterEqual(p_i["summary"]["goals_proved"], 2)

    def test_scenario_4_partial_coverage_never_proved_and_lists_all_skips(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            # 4a: Proved concrete function + uninstantiated generic with contracts -> PARTIAL (exit 10).
            p_mix_gen = Path(tmp) / "partial_generic.kova"
            p_mix_gen.write_text(
                "package partial_gen\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn ok_inc(x: i64) -> i64 { return x + 1 }\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res == n + 1)\n"
                "pub fn uninst_gen[T](_tag: T, n: i64) -> i64 { return n + 1 }\n",
                encoding="utf-8",
            )
            r_gen = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_mix_gen)])
            self.assertEqual(r_gen.returncode, 10, f"stdout={r_gen.stdout}\nstderr={r_gen.stderr}")
            pg = json.loads(r_gen.stdout)
            self.assertEqual(pg["verdict"], "PARTIAL")
            self.assertEqual(pg["status"], "partial")
            self.assertNotEqual(pg["status"], "proved")
            self.assertEqual(pg["exit_code"], 10)
            self.assertGreaterEqual(pg["summary"]["goals_proved"], 1)
            self.assertEqual(pg["summary"]["skipped_targets"], 1)
            self.assertEqual(pg["skipped_targets"][0]["function"], "uninst_gen")
            self.assertEqual(pg["skipped_targets"][0]["reason"], "uninstantiated_generic")

            r_gen_h = self.run_kova(["verify", "--solver", self.z3, str(p_mix_gen)])
            self.assertEqual(r_gen_h.returncode, 10)
            self.assertIn("PARTIAL", r_gen_h.stdout)
            self.assertIn("[SKIPPED]", r_gen_h.stdout)

            # 4b: Proved concrete function + unsupported concrete function -> PARTIAL (exit 10).
            p_mix_unsup = Path(tmp) / "partial_unsup.kova"
            p_mix_unsup.write_text(
                "package partial_unsup\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn ok_inc(x: i64) -> i64 { return x + 1 }\n"
                "@ensures(res => res > builtin.size_of[i64]())\n"
                "pub fn unsup_fn() -> i64 { return 16 }\n",
                encoding="utf-8",
            )
            r_unsup = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_mix_unsup)])
            self.assertEqual(r_unsup.returncode, 10, f"stdout={r_unsup.stdout}\nstderr={r_unsup.stderr}")
            pu = json.loads(r_unsup.stdout)
            self.assertEqual(pu["verdict"], "PARTIAL")
            self.assertEqual(pu["status"], "partial")
            self.assertGreaterEqual(pu["summary"]["goals_proved"], 1)
            self.assertEqual(pu["summary"]["goals_unsupported"], 1)
            self.assertEqual(pu["summary"]["skipped_targets"], 1)
            self.assertEqual(pu["skipped_targets"][0]["function"], "unsup_fn")
            self.assertEqual(pu["skipped_targets"][0]["reason"], "unsupported")
            self.assertTrue(pu["skipped_targets"][0]["detail"])

    def test_scenario_5_export_only_and_dry_run_report_not_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            smt_dir = Path(tmp) / "smt_out"
            env_no_z3 = {"PATH": path_without_z3(), "Z3_BIN": ""}
            # 5a: --emit-smt2 without z3 -> NOT_CHECKED (exit 0).
            r_emit = self.run_kova(
                ["verify", "--json", "--emit-smt2", str(smt_dir), str(self.proved_file)],
                env_override=env_no_z3,
            )
            self.assertEqual(r_emit.returncode, 0, f"stdout={r_emit.stdout}\nstderr={r_emit.stderr}")
            pe = json.loads(r_emit.stdout)
            self.assertEqual(pe["verdict"], "NOT_CHECKED")
            self.assertEqual(pe["status"], "not_checked")
            self.assertEqual(pe["exit_code"], 0)
            self.assertTrue(pe["scope"]["export_only"])
            self.assertGreaterEqual(pe["summary"]["goals_emitted"], 10)
            self.assertEqual(pe["summary"]["goals_proved"], 0)
            self.assertGreaterEqual(len(list(smt_dir.glob("*.smt2"))), 10)

            # 5b: --emit-only and --dry-run skip solver even when z3 IS installed -> NOT_CHECKED (exit 0).
            for flag in ("--emit-only", "--dry-run"):
                with self.subTest(flag=flag):
                    r_dry = self.run_kova(["verify", "--json", flag, str(self.proved_file)])
                    self.assertEqual(r_dry.returncode, 0, f"stdout={r_dry.stdout}\nstderr={r_dry.stderr}")
                    pd = json.loads(r_dry.stdout)
                    self.assertEqual(pd["verdict"], "NOT_CHECKED")
                    self.assertEqual(pd["status"], "not_checked")
                    self.assertEqual(pd["summary"]["goals_proved"], 0)
                    self.assertGreaterEqual(pd["summary"]["goals_emitted"], 10)

            r_dry_h = self.run_kova(["verify", "--dry-run", str(self.proved_file)])
            self.assertEqual(r_dry_h.returncode, 0)
            self.assertIn("NOT_CHECKED", r_dry_h.stdout)

    def test_scenario_6_failed_timeout_and_infra_error_preserved(self) -> None:
        # 6a: Missing/invalid solver -> INFRA_ERROR (exit 2) in both JSON and human modes.
        r_bad_solver = self.run_kova(
            ["verify", "--json", "--solver", "nonexistent_z3_binary_kov1817", str(self.proved_file)]
        )
        self.assertEqual(r_bad_solver.returncode, 2, f"stdout={r_bad_solver.stdout}\nstderr={r_bad_solver.stderr}")
        pi = json.loads(r_bad_solver.stdout)
        self.assertEqual(pi["verdict"], "INFRA_ERROR")
        self.assertEqual(pi["status"], "infra_error")
        self.assertEqual(pi["exit_code"], 2)
        self.assertIn("nonexistent_z3_binary_kov1817", pi["error"])

        r_bad_human = self.run_kova(
            ["verify", "--solver", "nonexistent_z3_binary_kov1817", str(self.proved_file)]
        )
        self.assertEqual(r_bad_human.returncode, 2)
        self.assertIn("INFRA_ERROR", r_bad_human.stderr)

        if not self.z3:
            self.skipTest("z3 not installed in environment")

        # 6b: Real counterexample -> FAILED (exit 10).
        r_fail = self.run_kova(
            ["verify", "--json", "--solver", self.z3, "--fn", "buggy_add_overflow", str(self.disproved_file)]
        )
        self.assertEqual(r_fail.returncode, 10, f"stdout={r_fail.stdout}\nstderr={r_fail.stderr}")
        pf = json.loads(r_fail.stdout)
        self.assertEqual(pf["verdict"], "FAILED")
        self.assertEqual(pf["status"], "failed")
        self.assertEqual(pf["exit_code"], 10)
        self.assertGreaterEqual(pf["summary"]["goals_failed"], 1)

        # 6c: Real solver timeout via tiny --timeout-ms on nonlinear 64-bit BV factorization -> TIMEOUT (exit 10).
        with tempfile.TemporaryDirectory() as tmp:
            p_to = Path(tmp) / "timeout_mul.kova"
            p_to.write_text(
                "package timeout_mul\n"
                "@requires(a > 1000000000 && b > 1000000000 && c > 1000000000 && d > 1000000000)\n"
                "@requires(a < 2000000000 && b < 2000000000 && c < 2000000000 && d < 2000000000)\n"
                "@ensures(res => res != 1311768467463790321)\n"
                "pub fn hard_factor(a: u64, b: u64, c: u64, d: u64) -> u64 {\n"
                "    let p1 = a * b\n"
                "    let p2 = c * d\n"
                "    return p1 * p2\n"
                "}\n",
                encoding="utf-8",
            )
            r_to = self.run_kova(
                ["verify", "--json", "--solver", self.z3, "--timeout-ms", "1", str(p_to)]
            )
            self.assertEqual(r_to.returncode, 10, f"stdout={r_to.stdout}\nstderr={r_to.stderr}")
            pto = json.loads(r_to.stdout)
            self.assertEqual(pto["verdict"], "TIMEOUT")
            self.assertEqual(pto["status"], "timeout")
            self.assertEqual(pto["exit_code"], 10)
            self.assertGreaterEqual(pto["summary"]["goals_timeout"], 1)
            self.assertTrue(any(r["status"] == "timeout" for r in pto["results"]))

            r_to_h = self.run_kova(["verify", "--solver", self.z3, "--timeout-ms", "1", str(p_to)])
            self.assertEqual(r_to_h.returncode, 10)
            self.assertIn("TIMEOUT", r_to_h.stdout)

            # 6d: All-unsupported target (0 proved) -> UNKNOWN (exit 10), distinct from TIMEOUT and PARTIAL.
            p_unk = Path(tmp) / "only_unsup.kova"
            p_unk.write_text(
                "package only_unsup\n"
                "@ensures(res => res > builtin.size_of[i64]())\n"
                "pub fn unsup_only() -> i64 { return 16 }\n",
                encoding="utf-8",
            )
            r_unk = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_unk)])
            self.assertEqual(r_unk.returncode, 10, f"stdout={r_unk.stdout}\nstderr={r_unk.stderr}")
            punk = json.loads(r_unk.stdout)
            self.assertEqual(punk["verdict"], "UNKNOWN")
            self.assertEqual(punk["status"], "unknown")
            self.assertEqual(punk["exit_code"], 10)
            self.assertEqual(punk["summary"]["goals_unsupported"], 1)
            self.assertEqual(punk["summary"]["skipped_targets"], 1)

            # 6e: Conflicting --fn and --filter flags rejected with exit 2.
            r_conflict = self.run_kova(
                ["verify", "--fn", "clamp_i32", "--filter", "clamp*", str(self.proved_file)]
            )
            self.assertEqual(r_conflict.returncode, 2)
            self.assertIn("cannot be combined", r_conflict.stderr)

    def test_scenario_7_proved_vs_premised_and_shared_receipt_staleness(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 7a: Pure PROVED vs @trusted_premise PREMISED vs builtin.assume PREMISED.
            dep_file = tdir / "helper_dep.kova"
            dep_file.write_text(
                "package helper_dep\n"
                "pub const STEP: i64 = 1\n",
                encoding="utf-8",
            )
            pure_file = tdir / "pure_ok.kova"
            pure_file.write_text(
                "package pure_ok\n"
                "import helper_dep.{STEP}\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x + STEP)\n"
                "pub fn step_inc(x: i64) -> i64 {\n"
                "    return x + STEP\n"
                "}\n",
                encoding="utf-8",
            )
            receipt_path = tdir / "pure.receipt.json"
            facts_path = tdir / "pure.facts.json"
            r_pure = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--emit-receipt", str(receipt_path),
                "--emit-facts", str(facts_path),
                str(pure_file),
            ])
            self.assertEqual(r_pure.returncode, 0, f"stdout={r_pure.stdout}\nstderr={r_pure.stderr}")
            p_pure = json.loads(r_pure.stdout)
            self.assertEqual(p_pure["verdict"], "PROVED")
            self.assertEqual(p_pure["status"], "proved")
            self.assertEqual(p_pure["summary"]["trusted_premise_count"], 0)
            self.assertEqual(p_pure["summary"]["builtin_assume_count"], 0)

            # Verify shared scope/identity/invalidation fields across report, receipt, and PCO facts.
            receipt_doc = json.loads(receipt_path.read_text(encoding="utf-8"))
            facts_doc = json.loads(facts_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt_doc["schema"], "kova.verify.receipt.v1")
            self.assertEqual(receipt_doc["verdict"], "PROVED")
            self.assertEqual(receipt_doc["scope"], p_pure["scope"])
            self.assertEqual(receipt_doc["identity"], p_pure["identity"])
            self.assertEqual(receipt_doc["invalidation"], p_pure["invalidation"])
            self.assertEqual(facts_doc["scope_digest"], p_pure["invalidation"]["scope_digest"])
            self.assertEqual(facts_doc["invalidation_digest"], p_pure["invalidation"]["invalidation_digest"])
            for k in (
                "scope_digest",
                "config_digest",
                "source_digest",
                "dependency_digest",
                "certificate_digest",
                "invalidation_digest",
            ):
                self.assertEqual(len(receipt_doc["invalidation"][k]), 64, f"Expected SHA-256 hex for {k}")

            # 7b: Fresh receipt check -> exit 0, PROVED, receipt_fresh=True.
            r_fresh = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(receipt_path),
                str(pure_file),
            ])
            self.assertEqual(r_fresh.returncode, 0, f"stdout={r_fresh.stdout}\nstderr={r_fresh.stderr}")
            p_fresh = json.loads(r_fresh.stdout)
            self.assertEqual(p_fresh["verdict"], "PROVED")
            self.assertEqual(p_fresh["status"], "proved")
            self.assertTrue(p_fresh["receipt_fresh"])
            self.assertEqual(p_fresh["stale_reasons"], [])

            # 7c: Assertion config drift (--assertion-profile / --unroll) -> STALE (exit 11).
            r_cfg_stale = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--assertion-profile", "strict",
                "--check-receipt", str(receipt_path),
                str(pure_file),
            ])
            self.assertEqual(r_cfg_stale.returncode, 11, f"stdout={r_cfg_stale.stdout}\nstderr={r_cfg_stale.stderr}")
            p_cfg = json.loads(r_cfg_stale.stdout)
            self.assertEqual(p_cfg["verdict"], "STALE")
            self.assertEqual(p_cfg["status"], "stale")
            self.assertEqual(p_cfg["exit_code"], 11)
            self.assertFalse(p_cfg["receipt_fresh"])
            self.assertTrue(any("config_digest" in m and "assertion_profile" in m for m in p_cfg["stale_reasons"]))
            self.assertFalse(
                any("receipt_digest" in m for m in p_cfg["stale_reasons"]),
                f"Legitimate config drift must not emit spurious receipt_digest error: {p_cfg['stale_reasons']}",
            )

            # 7c2: Unmodified `kova.verify.v1` JSON report accepted directly by `--check-receipt`.
            v1_report_path = tdir / "pure.v1.json"
            v1_report_path.write_text(r_pure.stdout, encoding="utf-8")
            r_v1_fresh = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(v1_report_path),
                str(pure_file),
            ])
            self.assertEqual(r_v1_fresh.returncode, 0, f"stdout={r_v1_fresh.stdout}\nstderr={r_v1_fresh.stderr}")
            p_v1_fresh = json.loads(r_v1_fresh.stdout)
            self.assertEqual(p_v1_fresh["verdict"], "PROVED")
            self.assertTrue(p_v1_fresh["receipt_fresh"])

            # 7c3: Post-finalization I/O error (`--emit-receipt` pointing to directory) overrides receipt_fresh -> INFRA_ERROR (exit 2).
            bad_out_dir = tdir / "existing_dir_as_file"
            bad_out_dir.mkdir()
            r_io_err = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(receipt_path),
                "--emit-receipt", str(bad_out_dir),
                str(pure_file),
            ])
            self.assertEqual(r_io_err.returncode, 2, f"stdout={r_io_err.stdout}\nstderr={r_io_err.stderr}")
            p_io_err = json.loads(r_io_err.stdout)
            self.assertEqual(p_io_err["verdict"], "INFRA_ERROR")
            self.assertEqual(p_io_err["status"], "infra_error")
            self.assertEqual(p_io_err["exit_code"], 2)
            self.assertFalse(p_io_err["receipt_fresh"])
            self.assertIn("failed to write --emit-receipt", p_io_err["error"])

            r_io_err_h = self.run_kova([
                "verify", "--solver", self.z3,
                "--check-receipt", str(receipt_path),
                "--emit-receipt", str(bad_out_dir),
                str(pure_file),
            ])
            self.assertEqual(r_io_err_h.returncode, 2)
            self.assertIn("INFRA_ERROR", r_io_err_h.stderr)
            self.assertNotIn("PROVED", r_io_err_h.stderr)

            # 7d: Certificate digest tampering in cached receipt -> STALE (exit 11).
            bad_cert_path = tdir / "tampered_cert.receipt.json"
            tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
            tampered["invalidation"]["certificate_digest"] = "0" * 64
            bad_cert_path.write_text(json.dumps(tampered), encoding="utf-8")
            r_cert_stale = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(bad_cert_path),
                str(pure_file),
            ])
            self.assertEqual(r_cert_stale.returncode, 11, f"stdout={r_cert_stale.stdout}\nstderr={r_cert_stale.stderr}")
            p_cert = json.loads(r_cert_stale.stdout)
            self.assertEqual(p_cert["verdict"], "STALE")
            self.assertTrue(any("certificate_digest" in m for m in p_cert["stale_reasons"]))

            # 7e: Upstream dependency change (target file untouched!) -> STALE (exit 11).
            dep_file.write_text(
                "package helper_dep\n"
                "pub const STEP: i64 = 2\n",
                encoding="utf-8",
            )
            r_dep_stale = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(receipt_path),
                str(pure_file),
            ])
            self.assertEqual(r_dep_stale.returncode, 11, f"stdout={r_dep_stale.stdout}\nstderr={r_dep_stale.stderr}")
            p_dep = json.loads(r_dep_stale.stdout)
            self.assertEqual(p_dep["verdict"], "STALE")
            self.assertTrue(any("dependency_digest" in m for m in p_dep["stale_reasons"]))
            self.assertFalse(
                any("receipt_digest" in m for m in p_dep["stale_reasons"]),
                f"Legitimate dependency drift must not emit spurious receipt_digest error: {p_dep['stale_reasons']}",
            )

            r_dep_h = self.run_kova([
                "verify", "--solver", self.z3,
                "--check-receipt", str(receipt_path),
                str(pure_file),
            ])
            self.assertEqual(r_dep_h.returncode, 11)
            self.assertIn("STALE", r_dep_h.stdout)

            # 7f: @trusted_premise and builtin.assume -> PREMISED (never conflated with PROVED!).
            p_tp = tdir / "premised_tp.kova"
            p_tp.write_text(
                "package prem_tp\n"
                "@ensures(res => res > 0)\n"
                "pub fn with_tp(x: i64) -> i64 {\n"
                "    unsafe { @trusted_premise(x > 0, reason: \"external invariant\") }\n"
                "    return x\n"
                "}\n",
                encoding="utf-8",
            )
            r_tp = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_tp)])
            self.assertEqual(r_tp.returncode, 0, f"stdout={r_tp.stdout}\nstderr={r_tp.stderr}")
            ptp = json.loads(r_tp.stdout)
            self.assertEqual(ptp["verdict"], "PREMISED")
            self.assertEqual(ptp["status"], "premised")
            self.assertNotEqual(ptp["status"], "proved")
            self.assertEqual(ptp["summary"]["trusted_premise_count"], 1)

            r_tp_h = self.run_kova(["verify", "--solver", self.z3, str(p_tp)])
            self.assertEqual(r_tp_h.returncode, 0)
            self.assertIn("PREMISED", r_tp_h.stdout)

            p_assume = tdir / "premised_assume.kova"
            p_assume.write_text(
                "package prem_assume\n"
                "@ensures(res => res == x + 1)\n"
                "pub fn with_assume(x: i64) -> i64 {\n"
                "    builtin.assume(x >= 0 && x <= 100)\n"
                "    return x + 1\n"
                "}\n",
                encoding="utf-8",
            )
            r_as = self.run_kova(["verify", "--json", "--solver", self.z3, str(p_assume)])
            self.assertEqual(r_as.returncode, 0, f"stdout={r_as.stdout}\nstderr={r_as.stderr}")
            pas = json.loads(r_as.stdout)
            self.assertEqual(pas["verdict"], "PREMISED")
            self.assertEqual(pas["status"], "premised")
            self.assertEqual(pas["summary"]["builtin_assume_count"], 1)

            # 7g: Receipt tampering (forging verdict PREMISED -> PROVED) caught as STALE (exit 11).
            tp_rec = tdir / "premised.receipt.json"
            r_tp_emit = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--emit-receipt", str(tp_rec),
                str(p_tp),
            ])
            self.assertEqual(r_tp_emit.returncode, 0, r_tp_emit.stderr)
            r_tp_fresh = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(tp_rec),
                str(p_tp),
            ])
            self.assertEqual(r_tp_fresh.returncode, 0, r_tp_fresh.stderr)
            ptp_fresh = json.loads(r_tp_fresh.stdout)
            self.assertEqual(ptp_fresh["verdict"], "PREMISED")
            self.assertTrue(ptp_fresh["receipt_fresh"])

            forged = json.loads(tp_rec.read_text(encoding="utf-8"))
            forged["verdict"] = "PROVED"
            forged["status"] = "proved"
            forged_path = tdir / "forged.receipt.json"
            forged_path.write_text(json.dumps(forged), encoding="utf-8")
            r_forged = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(forged_path),
                str(p_tp),
            ])
            self.assertEqual(r_forged.returncode, 11, f"stdout={r_forged.stdout}\nstderr={r_forged.stderr}")
            p_forged = json.loads(r_forged.stdout)
            self.assertEqual(p_forged["verdict"], "STALE")
            self.assertTrue(any("receipt_digest" in m for m in p_forged["stale_reasons"]))

            # 7h: Forged receipt WITH recomputed unkeyed SHA-256 receipt_digest & zeroed premises
            #     against a @trusted_premise file MUST still fail via live count cross-check!
            forged_recomp = json.loads(tp_rec.read_text(encoding="utf-8"))
            forged_recomp["verdict"] = "PROVED"
            forged_recomp["status"] = "proved"
            forged_recomp["exit_code"] = 0
            forged_recomp["summary"]["trusted_premise_count"] = 0
            forged_recomp["receipt_digest"] = compute_receipt_digest(forged_recomp)
            forged_recomp_path = tdir / "forged_recomp.receipt.json"
            forged_recomp_path.write_text(json.dumps(forged_recomp), encoding="utf-8")
            r_fr = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(forged_recomp_path),
                str(p_tp),
            ])
            self.assertEqual(r_fr.returncode, 11, f"stdout={r_fr.stdout}\nstderr={r_fr.stderr}")
            p_fr = json.loads(r_fr.stdout)
            self.assertEqual(p_fr["verdict"], "STALE")
            self.assertFalse(p_fr["receipt_fresh"])
            self.assertTrue(any("live" in m for m in p_fr["stale_reasons"]))

            # 7i: Non-reusable receipts (FAILED, PARTIAL, bogus verdict) rejected as STALE (exit 11).
            fail_rec = tdir / "failed.receipt.json"
            r_fail_emit = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "buggy_add_overflow",
                "--emit-receipt", str(fail_rec),
                str(self.disproved_file),
            ])
            self.assertEqual(r_fail_emit.returncode, 10)
            r_fail_chk = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--fn", "buggy_add_overflow",
                "--check-receipt", str(fail_rec),
                str(self.disproved_file),
            ])
            self.assertEqual(r_fail_chk.returncode, 11, f"stdout={r_fail_chk.stdout}\nstderr={r_fail_chk.stderr}")
            p_fc = json.loads(r_fail_chk.stdout)
            self.assertEqual(p_fc["verdict"], "STALE")
            self.assertFalse(p_fc["receipt_fresh"])
            self.assertTrue(any("non-reusable" in m for m in p_fc["stale_reasons"]))

            bogus_doc = json.loads(tp_rec.read_text(encoding="utf-8"))
            bogus_doc["verdict"] = "BOGUS"
            bogus_doc["status"] = "bogus"
            bogus_doc["receipt_digest"] = compute_receipt_digest(bogus_doc)
            bogus_path = tdir / "bogus.receipt.json"
            bogus_path.write_text(json.dumps(bogus_doc), encoding="utf-8")
            r_bogus = self.run_kova([
                "verify", "--json", "--solver", self.z3,
                "--check-receipt", str(bogus_path),
                str(p_tp),
            ])
            self.assertEqual(r_bogus.returncode, 11, f"stdout={r_bogus.stdout}\nstderr={r_bogus.stderr}")
            p_bogus = json.loads(r_bogus.stdout)
            self.assertEqual(p_bogus["verdict"], "STALE")
            self.assertFalse(p_bogus["receipt_fresh"])


if __name__ == "__main__":
    unittest.main()
