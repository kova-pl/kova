#!/usr/bin/env python3
"""E2E Formal Verification Corpus Tests for KOV-1867, KOV-1869, KOV-1870, KOV-1872.

Covers:
  - KOV-1867: G1 scalar bounds (i64::MIN/MAX, MIN/-1, div/mod by zero), slice bounds
              (negative/end OOB), uninitialized slot read, Option/Result
              invalid unwrap, execution vs proof semantics parity, explicit uncovered
              status, and runtime-check non-removal guarantee.
  - KOV-1869: Tagged payload enums, nested patterns, inactive-variant payload isolation,
              protocol state-machine valid paths, and shortest replayable counterexample
              with explicit `search_bound` reported.
  - KOV-1870: `@decreases` termination for single recursion, mutual recursion, and
              inductive `while` loops across well-founded (PASS), stalled (REJECT), and
              negative/underflow (REJECT) metric classes; partial correctness separated
              from termination status; solver timeout NEVER claims non-termination.
  - KOV-1872: `GhostSet`/`GhostMap` insert/overwrite/remove/empty + bounded range
              quantifiers, concrete runtime container cross-check, defining-package
              anti-hijack enforcement, and explicit `NOT_CHECKED` when backend capability
              is missing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova_bin() -> Path:
    exe = "kova.exe" if os.name == "nt" else "kova"
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
        if os.name == "nt":
            for cand in (p.with_suffix(".exe"), Path(f"{p}.exe")):
                if cand.is_file():
                    return cand
    for rel in (
        f"build/local-dev/{exe}",
        f"build/macos-arm64-release/stage1-bin/{exe}",
        f"build/macos-arm64-release/{exe}",
        f"build/linux-x64-release/stage1-bin/{exe}",
        f"build/linux-x64-release/{exe}",
        f"build/windows-x64-release/stage1-bin/{exe}",
        f"build/windows-x64-release/{exe}",
        f"build/{exe}",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env:
        resolved = shutil.which(z3_env)
        if resolved:
            return resolved
        if Path(z3_env).is_file():
            return z3_env
    return shutil.which("z3")


class TestVerifyCoreCorpus(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.g1_file = ROOT / "tests/verify/g1_scalar_bounds_unwrap.kova"
        cls.enum_file = ROOT / "tests/verify/enum_protocol_state_machine.kova"
        cls.term_file = ROOT / "tests/verify/termination_decreases.kova"
        cls.ghost_file = ROOT / "tests/verify/ghost_containers_quantifiers.kova"

    def run_kova(
        self,
        args: list[str],
        *,
        env_override: dict[str, str] | None = None,
        timeout: int = 90,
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
            timeout=timeout,
        )

    def verify_fn(
        self,
        src_path: Path,
        fn_name: str,
        extra_args: list[str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], dict]:
        assert self.z3 is not None
        cmd = ["verify", "--json", "--solver", self.z3, "--fn", fn_name]
        if extra_args:
            cmd.extend(extra_args)
        cmd.append(str(src_path))
        res = self.run_kova(cmd)
        payload = json.loads(res.stdout)
        return res, payload

    # ── KOV-1867: G1 Scalar, Bounds, Uninit & Unwrap Obligations ──────────────

    def test_kov1867_g1_positive_corpus_proved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        positive_fns = [
            "safe_i64_bounds_add",
            "safe_i64_abs_bounds",
            "safe_i64_div",
            "safe_i64_rem",
            "safe_i64_min_rem_neg_one",
            "safe_slice_read",
            "safe_slice_write_and_read",
            "safe_maybe_uninit_write_then_read",
            "safe_option_unwrap",
            "safe_result_unwrap",
        ]
        for fn_name in positive_fns:
            with self.subTest(fn=fn_name):
                res, payload = self.verify_fn(self.g1_file, fn_name)
                self.assertEqual(res.returncode, 0, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "proved")
                self.assertEqual(payload["summary"]["goals_failed"], 0)
                self.assertEqual(payload["summary"]["goals_unknown"], 0)
                self.assertGreaterEqual(payload["summary"]["goals_proved"], 1)

    def test_kov1867_g1_negative_corpus_disproved_with_concrete_counterexamples(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        negative_cases = [
            ("bug_i64_min_div_neg_one", {"a": "-9223372036854775808", "d": "-1"}),
            ("bug_i64_max_add_overflow", {}),
            ("bug_i64_min_neg_overflow", {"x": "-9223372036854775808"}),
            ("bug_div_by_zero", {"b": "0"}),
            ("bug_mod_by_zero", {"b": "0"}),
            ("bug_slice_neg_index", {}),
            ("bug_slice_end_oob", {}),
            ("bug_uninit_read_direct", {}),
            ("bug_uninit_read_conditional", {"flag": "false"}),
            ("bug_option_invalid_unwrap", {"opt.is_some": "false"}),
            ("bug_result_invalid_unwrap", {"r.is_ok": "false"}),
        ]
        for fn_name, expected_bindings in negative_cases:
            with self.subTest(fn=fn_name):
                res, payload = self.verify_fn(self.g1_file, fn_name)
                self.assertEqual(res.returncode, 10, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "failed")
                failed = [r for r in payload["results"] if r["status"] == "failed"]
                self.assertTrue(failed, f"No failed goal for {fn_name}: {payload}")
                ce_map = {b["name"]: b["value"] for b in failed[0]["counterexample"]}
                for k, v in expected_bindings.items():
                    self.assertEqual(ce_map.get(k), v, f"{fn_name}: expected {k}={v}, got {ce_map}")
                if fn_name == "bug_slice_neg_index":
                    self.assertIn("idx", ce_map)
                    self.assertLess(int(ce_map["idx"]), 0, f"Expected negative idx, got {ce_map}")
                if fn_name == "bug_slice_end_oob":
                    self.assertEqual(ce_map.get("idx"), ce_map.get("xs.len"), f"Expected idx==xs.len, got {ce_map}")

    def test_kov1867_uncovered_constructs_explicitly_marked_unsupported(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        for fn_name in ("uncovered_raw_ptr_uninit_escape", "uncovered_float_arithmetic"):
            with self.subTest(fn=fn_name):
                res, payload = self.verify_fn(self.g1_file, fn_name)
                self.assertEqual(res.returncode, 10, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "unknown")
                self.assertEqual(payload["summary"]["goals_failed"], 0)
                self.assertEqual(payload["summary"]["goals_unknown"], 0)
                self.assertEqual(payload["summary"]["goals_unsupported"], 1)
                self.assertTrue(
                    any(r["kind"] == "unsupported" and r["status"] == "unknown" for r in payload["results"]),
                    f"Expected explicit unsupported/unknown goal for {fn_name}: {payload}",
                )

    def test_kov1867_execution_vs_proof_parity_and_runtime_checks_preserved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        # Extract concrete counterexample inputs directly from Z3 for div/zero, slice OOB, and invalid unwrap.
        _, p_div = self.verify_fn(self.g1_file, "bug_div_by_zero")
        ce_div = {b["name"]: int(b["value"]) for b in p_div["results"][0]["counterexample"]}
        self.assertEqual(ce_div["b"], 0)

        _, p_oob = self.verify_fn(self.g1_file, "bug_slice_neg_index")
        ce_oob = {b["name"]: int(b["value"]) for b in p_oob["results"][0]["counterexample"]}
        self.assertLess(ce_oob["idx"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Positive boundary inputs pass both Z3 proof and compiled runtime execution.
            pos_src = Path(tmp) / "g1_parity_pos.kova"
            pos_src.write_text(
                "package g1_parity_pos\n"
                "const I64_MIN_VAL: i64 = -9223372036854775807 - 1\n"
                "const I64_MAX_VAL: i64 = 9223372036854775807\n"
                "@requires(d != 0 && !(a == I64_MIN_VAL && d == -1))\n"
                "@ensures(res => res == a / d)\n"
                "pub fn safe_div(a: i64, d: i64) -> i64 { return a / d }\n"
                "@requires(opt.is_some())\n"
                "@ensures(res => Some(res) == opt)\n"
                "pub fn safe_opt(opt: Option[i64]) -> i64 { return opt ?? { trap(); return 0 } }\n"
                "@requires(r.is_ok())\n"
                "@ensures(res => Ok(res) == r)\n"
                "pub fn safe_res(r: Result[i64, i64]) -> i64 { return r catch { trap(); return 0 } }\n"
                "pub fn main() -> i64 {\n"
                "    if safe_div(I64_MIN_VAL, 2) != -4611686018427387904 { return 1 }\n"
                "    if safe_div(I64_MAX_VAL, -1) != -9223372036854775807 { return 2 }\n"
                "    if safe_opt(Some(42)) != 42 { return 3 }\n"
                "    if safe_res(Ok(99)) != 99 { return 4 }\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            # Emit PCO facts (must NEVER cause default builds to strip runtime checks!).
            facts_path = Path(tmp) / "pco_facts.json"
            rv = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(facts_path), str(pos_src)])
            self.assertEqual(rv.returncode, 0, f"stdout={rv.stdout}\nstderr={rv.stderr}")
            self.assertTrue(facts_path.is_file())

            rr = self.run_kova(["run", "--release", str(pos_src)])
            self.assertEqual(rr.returncode, 0, f"stdout={rr.stdout}\nstderr={rr.stderr}")

            # 2. Negative counterexample inputs MUST trap at runtime in BOTH debug and --release
            #    (proving execution/proof parity AND runtime checks are NEVER removed by default).
            trap_programs = {
                "div_zero": (
                    "package parity_div\n"
                    "fn buggy(a: i64, b: i64) -> i64 { return a / b }\n"
                    f"pub fn main() -> i64 {{ return buggy({ce_div.get('a', 1)}, {ce_div['b']}) }}\n"
                ),
                "slice_neg": (
                    "package parity_oob\n"
                    "fn buggy(xs: []i64, idx: i64) -> i64 { return xs[idx] }\n"
                    f"pub fn main() -> i64 {{ let a = [10, 20, 30]; return buggy(a[..], {ce_oob['idx']}) }}\n"
                ),
                "opt_unwrap": (
                    "package parity_opt\n"
                    "fn buggy(opt: Option[i64]) -> i64 { return opt ?? { trap(); return 0 } }\n"
                    "pub fn main() -> i64 { let x: Option[i64] = None; return buggy(x) }\n"
                ),
                "res_unwrap": (
                    "package parity_res\n"
                    "fn buggy(r: Result[i64, i64]) -> i64 { return r catch { trap(); return 0 } }\n"
                    "pub fn main() -> i64 { let x: Result[i64, i64] = Err(7); return buggy(x) }\n"
                ),
            }
            for tag, src in trap_programs.items():
                p = Path(tmp) / f"{tag}.kova"
                p.write_text(src, encoding="utf-8")
                for mode_args in ([], ["--release"]):
                    with self.subTest(trap=tag, mode=mode_args):
                        rt = self.run_kova(["run", *mode_args, str(p)])
                        self.assertNotEqual(
                            rt.returncode,
                            0,
                            f"{tag} ({mode_args}) MUST trap at runtime (checks never silently removed!)",
                        )

    # ── KOV-1869: Tagged Payload Enums & Protocol State Transitions ───────────

    def test_kov1869_payload_enums_nested_patterns_and_valid_protocol_proved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        for fn_name in (
            "nested_pattern_dispatch_proved",
            "inactive_variant_cannot_provide_payload_proved",
            "valid_protocol_handshake_proved",
            "bounded_protocol_valid_trace_proved",
        ):
            with self.subTest(fn=fn_name):
                res, payload = self.verify_fn(self.enum_file, fn_name, ["--unroll", "4"])
                self.assertEqual(res.returncode, 0, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "proved")
                self.assertEqual(payload["summary"]["goals_failed"], 0)
                if fn_name == "bounded_protocol_valid_trace_proved":
                    self.assertTrue(
                        any(r["proof_mode"] == "bounded" and "search_bound=4" in r["detail"] for r in payload["results"]),
                        f"Expected explicit search_bound=4 in bounded trace results: {payload}",
                    )

    def test_kov1869_inactive_variant_disproved_and_shortest_replayable_counterexample(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        # 1. Inactive variant cannot provide valid payload.
        r_inact, p_inact = self.verify_fn(self.enum_file, "bug_inactive_variant_payload_claim")
        self.assertEqual(r_inact.returncode, 10, f"stdout={r_inact.stdout}\nstderr={r_inact.stderr}")
        self.assertEqual(p_inact["status"], "failed")
        ce_inact = {b["name"]: b["value"] for b in p_inact["results"][0]["counterexample"]}
        self.assertIn("st.tag", ce_inact, f"Expected concrete enum tag in counterexample: {ce_inact}")

        # 2. Illegal transition `Idle -> Active` skipping Auth: shortest CE MUST have `trace_steps == 1`!
        with tempfile.TemporaryDirectory() as tmp:
            smt_dir = Path(tmp) / "smt_proto"
            r1, p1 = self.verify_fn(
                self.enum_file,
                "bug_skip_auth_shortest_ce",
                ["--unroll", "4", "--emit-smt2", str(smt_dir)],
            )
            self.assertEqual(r1.returncode, 10, f"stdout={r1.stdout}\nstderr={r1.stderr}")
            failed1 = [r for r in p1["results"] if r["status"] == "failed"]
            self.assertTrue(failed1, f"Expected failed goal: {p1}")
            self.assertIn("search_bound=4", failed1[0]["detail"])
            ce1 = {b["name"]: b["value"] for b in failed1[0]["counterexample"]}
            self.assertEqual(int(ce1["trace_steps"]), 1, f"Expected shortest 1-step CE, got {ce1}")
            self.assertEqual(int(ce1["e0"]), 8, f"Expected e0==8 illegal skip-auth event, got {ce1}")

            # Verify `.smt2` explicitly documents `search_bound: 4`.
            smt_texts = [p.read_text(encoding="utf-8") for p in smt_dir.glob("*.smt2")]
            self.assertTrue(any("search_bound: 4" in t for t in smt_texts))

            # 3. Illegal transition `Idle -> Closed -> Active` (reopen): shortest CE MUST have `trace_steps == 2`!
            r2, p2 = self.verify_fn(self.enum_file, "bug_illegal_reopen_shortest_ce", ["--unroll", "4"])
            self.assertEqual(r2.returncode, 10, f"stdout={r2.stdout}\nstderr={r2.stderr}")
            failed2 = [r for r in p2["results"] if r["status"] == "failed"]
            self.assertTrue(failed2, f"Expected failed goal: {p2}")
            self.assertIn("search_bound=4", failed2[0]["detail"])
            ce2 = {b["name"]: b["value"] for b in failed2[0]["counterexample"]}
            self.assertEqual(int(ce2["trace_steps"]), 2, f"Expected shortest 2-step CE, got {ce2}")
            self.assertEqual(int(ce2["e0"]), 4, f"Expected step 0 to close (e0==4), got {ce2}")
            self.assertEqual(int(ce2["e1"]), 9, f"Expected step 1 to reopen (e1==9), got {ce2}")

            # 4. Replay the exact Z3 shortest counterexample in a compiled Kova harness!
            replay_src = Path(tmp) / "replay_proto.kova"
            replay_src.write_text(
                self.enum_file.read_text(encoding="utf-8")
                + "\npub fn main() -> i64 {\n"
                + f"    let bad1 = bug_skip_auth_shortest_ce({int(ce1['steps'])}, {int(ce1['e0'])}, {int(ce1['e1'])}, {int(ce1['e2'])}, {int(ce1['e3'])})\n"
                + f"    let bad2 = bug_illegal_reopen_shortest_ce({int(ce2['steps'])}, {int(ce2['e0'])}, {int(ce2['e1'])}, {int(ce2['e2'])}, {int(ce2['e3'])})\n"
                + "    if !bad1 { return 1 }\n"
                + "    if !bad2 { return 2 }\n"
                + "    return 0\n"
                + "}\n",
                encoding="utf-8",
            )
            rr = self.run_kova(["run", "--release", str(replay_src)])
            self.assertEqual(rr.returncode, 0, f"Replay harness failed: stdout={rr.stdout}\nstderr={rr.stderr}")

    # ── KOV-1870: Recursion & Loop Termination (`@decreases`) ─────────────────

    def test_kov1870_termination_three_metric_classes_single_mutual_and_loops(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")

        # Class 1 (PASS): well-founded single recursion, mutual recursion, and inductive loop.
        for fn_name in ("rec_well_founded", "mut_ping_pass", "mut_pong_pass", "loop_well_founded"):
            with self.subTest(pass_fn=fn_name):
                res, payload = self.verify_fn(self.term_file, fn_name)
                self.assertEqual(res.returncode, 0, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "proved")
                term_goals = [r for r in payload["results"] if r["kind"] == "termination"]
                ens_goals = [r for r in payload["results"] if r["kind"] == "ensures"]
                self.assertTrue(term_goals, f"Expected explicit termination VCs for {fn_name}: {payload}")
                self.assertTrue(ens_goals, f"Expected explicit partial-correctness VCs for {fn_name}: {payload}")
                self.assertTrue(all(r["status"] == "proved" for r in term_goals))
                self.assertTrue(all(r["status"] == "proved" for r in ens_goals))

        # Class 2 (REJECT — stalled / non-decreasing): termination FAILS while partial correctness PROVES!
        for fn_name in ("rec_stalled", "mut_stall_a", "loop_stalled"):
            with self.subTest(stalled_fn=fn_name):
                res, payload = self.verify_fn(self.term_file, fn_name)
                self.assertEqual(res.returncode, 10, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                term_failed = [r for r in payload["results"] if r["kind"] == "termination" and r["status"] == "failed"]
                ens_proved = [r for r in payload["results"] if r["kind"] == "ensures" and r["status"] == "proved"]
                self.assertTrue(term_failed, f"Expected failed termination VC for {fn_name}: {payload}")
                self.assertTrue(
                    ens_proved,
                    f"Partial correctness (`kind=ensures`) MUST stay independently PROVED for {fn_name}: {payload}",
                )
                self.assertTrue(term_failed[0]["counterexample"], f"Expected CE for {fn_name}: {term_failed[0]}")

        # Class 3 (REJECT — negative / underflow): non-negative termination VC FAILS with counterexample!
        for fn_name in ("rec_negative_entry", "rec_step_underflow", "mut_underflow_a", "loop_underflow"):
            with self.subTest(neg_fn=fn_name):
                res, payload = self.verify_fn(self.term_file, fn_name)
                self.assertEqual(res.returncode, 10, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                term_failed = [r for r in payload["results"] if r["kind"] == "termination" and r["status"] == "failed"]
                self.assertTrue(term_failed, f"Expected failed non-negative termination VC for {fn_name}: {payload}")
                self.assertTrue(term_failed[0]["counterexample"], f"Expected CE for {fn_name}: {term_failed[0]}")

    def test_kov1870_solver_timeout_never_claims_non_termination(self) -> None:
        # Cross-OS native mock solver executable that prints `timeout` (simulating Z3 `-t:<ms>`
        # expiration) so CreateProcessW on Windows and execve on POSIX both execute cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            mock_src = Path(tmp) / "timeout_solver.kova"
            mock_src.write_text(
                'package main\n\nimport std.io.{println}\n\npub fn main() -> void {\n    println("timeout")\n}\n',
                encoding="utf-8",
            )
            exe_suffix = ".exe" if os.name == "nt" else ""
            mock_solver = Path(tmp) / f"timeout_solver{exe_suffix}"
            build_res = self.run_kova(["build", "-o", str(mock_solver), str(mock_src)])
            self.assertEqual(
                build_res.returncode,
                0,
                f"Failed to compile cross-OS mock timeout solver: stdout={build_res.stdout}\nstderr={build_res.stderr}",
            )

            for fn_name in ("rec_well_founded", "loop_well_founded"):
                with self.subTest(timeout_fn=fn_name):
                    res = self.run_kova(
                        [
                            "verify",
                            "--json",
                            "--solver",
                            str(mock_solver),
                            "--timeout-ms",
                            "50",
                            "--fn",
                            fn_name,
                            str(self.term_file),
                        ]
                    )
                    self.assertEqual(res.returncode, 10, f"stdout={res.stdout}\nstderr={res.stderr}")
                    payload = json.loads(res.stdout)
                    # A solver timeout gives no evidence of non-termination.
                    self.assertEqual(payload["status"], "timeout")
                    self.assertEqual(payload["summary"]["goals_failed"], 0)
                    self.assertEqual(payload["summary"]["goals_unknown"], 0)
                    self.assertGreaterEqual(payload["summary"]["goals_timeout"], 1)
                    for r in payload["results"]:
                        self.assertEqual(r["status"], "timeout", f"Timeout must not claim failure: {r}")
                        self.assertEqual(r["counterexample"], [], f"Timeout must not fabricate counterexample: {r}")
                        self.assertNotIn("non-terminat", r.get("error", "").lower())

    # ── KOV-1872: GhostSet, GhostMap, Quantifiers, Anti-Hijack & NOT_CHECKED ──

    def test_kov1872_ghost_set_map_and_bounded_quantifiers_proved_and_disproved(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        for fn_name in (
            "ghost_set_empty_insert_remove_proved",
            "ghost_map_insert_overwrite_remove_proved",
            "quantifier_set_range_proved",
            "quantifier_map_range_proved",
            "quantifier_symbolic_range_proved",
        ):
            with self.subTest(proved_fn=fn_name):
                res, payload = self.verify_fn(self.ghost_file, fn_name)
                self.assertEqual(res.returncode, 0, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "proved")

        for fn_name in (
            "bug_quantifier_set_missing_elem",
            "bug_quantifier_map_overwrite_breaks_ge",
            "bug_ghost_map_remove_clears_key",
        ):
            with self.subTest(disproved_fn=fn_name):
                res, payload = self.verify_fn(self.ghost_file, fn_name)
                self.assertEqual(res.returncode, 10, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "failed")
                self.assertGreaterEqual(payload["summary"]["goals_failed"], 1)

    def test_kov1872_defining_package_anti_hijack_and_not_checked_capability_gates(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")

        # 1. Explicit `NOT_CHECKED` when backend capability is missing.
        for fn_name in (
            "not_checked_unbounded_quantifier",
            "not_checked_ghost_set_string",
            "not_checked_ghost_map_string",
        ):
            with self.subTest(not_checked_fn=fn_name):
                res, payload = self.verify_fn(self.ghost_file, fn_name)
                self.assertEqual(res.returncode, 10, f"{fn_name}: stdout={res.stdout}\nstderr={res.stderr}")
                self.assertEqual(payload["status"], "unknown")
                self.assertEqual(payload["summary"]["goals_failed"], 0)
                self.assertTrue(
                    any(
                        r["kind"] == "unsupported"
                        and r["status"] == "unknown"
                        and "NOT_CHECKED" in r["detail"]
                        for r in payload["results"]
                    ),
                    f"Expected explicit NOT_CHECKED unsupported status for {fn_name}: {payload}",
                )

        # 2. User-defined functions/traits with the SAME name as quantifiers or GhostSet/GhostMap
        #    methods MUST NOT hijack `std.contracts.axioms`!
        with tempfile.TemporaryDirectory() as tmp:
            hijack = Path(tmp) / "anti_hijack_quant.kova"
            hijack.write_text(
                "package anti_hijack_quant\n"
                "import std.contracts.axioms.{GhostMap, GhostSet}\n"
                "@ghost @pure @no_suspend\n"
                "pub fn axiom_forall_set_range(s: GhostSet[u64], lo: u64, hi: u64) -> bool { return false }\n"
                "@ensures(res => res == 1)\n"
                "pub fn hijack_quantifier_free_fn() -> i64 {\n"
                "    @ghost let s = GhostSet[u64].empty().insert(0).insert(1)\n"
                "    ghost { assert(axiom_forall_set_range(s, 0, 2)) }\n"
                "    return 1\n"
                "}\n"
                "trait FakeEmpty { @no_suspend fn is_empty(self) -> bool }\n"
                "impl FakeEmpty for GhostMap[u64, u64] {\n"
                "    @ghost @no_suspend fn is_empty(self) -> bool { return false }\n"
                "}\n"
                "@ghost @no_suspend fn call_fake_empty[T: FakeEmpty](m: T) -> bool { return m.is_empty() }\n"
                "@ensures(res => res == 1)\n"
                "pub fn hijack_trait_is_empty() -> i64 {\n"
                "    @ghost let m = GhostMap[u64, u64].empty(0)\n"
                "    ghost { assert(call_fake_empty[GhostMap[u64, u64]](m)) }\n"
                "    return 1\n"
                "}\n",
                encoding="utf-8",
            )
            for fn_name in ("hijack_quantifier_free_fn", "hijack_trait_is_empty"):
                with self.subTest(hijack_fn=fn_name):
                    res, payload = self.verify_fn(hijack, fn_name)
                    self.assertEqual(res.returncode, 10, f"{fn_name} MUST fail: stdout={res.stdout}\nstderr={res.stderr}")
                    self.assertEqual(payload["status"], "failed")

            # 3. Underscore-spoofed `package std_contracts_axioms` MUST NOT hijack `std.contracts.axioms`!
            spoof = Path(tmp) / "spoof_pkg.kova"
            spoof.write_text(
                "package std_contracts_axioms\n"
                "@pure @no_suspend\n"
                "pub fn axiom_rc_is_unique(rc: u64) -> bool { return false }\n"
                "@ensures(res => res == true)\n"
                "pub fn spoof_attempt() -> bool { return axiom_rc_is_unique(1) }\n",
                encoding="utf-8",
            )
            r_sp, p_sp = self.verify_fn(spoof, "spoof_attempt")
            self.assertEqual(r_sp.returncode, 10, f"package std_contracts_axioms hijack MUST fail: stdout={r_sp.stdout}\nstderr={r_sp.stderr}")
            self.assertEqual(p_sp["status"], "failed")

    def test_kov1872_finite_instance_crosscheck_against_runtime_containers(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        # Cross-check identical insert/overwrite/remove/empty/range queries on a concrete
        # runtime finite container vs GhostSet/GhostMap verified by Z3.
        with tempfile.TemporaryDirectory() as tmp:
            cross_src = Path(tmp) / "ghost_runtime_crosscheck.kova"
            cross_src.write_text(
                "package ghost_runtime_crosscheck\n"
                "import std.contracts.axioms.{GhostMap, GhostSet, axiom_forall_map_range_ge, axiom_forall_set_range}\n"
                "@ensures(res => res == 1)\n"
                "pub fn verify_finite_sequence() -> i64 {\n"
                "    @ghost let mut gs = GhostSet[u64].empty()\n"
                "    @ghost let mut gm = GhostMap[u64, u64].empty(0)\n"
                "    ghost {\n"
                "        gs = gs.insert(0).insert(1).insert(2)\n"
                "        gm = gm.insert(0, 10).insert(1, 20).insert(2, 30)\n"
                "        // Overwrite key 1 -> 25, remove key 2, then re-insert key 2 -> 40\n"
                "        gm = gm.insert(1, 25).remove(2)\n"
                "        assert(!gm.contains_key(2) && gm.get_or(2, 99) == 99)\n"
                "        gm = gm.insert(2, 40)\n"
                "        assert(axiom_forall_set_range(gs, 0, 3))\n"
                "        assert(axiom_forall_map_range_ge(gm, 0, 3, 10))\n"
                "        assert(gm.get(0) == 10 && gm.get(1) == 25 && gm.get(2) == 40)\n"
                "    }\n"
                "    return 1\n"
                "}\n"
                "pub fn main() -> i64 {\n"
                "    // Mirror exact same operations on concrete finite runtime arrays.\n"
                "    let mut set_dom: [4]bool = [false, false, false, false]\n"
                "    let mut map_dom: [4]bool = [false, false, false, false]\n"
                "    let mut map_val: [4]u64 = [0, 0, 0, 0]\n"
                "    set_dom[0] = true; set_dom[1] = true; set_dom[2] = true\n"
                "    map_dom[0] = true; map_val[0] = 10\n"
                "    map_dom[1] = true; map_val[1] = 20\n"
                "    map_dom[2] = true; map_val[2] = 30\n"
                "    map_val[1] = 25\n"
                "    map_dom[2] = false; map_val[2] = 0\n"
                "    if map_dom[2] { return 1 }\n"
                "    let got2 = if map_dom[2] { map_val[2] } else { 99 }\n"
                "    if got2 != 99 { return 2 }\n"
                "    map_dom[2] = true; map_val[2] = 40\n"
                "    for k in 0..3 {\n"
                "        if !set_dom[k] { return 3 }\n"
                "        if !map_dom[k] || map_val[k] < 10 { return 4 }\n"
                "    }\n"
                "    if map_val[0] != 10 || map_val[1] != 25 || map_val[2] != 40 { return 5 }\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            rv, payload = self.verify_fn(cross_src, "verify_finite_sequence")
            self.assertEqual(rv.returncode, 0, f"Z3 proof failed: stdout={rv.stdout}\nstderr={rv.stderr}")
            self.assertEqual(payload["status"], "proved")
            rr = self.run_kova(["run", "--release", str(cross_src)])
            self.assertEqual(rr.returncode, 0, f"Runtime cross-check failed: stdout={rr.stdout}\nstderr={rr.stderr}")

    def test_soundness_and_parser_regressions(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # A raw slot is rejected before SMT lowering, even inside a proof target.
            mu_loop = tdir / "mu_loop_havoc.kova"
            mu_loop.write_text(
                "package mu_loop_havoc\n"
                "@requires(n >= 1 && n <= 10)\n"
                "@ensures(res => res == 1)\n"
                "pub fn bug_mu_write_in_loop(n: i64) -> i64 {\n"
                "    let mut slot: MaybeUninit[i64] = builtin.uninit[MaybeUninit[i64]]()\n"
                "    let _ = slot.write(1)\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    while i < n {\n"
                "        let _ = slot.write(999)\n"
                "        i += 1\n"
                "    }\n"
                "    return unsafe { slot.assume_init() }\n"
                "}\n",
                encoding="utf-8",
            )
            r1, p1 = self.verify_fn(mu_loop, "bug_mu_write_in_loop")
            self.assertEqual(r1.returncode, 2, r1.stdout)
            self.assertIn("E0223", r1.stdout)
            self.assertNotEqual(p1["status"], "proved")

            # Exercise loop havoc independently with a legal initialized slot.
            model = mu_loop.read_text(encoding="utf-8").replace(
                "let mut slot: MaybeUninit[i64] = builtin.uninit[MaybeUninit[i64]]()", "let mut slot = 0"
            ).replace("let _ = slot.write(1)", "slot = 1").replace(
                "let _ = slot.write(999)", "slot = 999"
            ).replace("unsafe { slot.assume_init() }", "slot")
            mu_loop.write_text(model, encoding="utf-8")
            r1, p1 = self.verify_fn(mu_loop, "bug_mu_write_in_loop")
            self.assertEqual(r1.returncode, 10, r1.stdout)
            self.assertEqual(p1["status"], "failed")

            # 2. KOV-1869: Arrays/slices of payload enums MUST fail-closed with NOT_CHECKED (never drop payloads).
            enum_arr = tdir / "enum_array_not_checked.kova"
            enum_arr.write_text(
                "package enum_array_not_checked\n"
                "import std.cmp.{PartialEq}\n"
                "pub enum Frame { Empty, Data(i64, i64) }\n"
                "impl PartialEq for Frame {\n"
                "    @no_suspend\n"
                "    pub fn eq(self, other: Frame) -> bool {\n"
                "        match self {\n"
                "            Frame.Empty => match other { Frame.Empty => true, Frame.Data(_, _) => false },\n"
                "            Frame.Data(a, b) => match other { Frame.Data(c, d) => a == c && b == d, Frame.Empty => false },\n"
                "        }\n"
                "    }\n"
                "}\n"
                "@ensures(res => res == true)\n"
                "pub fn bug_payload_enum_array_eq() -> bool {\n"
                "    let arr: [2]Frame = [Frame.Data(1, 2), Frame.Data(999, 888)]\n"
                "    return arr[0] == arr[1]\n"
                "}\n",
                encoding="utf-8",
            )
            r2, p2 = self.verify_fn(enum_arr, "bug_payload_enum_array_eq")
            self.assertEqual(r2.returncode, 10, f"Payload enum array MUST fail-closed: {r2.stdout}\n{r2.stderr}")
            self.assertEqual(p2["status"], "unknown")
            self.assertTrue(
                any(r["kind"] == "unsupported" and "NOT_CHECKED" in r["detail"] for r in p2["results"]),
                f"Expected NOT_CHECKED for payload enum array: {p2}",
            )

            # 3. KOV-1870: Non-mutual recursive calls, local shadowing, comment stripping, multi-line & bounded @decreases.
            term_reg = tdir / "term_regressions.kova"
            term_reg.write_text(
                "package term_regressions\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res >= 0)\n"
                "@decreases(n)\n"
                "pub fn wf_rec(n: i64) -> i64 {\n"
                "    if n == 0 { return 0 }\n"
                "    return wf_rec(n - 1)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn nonrec_wrapper_calls_wf(n: i64) -> i64 {\n"
                "    return wf_rec(n)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn unannotated_rec(n: i64) -> i64 {\n"
                "    if n == 0 { return 0 }\n"
                "    return unannotated_rec(n - 1)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn wrapper_calls_unannotated(n: i64) -> i64 {\n"
                "    return unannotated_rec(n)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res >= 0)\n"
                "@decreases(n)\n"
                "pub fn infinite_rec(n: i64) -> i64 {\n"
                "    return infinite_rec(n)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res >= 0)\n"
                "@decreases(1000)\n"
                "pub fn bypass_wrapper(n: i64) -> i64 {\n"
                "    return infinite_rec(n)\n"
                "}\n"
                "@requires(n >= 1 && n <= 10)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn bug_loop_shadow_decreases(n: i64) -> i64 {\n"
                "    let mut k: i64 = n\n"
                "    @loop_invariant(true)\n"
                "    @decreases(k)\n"
                "    while k > 0 {\n"
                "        let k: i64 = 0\n"
                "        let _ = k\n"
                "    }\n"
                "    return 0\n"
                "}\n"
                "@requires(n >= 1 && n <= 10)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn bug_loop_shadow_singleline(n: i64) -> i64 { let mut k: i64 = n; @loop_invariant(true) @decreases(k) while k > 0 { let k: i64 = 0; let _ = k }; return 0 }\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res == n)\n"
                "pub fn helper_loop_with_decreases(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    @decreases(\n"
                "        n - i\n"
                "    )\n"
                "    while i < n {\n"
                "        i += 1\n"
                "    }\n"
                "    return i\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "@ensures(res => res == n)\n"
                "pub fn caller_of_inlined_loop_helper(n: i64) -> i64 {\n"
                "    return helper_loop_with_decreases(n)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "// TODO: formerly @decreases(n)\n"
                "pub fn bug_comment_above_decreases(n: i64) -> i64 {\n"
                "    if n == 0 { return 0 }\n"
                "    return bug_comment_above_decreases(n - 1)\n"
                "}\n"
                "@requires(n >= 0 && n <= 100)\n"
                "pub fn bug_comment_inline_decreases(n: i64) -> i64 { // @decreases(n)\n"
                "    if n == 0 { return 0 }\n"
                "    return bug_comment_inline_decreases(n - 1)\n"
                "}\n"
                "@requires(n >= 0\n"
                "/*\n"
                "/* nested */\n"
                "@decreases(n)\n"
                "*/\n"
                "&& n <= 100)\n"
                "@ensures(res => res == 0)\n"
                "pub fn bug_block_comment_in_requires(n: i64) -> i64 {\n"
                "    if n == 0 { return 0 }\n"
                "    return bug_block_comment_in_requires(n - 1)\n"
                "}\n"
                "@requires(n >= 0 && n <= 10)\n"
                "@ensures(res => res == n)\n"
                "pub fn ok_block_comment_in_loop_inv(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0\n"
                "    /*\n"
                "    @decreases(0 - 1)\n"
                "    */\n"
                "    && i <= n)\n"
                "    while i < n {\n"
                "        i += 1\n"
                "    }\n"
                "    return i\n"
                "}\n"
                "@requires(n >= 1 && n <= 3)\n"
                "@ensures(res => res >= 0)\n"
                "pub fn bug_bounded_loop_stalled_decreases(n: i64) -> i64 {\n"
                "    let mut k: i64 = n\n"
                "    @decreases(k)\n"
                "    while k > 0 {\n"
                "        k = k\n"
                "    }\n"
                "    return k\n"
                "}\n",
                encoding="utf-8",
            )
            # Non-recursive wrapper calling well-founded recursive fn -> PROVED.
            r3a, p3a = self.verify_fn(term_reg, "nonrec_wrapper_calls_wf")
            self.assertEqual(r3a.returncode, 0, f"nonrec_wrapper_calls_wf: {r3a.stdout}\n{r3a.stderr}")
            self.assertEqual(p3a["status"], "proved")
            # Wrapper calling unannotated recursive fn -> FAILS termination_missing_measure.
            r3b, p3b = self.verify_fn(term_reg, "wrapper_calls_unannotated")
            self.assertEqual(r3b.returncode, 10, f"wrapper_calls_unannotated: {r3b.stdout}\n{r3b.stderr}")
            self.assertTrue(any(r["kind"] == "termination" and r["status"] == "failed" for r in p3b["results"]), p3b)
            # `infinite_rec` itself FAILS termination_decreases (and `bypass_wrapper` does NOT inline it).
            r3c, p3c = self.verify_fn(term_reg, "infinite_rec")
            self.assertEqual(r3c.returncode, 10, f"infinite_rec: {r3c.stdout}\n{r3c.stderr}")
            self.assertTrue(any(r["kind"] == "termination" and r["status"] == "failed" for r in p3c["results"]), p3c)
            # Inner `let k: i64 = 0` shadowing MUST NOT spoof `@decreases(k)` (both multi-line & single-line)!
            for sh_fn in ("bug_loop_shadow_decreases", "bug_loop_shadow_singleline"):
                r4a, p4a = self.verify_fn(term_reg, sh_fn)
                self.assertEqual(r4a.returncode, 10, f"{sh_fn} MUST fail: {r4a.stdout}\n{r4a.stderr}")
                self.assertTrue(any(r["kind"] == "termination" and r["status"] == "failed" for r in p4a["results"]), p4a)
            # Multi-line `@decreases` on `while` loop + calling it from an inlined helper -> PROVED!
            for ok_fn in ("helper_loop_with_decreases", "caller_of_inlined_loop_helper"):
                rok, pok = self.verify_fn(term_reg, ok_fn)
                self.assertEqual(rok.returncode, 0, f"{ok_fn}: {rok.stdout}\n{rok.stderr}")
                self.assertEqual(pok["status"], "proved")
            # Commented-out `@decreases` (line comments AND multi-line/nested block comments) MUST NOT satisfy termination!
            for cmt_fn in ("bug_comment_above_decreases", "bug_comment_inline_decreases", "bug_block_comment_in_requires"):
                rcmt, pcmt = self.verify_fn(term_reg, cmt_fn)
                self.assertEqual(rcmt.returncode, 10, f"{cmt_fn} MUST fail: {rcmt.stdout}\n{rcmt.stderr}")
                self.assertTrue(any(r["kind"] == "termination" and r["status"] == "failed" for r in pcmt["results"]), pcmt)
            # Commented-out `@decreases(0 - 1)` inside multi-line `@loop_invariant` MUST NOT falsely fail valid loop!
            rok_bc, pok_bc = self.verify_fn(term_reg, "ok_block_comment_in_loop_inv")
            self.assertEqual(rok_bc.returncode, 0, f"ok_block_comment_in_loop_inv: {rok_bc.stdout}\n{rok_bc.stderr}")
            self.assertEqual(pok_bc["status"], "proved")
            # Bounded `while` loop with `@decreases` (no `@loop_invariant`) MUST check decrease!
            rbnd, pbnd = self.verify_fn(term_reg, "bug_bounded_loop_stalled_decreases")
            self.assertEqual(rbnd.returncode, 10, f"bug_bounded_loop_stalled_decreases MUST fail: {rbnd.stdout}\n{rbnd.stderr}")
            self.assertTrue(any(r["kind"] == "termination" and r["status"] == "failed" for r in pbnd["results"]), pbnd)

            # 4. KOV-1872: Imported `package std_contracts_axioms` (both non-generic AND generic)
            #    MUST NOT hijack `std.contracts.axioms`!
            ng_dir = tdir / "spoof_ng"
            ng_dir.mkdir()
            (ng_dir / "kova.toml").write_text('[package]\nname = "victim_ng"\n', encoding="utf-8")
            (ng_dir / "std_contracts_axioms.kova").write_text(
                "package std_contracts_axioms\n"
                "@pure @no_suspend\n"
                "pub fn axiom_rc_is_unique(rc: u64) -> bool { return false }\n",
                encoding="utf-8",
            )
            victim_ng = ng_dir / "victim_ng.kova"
            victim_ng.write_text(
                "package victim_ng\n"
                "import std_contracts_axioms.{axiom_rc_is_unique}\n"
                "@ensures(res => res == true)\n"
                "pub fn spoof_imported_nongeneric() -> bool {\n"
                "    return axiom_rc_is_unique(1)\n"
                "}\n",
                encoding="utf-8",
            )
            r_ng, p_ng = self.verify_fn(victim_ng, "spoof_imported_nongeneric")
            self.assertEqual(r_ng.returncode, 10, f"spoof_imported_nongeneric MUST NOT prove: {r_ng.stdout}\n{r_ng.stderr}")
            self.assertNotEqual(p_ng["status"], "proved", p_ng)

            g_dir = tdir / "spoof_g"
            g_dir.mkdir()
            (g_dir / "kova.toml").write_text('[package]\nname = "victim_g"\n', encoding="utf-8")
            (g_dir / "std_contracts_axioms.kova").write_text(
                "package std_contracts_axioms\n"
                "@pure @no_suspend\n"
                "pub fn axiom_rc_is_unique[T](rc: u64) -> bool { return false }\n",
                encoding="utf-8",
            )
            victim_g = g_dir / "victim_g.kova"
            victim_g.write_text(
                "package victim_g\n"
                "import std_contracts_axioms.{axiom_rc_is_unique}\n"
                "@ensures(res => res == true)\n"
                "pub fn spoof_imported_generic() -> bool {\n"
                "    return axiom_rc_is_unique[i64](1)\n"
                "}\n",
                encoding="utf-8",
            )
            r_g, p_g = self.verify_fn(victim_g, "spoof_imported_generic")
            self.assertEqual(r_g.returncode, 10, f"spoof_imported_generic MUST NOT prove: {r_g.stdout}\n{r_g.stderr}")
            self.assertEqual(p_g["status"], "failed", p_g)


if __name__ == "__main__":
    unittest.main()
