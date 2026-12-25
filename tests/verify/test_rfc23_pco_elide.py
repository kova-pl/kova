#!/usr/bin/env python3
"""E2E tests for RFC-0023 Phase 3 Pillar 7: Proof-Carrying Optimization (VerifiedFactsV1).

Validates:
  1. Valid Mode-A `kova.verify.facts.v1` JSON + `--use-verified-facts` demonstrably
     eliminates bounds checks, checked-overflow traps, and Option/null unwrap traps
     in emitted LLVM IR (`--emit-llvm`), reports accurate `pco-stats:` / `prove-stats:`,
     and builds/runs with byte-identical output.
  2. HARD NEGATIVE TESTS: Mode-B / `@trusted_premise` / `trusted_premise_count > 0` /
     `mode_a_only: false` / `proof_mode: "bounded"` / `uses_builtin_assume: true` /
     duplicate-entry smuggling / live HIR `builtin.assume` taint MUST NEVER elide checks.
  3. HARD NEGATIVE TESTS: Mismatched `fn_hir_fingerprint`, 1-char source/contract edits,
     and unknown schema versions MUST fail-safe to zero elision without miscompiling.
  4. Shared CBPIR cache isolation: compiling with `--use-verified-facts` MUST NOT poison
     subsequent builds that omit `--use-verified-facts`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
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


def extract_llvm_fn(ir: str, name_fragment: str) -> str:
    """Return the LLVM IR body for the first `define ... @...<name_fragment>...` function."""
    lines = ir.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.startswith("define ") and name_fragment in line:
            start = idx
            break
    if start is None:
        return ""
    out: list[str] = []
    for line in lines[start:]:
        out.append(line)
        if line.strip() == "}":
            break
    return "\n".join(out)


def parse_pco_stats(stderr: str) -> dict[str, int]:
    m = re.search(
        r"pco-stats:\s+elided=(\d+)\s+bounds=(\d+)\s+overflow=(\d+)\s+nonnull=(\d+)\s+"
        r"nonzero_div=(\d+)\s+rejected_mode_b=(\d+)\s+rejected_stale=(\d+)\s+rejected_schema=(\d+)",
        stderr,
    )
    if not m:
        raise AssertionError(f"Missing `pco-stats:` line in stderr:\n{stderr}")
    return {
        "elided": int(m.group(1)),
        "bounds": int(m.group(2)),
        "overflow": int(m.group(3)),
        "nonnull": int(m.group(4)),
        "nonzero_div": int(m.group(5)),
        "rejected_mode_b": int(m.group(6)),
        "rejected_stale": int(m.group(7)),
        "rejected_schema": int(m.group(8)),
    }


def find_line_col(source: str, needle: str) -> tuple[int, int]:
    for idx, line in enumerate(source.splitlines(), start=1):
        pos = line.find(needle)
        if pos >= 0:
            return idx, pos + 1
    raise AssertionError(f"Needle {needle!r} not found in source")


SAMPLE_PROGRAM = """\
package pco_demo

@requires(idx >= 0 && idx < xs.len() && a >= 0 && a <= 1000 && b >= 0 && b <= 1000)
pub fn pco_index_and_add(xs: []i64, idx: i64, a: i64, b: i64) -> i64 {
    let elem = xs[idx]
    let sum = a + b
    return elem + sum
}

pub fn pco_unwrap_option(opt: Option[i64]) -> i64 {
    return opt ?? { assert(false, "unexpected none"); 0 }
}

fn main() {
    let arr: [4]i64 = [10, 20, 30, 40]
    let r1 = pco_index_and_add(arr[0..4], 2, 100, 250)
    let r2 = pco_unwrap_option(Some(77))
    println(f"{r1}:{r2}")
}
"""


ASSUME_TAINTED_PROGRAM = """\
package pco_assume_demo

pub fn pco_with_assume(xs: []i64, idx: i64, a: i64, b: i64) -> i64 {
    builtin.assume(idx >= 0 && idx < xs.len())
    let elem = xs[idx]
    let sum = a + b
    return elem + sum
}

fn main() {
    let arr: [3]i64 = [5, 6, 7]
    println(f"{pco_with_assume(arr[0..3], 1, 10, 20)}")
}
"""


class TestRfc23PcoElide(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()

    def run_kova(self, args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [str(self.kova), *args],
            cwd=cwd or ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )

    def probe_fn_fingerprints(self, src_path: Path, fn_names: list[str], workdir: Path) -> dict[str, str]:
        """Use a deliberately stale certificate + `--prove-stats` to query live HIR fingerprints."""
        probe_doc = {
            "schema": "kova.verify.facts.v1",
            "verifier_version": "kova-verify-v2",
            "mode_a_only": True,
            "functions": [
                {
                    "function": name,
                    "file": str(src_path),
                    "fn_hir_fingerprint": "0000000000000000",
                    "proof_mode": "exact",
                    "trusted_premise_count": 0,
                    "facts": [],
                }
                for name in fn_names
            ],
        }
        probe_json = workdir / "probe_stale.json"
        probe_json.write_text(json.dumps(probe_doc), encoding="utf-8")
        res = self.run_kova(
            ["check", "--release", "--prove-stats", f"--use-verified-facts={probe_json}", str(src_path)],
            cwd=workdir,
        )
        self.assertEqual(res.returncode, 0, f"probe failed:\nstdout={res.stdout}\nstderr={res.stderr}")
        fps: dict[str, str] = {}
        for m in re.finditer(r"pco-stale:\s+function=(\S+)\s+expected=([0-9a-f]{16})\s+got=([0-9a-f]{16})", res.stderr):
            fps[m.group(1)] = m.group(2)
        for name in fn_names:
            self.assertIn(name, fps, f"Expected fingerprint for {name} in stderr:\n{res.stderr}")
        return fps

    def build_valid_facts(self, src_path: Path, src_text: str, fps: dict[str, str], *, canonical_seals: bool = False) -> dict:
        idx_line, _ = find_line_col(src_text, "xs[idx]")
        add_line, _ = find_line_col(src_text, "a + b")
        opt_line, _ = find_line_col(src_text, "opt ??")
        inbounds_name = "VERIFIED_INBOUNDS" if canonical_seals else "proved_in_bounds"
        nsw_name = "VERIFIED_NSW" if canonical_seals else "proved_no_overflow"
        nonnull_name = "VERIFIED_NONNULL" if canonical_seals else "proved_nonnull"
        return {
            "schema": "kova.verify.facts.v1",
            "verifier_version": "kova-verify-v2",
            "mode_a_only": True,
            "functions": [
                {
                    "function": "pco_index_and_add",
                    "file": str(src_path),
                    "fn_hir_fingerprint": fps["pco_index_and_add"],
                    "proof_mode": "exact",
                    "mode": "mode_a",
                    "trusted_premise_count": 0,
                    "facts": [
                        {
                            "fact": inbounds_name,
                            "vc_goal": "index_bounds",
                            "file": str(src_path),
                            "line": idx_line,
                            "col": 0,
                            "expr_fingerprint": "1111111111111111",
                        },
                        {
                            "fact": nsw_name,
                            "vc_goal": "overflow_add",
                            "file": str(src_path),
                            "line": add_line,
                            "col": 0,
                            "expr_fingerprint": "2222222222222222",
                        },
                    ],
                },
                {
                    "function": "pco_unwrap_option",
                    "file": str(src_path),
                    "fn_hir_fingerprint": fps["pco_unwrap_option"],
                    "proof_mode": "exact",
                    "mode": "mode_a",
                    "trusted_premise_count": 0,
                    "facts": [
                        {
                            "fact": nonnull_name,
                            "vc_goal": "nonnull_unwrap",
                            "file": str(src_path),
                            "line": opt_line,
                            "col": 0,
                            "expr_fingerprint": "3333333333333333",
                        }
                    ],
                },
            ],
        }

    def test_mode_a_elides_bounds_overflow_nonnull_and_runs_identically(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-pco-e2e-") as td:
            work = Path(td)
            src = work / "pco_demo.kova"
            src.write_text(SAMPLE_PROGRAM, encoding="utf-8")

            # 1. Baseline `--release` LLVM IR (without --use-verified-facts): `@requires` is
            # erased in release mode, so bounds, overflow, and Option traps MUST all be present.
            base_ll = self.run_kova(["check", "--release", "--emit-llvm", "--prove-stats", str(src)], cwd=work)
            self.assertEqual(base_ll.returncode, 0, base_ll.stderr)
            self.assertIn("prove-stats: traps_eliminated=0 bounds=0 overflow=0", base_ll.stderr)
            base_idx_fn = extract_llvm_fn(base_ll.stdout, "pco_index_and_add")
            base_opt_fn = extract_llvm_fn(base_ll.stdout, "pco_unwrap_option")
            self.assertTrue(base_idx_fn, "Missing pco_index_and_add in baseline LLVM IR")
            self.assertTrue(base_opt_fn, "Missing pco_unwrap_option in baseline LLVM IR")
            self.assertIn("i32 2,", base_idx_fn, f"Expected bounds trap in release baseline:\n{base_idx_fn}")
            self.assertEqual(base_idx_fn.count("llvm.sadd.with.overflow"), 2, base_idx_fn)
            self.assertIn("keel_trap_with_kind", base_opt_fn, f"Expected Option panic trap in baseline:\n{base_opt_fn}")

            # Baseline execution output.
            base_run = self.run_kova(["run", str(src)], cwd=work)
            self.assertEqual(base_run.returncode, 0, base_run.stderr)
            self.assertEqual(base_run.stdout.strip(), "380:77")

            # 2. Query live HIR fingerprints and build valid Mode-A facts JSON.
            fps = self.probe_fn_fingerprints(src, ["pco_index_and_add", "pco_unwrap_option"], work)
            for canonical in (False, True):
                with self.subTest(canonical_seals=canonical):
                    facts_doc = self.build_valid_facts(src, SAMPLE_PROGRAM, fps, canonical_seals=canonical)
                    facts_path = work / f"facts_mode_a_{int(canonical)}.json"
                    facts_path.write_text(json.dumps(facts_doc, indent=2), encoding="utf-8")

                    pco_ll = self.run_kova(
                        [
                            "check", "--release", "--emit-llvm", "--prove-stats",
                            f"--use-verified-facts={facts_path}", str(src),
                        ],
                        cwd=work,
                    )
                    self.assertEqual(pco_ll.returncode, 0, pco_ll.stderr)
                    stats = parse_pco_stats(pco_ll.stderr)
                    self.assertEqual(stats["bounds"], 1, pco_ll.stderr)
                    self.assertEqual(stats["overflow"], 1, pco_ll.stderr)
                    self.assertEqual(stats["nonnull"], 1, pco_ll.stderr)
                    self.assertEqual(stats["elided"], 3, pco_ll.stderr)
                    self.assertEqual(stats["rejected_mode_b"], 0, pco_ll.stderr)
                    self.assertEqual(stats["rejected_stale"], 0, pco_ll.stderr)
                    self.assertEqual(stats["rejected_schema"], 0, pco_ll.stderr)
                    self.assertIn("prove-stats: traps_eliminated=2 bounds=1 overflow=1", pco_ll.stderr)

                    pco_idx_fn = extract_llvm_fn(pco_ll.stdout, "pco_index_and_add")
                    pco_opt_fn = extract_llvm_fn(pco_ll.stdout, "pco_unwrap_option")
                    # Bounds check trap (trap kind 2) is gone; `a + b` overflow intrinsic dropped from 2 -> 1
                    # and replaced by `add nsw i64`.
                    self.assertNotIn("i32 2,", pco_idx_fn, f"Bounds trap still present:\n{pco_idx_fn}")
                    self.assertEqual(pco_idx_fn.count("llvm.sadd.with.overflow"), 1, pco_idx_fn)
                    self.assertIn("add nsw i64", pco_idx_fn)
                    # Option `orelse` branch & panic trap are completely gone; function reduces to direct return.
                    self.assertNotIn("keel_trap", pco_opt_fn, f"Option trap still present:\n{pco_opt_fn}")
                    self.assertNotIn("prop.no", pco_opt_fn, f"Option fallback branch still present:\n{pco_opt_fn}")
                    self.assertNotIn("br i1", pco_opt_fn, f"Option branch still present:\n{pco_opt_fn}")

            # 3. Native build & run with `--use-verified-facts` produces identical output.
            facts_path = work / "facts_mode_a_0.json"
            pco_run = self.run_kova(["run", f"--use-verified-facts={facts_path}", str(src)], cwd=work)
            self.assertEqual(pco_run.returncode, 0, pco_run.stderr)
            self.assertEqual(pco_run.stdout, base_run.stdout)

            exe = work / "pco_release_bin"
            pco_build = self.run_kova(
                ["build", "--release", f"--use-verified-facts={facts_path}", "-o", str(exe), str(src)],
                cwd=work,
            )
            self.assertEqual(pco_build.returncode, 0, pco_build.stderr)
            exe_run = subprocess.run([str(exe)], text=True, capture_output=True, timeout=30)
            self.assertEqual(exe_run.returncode, 0, exe_run.stderr)
            self.assertEqual(exe_run.stdout, base_run.stdout)

            # 4. Cache isolation: subsequent check WITHOUT `--use-verified-facts` MUST keep all traps.
            after_ll = self.run_kova(["check", "--release", "--emit-llvm", str(src)], cwd=work)
            self.assertEqual(after_ll.returncode, 0, after_ll.stderr)
            after_idx_fn = extract_llvm_fn(after_ll.stdout, "pco_index_and_add")
            after_opt_fn = extract_llvm_fn(after_ll.stdout, "pco_unwrap_option")
            self.assertEqual(after_idx_fn.count("llvm.sadd.with.overflow"), 2, after_idx_fn)
            self.assertIn("i32 2,", after_idx_fn)
            self.assertIn("keel_trap_with_kind", after_opt_fn)

    def test_hard_negative_mode_b_and_trusted_premise_never_elide(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-pco-neg-modeb-") as td:
            work = Path(td)
            src = work / "pco_demo.kova"
            src.write_text(SAMPLE_PROGRAM, encoding="utf-8")
            fps = self.probe_fn_fingerprints(src, ["pco_index_and_add", "pco_unwrap_option"], work)
            valid_base = self.build_valid_facts(src, SAMPLE_PROGRAM, fps)

            def mutate(fn_mutator) -> dict:
                doc = json.loads(json.dumps(valid_base))
                fn_mutator(doc)
                return doc

            cases: list[tuple[str, dict]] = [
                (
                    "trusted_premise_count_gt_0",
                    mutate(lambda d: [f.update({"trusted_premise_count": 1}) for f in d["functions"]]),
                ),
                (
                    "missing_trusted_premise_count",
                    mutate(lambda d: [f.pop("trusted_premise_count") for f in d["functions"]]),
                ),
                (
                    "mode_b_explicit",
                    mutate(lambda d: [f.update({"mode": "mode_b"}) for f in d["functions"]]),
                ),
                (
                    "proof_mode_bounded_rejected",
                    mutate(lambda d: [f.update({"proof_mode": "bounded"}) for f in d["functions"]]),
                ),
                (
                    "proof_mode_mode_b_rejected",
                    mutate(lambda d: [f.update({"proof_mode": "mode_b"}) for f in d["functions"]]),
                ),
                (
                    "top_level_mode_a_only_false",
                    mutate(lambda d: d.update({"mode_a_only": False})),
                ),
                (
                    "has_trusted_premises_true",
                    mutate(lambda d: [f.update({"has_trusted_premises": True}) for f in d["functions"]]),
                ),
                (
                    "uses_builtin_assume_true",
                    mutate(lambda d: [f.update({"uses_builtin_assume": True}) for f in d["functions"]]),
                ),
                (
                    "duplicate_fn_mode_b_then_mode_a_smuggle",
                    mutate(
                        lambda d: d["functions"].insert(
                            0,
                            {
                                **d["functions"][0],
                                "trusted_premise_count": 1,
                                "mode": "mode_b",
                            },
                        )
                        or d["functions"].insert(
                            1,
                            {
                                **d["functions"][2],
                                "trusted_premise_count": 2,
                                "mode": "mode_b",
                            },
                        )
                    ),
                ),
            ]

            for label, doc in cases:
                with self.subTest(case=label):
                    fp = work / f"neg_{label}.json"
                    fp.write_text(json.dumps(doc), encoding="utf-8")
                    res = self.run_kova(
                        [
                            "check", "--release", "--emit-llvm", "--prove-stats",
                            f"--use-verified-facts={fp}", str(src),
                        ],
                        cwd=work,
                    )
                    self.assertEqual(res.returncode, 0, f"{label} failed:\n{res.stderr}")
                    stats = parse_pco_stats(res.stderr)
                    self.assertEqual(stats["elided"], 0, f"{label} elided checks!\n{res.stderr}")
                    self.assertGreaterEqual(stats["rejected_mode_b"], 1, f"{label}:\n{res.stderr}")
                    idx_fn = extract_llvm_fn(res.stdout, "pco_index_and_add")
                    opt_fn = extract_llvm_fn(res.stdout, "pco_unwrap_option")
                    self.assertIn("i32 2,", idx_fn, f"{label} elided bounds check!")
                    self.assertEqual(idx_fn.count("llvm.sadd.with.overflow"), 2, f"{label} elided overflow!")
                    self.assertIn("keel_trap_with_kind", opt_fn, f"{label} elided Option check!")

            # Defense-in-depth: function with live `builtin.assume` MUST reject even a forged Mode-A JSON.
            assume_src = work / "pco_assume.kova"
            assume_src.write_text(ASSUME_TAINTED_PROGRAM, encoding="utf-8")
            assume_fps = self.probe_fn_fingerprints(assume_src, ["pco_with_assume"], work)
            a_idx_line, _ = find_line_col(ASSUME_TAINTED_PROGRAM, "xs[idx]")
            a_add_line, _ = find_line_col(ASSUME_TAINTED_PROGRAM, "a + b")
            forged = {
                "schema": "kova.verify.facts.v1",
                "verifier_version": "kova-verify-v2",
                "mode_a_only": True,
                "functions": [
                    {
                        "function": "pco_with_assume",
                        "file": str(assume_src),
                        "fn_hir_fingerprint": assume_fps["pco_with_assume"],
                        "proof_mode": "exact",
                        "mode": "mode_a",
                        "trusted_premise_count": 0,
                        "facts": [
                            {"fact": "proved_in_bounds", "vc_goal": "index_bounds", "file": str(assume_src), "line": a_idx_line, "col": 0},
                            {"fact": "proved_no_overflow", "vc_goal": "overflow_add", "file": str(assume_src), "line": a_add_line, "col": 0},
                        ],
                    }
                ],
            }
            forged_path = work / "forged_assume.json"
            forged_path.write_text(json.dumps(forged), encoding="utf-8")
            forged_res = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={forged_path}", str(assume_src)],
                cwd=work,
            )
            self.assertEqual(forged_res.returncode, 0, forged_res.stderr)
            fstats = parse_pco_stats(forged_res.stderr)
            self.assertEqual(fstats["elided"], 0, forged_res.stderr)
            self.assertGreaterEqual(fstats["rejected_mode_b"], 1, forged_res.stderr)
            assume_fn = extract_llvm_fn(forged_res.stdout, "pco_with_assume")
            self.assertEqual(assume_fn.count("llvm.sadd.with.overflow"), 2, assume_fn)

    def test_hard_negative_stale_hir_hash_and_schema_fail_safe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-pco-neg-stale-") as td:
            work = Path(td)
            src = work / "pco_demo.kova"
            src.write_text(SAMPLE_PROGRAM, encoding="utf-8")
            fps = self.probe_fn_fingerprints(src, ["pco_index_and_add", "pco_unwrap_option"], work)
            valid_doc = self.build_valid_facts(src, SAMPLE_PROGRAM, fps)

            # (a) Explicit mismatched `fn_hir_fingerprint`.
            bad_fp_doc = json.loads(json.dumps(valid_doc))
            for fn in bad_fp_doc["functions"]:
                fn["fn_hir_fingerprint"] = "deadbeefcafebabe"
            bad_fp_path = work / "bad_fp.json"
            bad_fp_path.write_text(json.dumps(bad_fp_doc), encoding="utf-8")
            res_bad = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={bad_fp_path}", str(src)],
                cwd=work,
            )
            self.assertEqual(res_bad.returncode, 0, res_bad.stderr)
            s_bad = parse_pco_stats(res_bad.stderr)
            self.assertEqual(s_bad["elided"], 0, res_bad.stderr)
            self.assertEqual(s_bad["rejected_stale"], 2, res_bad.stderr)
            self.assertIn("i32 2,", extract_llvm_fn(res_bad.stdout, "pco_index_and_add"))
            self.assertIn("keel_trap_with_kind", extract_llvm_fn(res_bad.stdout, "pco_unwrap_option"))

            # (b) Valid certificate invalidated by 1-character contract edit (`1000` -> `1001`).
            v1_facts_path = work / "v1_valid.json"
            v1_facts_path.write_text(json.dumps(valid_doc), encoding="utf-8")
            src_v2 = work / "pco_demo_v2.kova"
            src_v2.write_text(SAMPLE_PROGRAM.replace("b <= 1000", "b <= 1001"), encoding="utf-8")
            res_stale = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={v1_facts_path}", str(src_v2)],
                cwd=work,
            )
            self.assertEqual(res_stale.returncode, 0, res_stale.stderr)
            s_stale = parse_pco_stats(res_stale.stderr)
            # `pco_index_and_add` was edited -> MUST be rejected as stale (its bounds & overflow traps stay).
            self.assertEqual(s_stale["bounds"], 0, res_stale.stderr)
            self.assertEqual(s_stale["overflow"], 0, res_stale.stderr)
            self.assertEqual(s_stale["rejected_stale"], 1, res_stale.stderr)
            v2_idx_fn = extract_llvm_fn(res_stale.stdout, "pco_index_and_add")
            self.assertIn("i32 2,", v2_idx_fn)
            self.assertEqual(v2_idx_fn.count("llvm.sadd.with.overflow"), 2, v2_idx_fn)

            # (c) Unknown schema version fails safe to zero elision.
            bad_schema_doc = json.loads(json.dumps(valid_doc))
            bad_schema_doc["schema"] = "kova.verify.facts.v999"
            bad_schema_path = work / "bad_schema.json"
            bad_schema_path.write_text(json.dumps(bad_schema_doc), encoding="utf-8")
            res_schema = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={bad_schema_path}", str(src)],
                cwd=work,
            )
            self.assertEqual(res_schema.returncode, 0, res_schema.stderr)
            s_schema = parse_pco_stats(res_schema.stderr)
            self.assertEqual(s_schema["elided"], 0, res_schema.stderr)
            self.assertGreaterEqual(s_schema["rejected_schema"], 1, res_schema.stderr)

    def test_missing_file_and_malformed_json_report_clean_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-pco-err-") as td:
            work = Path(td)
            src = work / "pco_demo.kova"
            src.write_text(SAMPLE_PROGRAM, encoding="utf-8")

            missing = work / "does_not_exist.json"
            r_miss = self.run_kova(["check", f"--use-verified-facts={missing}", str(src)], cwd=work)
            self.assertNotEqual(r_miss.returncode, 0)
            self.assertIn("--use-verified-facts", r_miss.stderr)

            broken = work / "broken.json"
            broken.write_text("{not valid json", encoding="utf-8")
            r_bad = self.run_kova(["check", f"--use-verified-facts={broken}", str(src)], cwd=work)
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("--use-verified-facts", r_bad.stderr)

    def test_security_regressions_ptr_align_method_leak_dup_keys_hidden_assume_and_loop_inv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-pco-sec-") as td:
            work = Path(td)

            # 1. Blocker 1: `ptr_load` MUST NOT upgrade `align 1` or fabricate `inbounds` under nonnull/inbounds.
            ptr_src_text = """\
package pco_ptr

pub fn raw_read_u64(addr: i64, idx: i64) -> u64 {
    return unsafe { ptr_load[u64](addr, idx) }
}

fn main() {
    let mut v: u64 = 42
    println(f"{raw_read_u64(builtin.lossy_to[i64](builtin.addr(&v)), 0)}")
}
"""
            ptr_src = work / "pco_ptr.kova"
            ptr_src.write_text(ptr_src_text, encoding="utf-8")
            ptr_fps = self.probe_fn_fingerprints(ptr_src, ["raw_read_u64"], work)
            ptr_line, _ = find_line_col(ptr_src_text, "ptr_load[u64]")
            ptr_doc = {
                "schema": "kova.verify.facts.v1",
                "verifier_version": "kova-verify-v2",
                "mode_a_only": True,
                "functions": [
                    {
                        "function": "raw_read_u64",
                        "file": str(ptr_src),
                        "fn_hir_fingerprint": ptr_fps["raw_read_u64"],
                        "proof_mode": "exact",
                        "mode": "mode_a",
                        "trusted_premise_count": 0,
                        "facts": [
                            {"fact": "proved_nonnull", "vc_goal": "nonnull", "file": str(ptr_src), "line": ptr_line, "col": 0},
                            {"fact": "proved_in_bounds", "vc_goal": "index_bounds", "file": str(ptr_src), "line": ptr_line, "col": 0},
                        ],
                    }
                ],
            }
            ptr_json = work / "ptr_facts.json"
            ptr_json.write_text(json.dumps(ptr_doc), encoding="utf-8")
            ptr_res = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={ptr_json}", str(ptr_src)],
                cwd=work,
            )
            self.assertEqual(ptr_res.returncode, 0, ptr_res.stderr)
            self.assertEqual(parse_pco_stats(ptr_res.stderr)["elided"], 0, ptr_res.stderr)
            ptr_ir = extract_llvm_fn(ptr_res.stdout, "raw_read_u64")
            self.assertIn("align 1", ptr_ir, ptr_ir)
            self.assertNotIn("align 8", ptr_ir, ptr_ir)

            # 2. Blocker 2 + Blocker 3 (method/free collision & canonical/bare smuggling).
            meth_src_text = """\
package pco_meth

pub struct Holder {
    pub bias: i64,
}

impl Holder {
    pub fn get(self, xs: []i64, idx: i64) -> i64 {
        return xs[idx]
    }
}

pub fn get(xs: []i64, idx: i64) -> i64 {
    return xs[idx]
}

fn main() {
    let arr: [2]i64 = [11, 22]
    let h = Holder { bias: 0 }
    println(f"{h.get(arr[0..2], 0)}:{get(arr[0..2], 1)}")
}
"""
            meth_src = work / "pco_meth.kova"
            meth_src.write_text(meth_src_text, encoding="utf-8")
            # Probe fingerprints for both `Holder.get` and free `get`.
            probe_m = {
                "schema": "kova.verify.facts.v1",
                "verifier_version": "kova-verify-v2",
                "mode_a_only": True,
                "functions": [
                    {"function": "Holder.get", "file": str(meth_src), "fn_hir_fingerprint": "0000000000000000", "proof_mode": "exact", "trusted_premise_count": 0, "facts": []},
                    {"function": "get", "file": str(meth_src), "fn_hir_fingerprint": "0000000000000000", "proof_mode": "exact", "trusted_premise_count": 0, "facts": []},
                ],
            }
            probe_m_path = work / "probe_m.json"
            probe_m_path.write_text(json.dumps(probe_m), encoding="utf-8")
            pm_res = self.run_kova(
                ["check", "--release", "--prove-stats", f"--use-verified-facts={probe_m_path}", str(meth_src)],
                cwd=work,
            )
            self.assertEqual(pm_res.returncode, 0, pm_res.stderr)
            stale_matches = re.findall(r"pco-stale:\s+function=(\S+)\s+expected=([0-9a-f]{16})", pm_res.stderr)
            self.assertGreaterEqual(len(stale_matches), 2, pm_res.stderr)
            # First `pco-stale` for `Holder.get` matches the method's fingerprint.
            holder_fp = stale_matches[0][1]
            meth_lines = [i for i, ln in enumerate(meth_src_text.splitlines(), start=1) if "return xs[idx]" in ln]
            self.assertEqual(len(meth_lines), 2)
            only_holder_doc = {
                "schema": "kova.verify.facts.v1",
                "verifier_version": "kova-verify-v2",
                "mode_a_only": True,
                "functions": [
                    {
                        "function": "Holder.get",
                        "file": str(meth_src),
                        "fn_hir_fingerprint": holder_fp,
                        "proof_mode": "exact",
                        "mode": "mode_a",
                        "trusted_premise_count": 0,
                        "facts": [
                            {"fact": "proved_in_bounds", "vc_goal": "index_bounds", "file": str(meth_src), "line": meth_lines[0], "col": 0},
                            {"fact": "proved_in_bounds", "vc_goal": "index_bounds", "file": str(meth_src), "line": meth_lines[1], "col": 0},
                        ],
                    }
                ],
            }
            only_holder_path = work / "only_holder.json"
            only_holder_path.write_text(json.dumps(only_holder_doc), encoding="utf-8")
            mh_res = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={only_holder_path}", str(meth_src)],
                cwd=work,
            )
            self.assertEqual(mh_res.returncode, 0, mh_res.stderr)
            self.assertEqual(parse_pco_stats(mh_res.stderr)["bounds"], 1, mh_res.stderr)
            free_get_ir = extract_llvm_fn(mh_res.stdout, "@kova_fn_pco_meth__get(")
            self.assertIn("i32 2,", free_get_ir, f"Method elision leaked into free fn get:\n{free_get_ir}")

            # Canonical/bare duplicate-entry smuggling (`Holder.get` Mode-B + bare `get` Mode-A).
            smuggle_doc = {
                "schema": "kova.verify.facts.v1",
                "verifier_version": "kova-verify-v2",
                "mode_a_only": True,
                "functions": [
                    {
                        "function": "Holder.get",
                        "file": str(meth_src),
                        "fn_hir_fingerprint": holder_fp,
                        "proof_mode": "exact",
                        "mode": "mode_b",
                        "trusted_premise_count": 1,
                        "facts": [],
                    },
                    {
                        "function": "get",
                        "file": str(meth_src),
                        "fn_hir_fingerprint": holder_fp,
                        "proof_mode": "exact",
                        "mode": "mode_a",
                        "trusted_premise_count": 0,
                        "facts": [
                            {"fact": "proved_in_bounds", "vc_goal": "index_bounds", "file": str(meth_src), "line": meth_lines[0], "col": 0},
                        ],
                    },
                ],
            }
            smuggle_path = work / "smuggle_alias.json"
            smuggle_path.write_text(json.dumps(smuggle_doc), encoding="utf-8")
            sm_res = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={smuggle_path}", str(meth_src)],
                cwd=work,
            )
            self.assertEqual(sm_res.returncode, 0, sm_res.stderr)
            self.assertEqual(parse_pco_stats(sm_res.stderr)["elided"], 0, sm_res.stderr)
            self.assertGreaterEqual(parse_pco_stats(sm_res.stderr)["rejected_mode_b"], 1, sm_res.stderr)

            # 3. Blocker 3: Raw duplicate JSON keys MUST fail closed.
            dup_key_raws = [
                (
                    "dup_top_mode_a_only",
                    f'{{"schema":"kova.verify.facts.v1","mode_a_only":false,"mode_a_only":true,"functions":[{{"function":"Holder.get","file":"{meth_src}","fn_hir_fingerprint":"{holder_fp}","proof_mode":"exact","trusted_premise_count":0,"facts":[{{"fact":"proved_in_bounds","vc_goal":"index_bounds","file":"{meth_src}","line":{meth_lines[0]},"col":0}}]}}]}}',
                ),
                (
                    "dup_fn_tpc",
                    f'{{"schema":"kova.verify.facts.v1","mode_a_only":true,"functions":[{{"function":"Holder.get","file":"{meth_src}","fn_hir_fingerprint":"{holder_fp}","proof_mode":"exact","trusted_premise_count":5,"trusted_premise_count":0,"facts":[{{"fact":"proved_in_bounds","vc_goal":"index_bounds","file":"{meth_src}","line":{meth_lines[0]},"col":0}}]}}]}}',
                ),
                (
                    "dup_fn_proof_mode",
                    f'{{"schema":"kova.verify.facts.v1","mode_a_only":true,"functions":[{{"function":"Holder.get","file":"{meth_src}","fn_hir_fingerprint":"{holder_fp}","proof_mode":"bounded","proof_mode":"exact","trusted_premise_count":0,"facts":[{{"fact":"proved_in_bounds","vc_goal":"index_bounds","file":"{meth_src}","line":{meth_lines[0]},"col":0}}]}}]}}',
                ),
                (
                    "dup_fn_has_tp",
                    f'{{"schema":"kova.verify.facts.v1","mode_a_only":true,"functions":[{{"function":"Holder.get","file":"{meth_src}","fn_hir_fingerprint":"{holder_fp}","proof_mode":"exact","trusted_premise_count":0,"has_trusted_premises":true,"has_trusted_premises":false,"facts":[{{"fact":"proved_in_bounds","vc_goal":"index_bounds","file":"{meth_src}","line":{meth_lines[0]},"col":0}}]}}]}}',
                ),
            ]
            for label, raw_json in dup_key_raws:
                with self.subTest(dup_key=label):
                    dp = work / f"{label}.json"
                    dp.write_text(raw_json, encoding="utf-8")
                    dr = self.run_kova(
                        ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={dp}", str(meth_src)],
                        cwd=work,
                    )
                    self.assertEqual(dr.returncode, 0, dr.stderr)
                    dstats = parse_pco_stats(dr.stderr)
                    self.assertEqual(dstats["elided"], 0, f"{label} elided!\n{dr.stderr}")
                    self.assertGreaterEqual(dstats["rejected_mode_b"], 1, f"{label}:\n{dr.stderr}")

            # 4. Blocker 4: Live `builtin.assume` hidden in `defer`, `catch`, and closures MUST fail closed.
            hidden_assume_text = """\
package pco_hidden

fn may_fail(flag: bool) -> Result[i64, String] {
    if flag { return Ok(1) }
    return Err("fail")
}

pub fn assume_in_defer(xs: []i64, idx: i64) -> i64 {
    defer { builtin.assume(idx >= 0) }
    return xs[idx]
}

pub fn assume_in_catch(xs: []i64, idx: i64, flag: bool) -> i64 {
    let _ = may_fail(flag) catch _e {
        builtin.assume(idx >= 0)
        0
    }
    return xs[idx]
}

pub fn assume_in_closure(xs: []i64, idx: i64) -> i64 {
    let f = |k: i64| -> i64 {
        builtin.assume(k >= 0)
        return k
    }
    let j = f(idx)
    return xs[j]
}

fn tainted_fn_ref_target(k: i64) -> i64 {
    builtin.assume(k >= 0)
    return k
}

pub fn assume_via_fn_ref(xs: []i64, idx: i64) -> i64 {
    let f = tainted_fn_ref_target
    let j = f(idx)
    return xs[j]
}

fn main() {
    let arr: [2]i64 = [3, 4]
    println(f"{assume_in_defer(arr[0..2], 0)}:{assume_in_catch(arr[0..2], 0, true)}:{assume_in_closure(arr[0..2], 1)}:{assume_via_fn_ref(arr[0..2], 1)}")
}
"""
            hidden_src = work / "pco_hidden.kova"
            hidden_src.write_text(hidden_assume_text, encoding="utf-8")
            hidden_fns = ["assume_in_defer", "assume_in_catch", "assume_in_closure", "assume_via_fn_ref"]
            hidden_fps = self.probe_fn_fingerprints(hidden_src, hidden_fns, work)
            h_idx_lines = [i for i, ln in enumerate(hidden_assume_text.splitlines(), start=1) if "return xs[" in ln]
            self.assertEqual(len(h_idx_lines), 4)
            hidden_doc = {
                "schema": "kova.verify.facts.v1",
                "verifier_version": "kova-verify-v2",
                "mode_a_only": True,
                "functions": [
                    {
                        "function": fn,
                        "file": str(hidden_src),
                        "fn_hir_fingerprint": hidden_fps[fn],
                        "proof_mode": "exact",
                        "mode": "mode_a",
                        "trusted_premise_count": 0,
                        "facts": [
                            {"fact": "proved_in_bounds", "vc_goal": "index_bounds", "file": str(hidden_src), "line": ln, "col": 0}
                        ],
                    }
                    for fn, ln in zip(hidden_fns, h_idx_lines)
                ],
            }
            hidden_json = work / "hidden_assume.json"
            hidden_json.write_text(json.dumps(hidden_doc), encoding="utf-8")
            hr = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={hidden_json}", str(hidden_src)],
                cwd=work,
            )
            self.assertEqual(hr.returncode, 0, hr.stderr)
            hstats = parse_pco_stats(hr.stderr)
            self.assertEqual(hstats["elided"], 0, hr.stderr)
            self.assertEqual(hstats["rejected_mode_b"], 4, hr.stderr)

            # Wrong `fact.file` MUST NOT elide instructions in a different file.
            wrong_file_doc = json.loads(json.dumps(only_holder_doc))
            for fitem in wrong_file_doc["functions"][0]["facts"]:
                fitem["file"] = "/other/completely_wrong.kova"
            wrong_file_path = work / "wrong_file.json"
            wrong_file_path.write_text(json.dumps(wrong_file_doc), encoding="utf-8")
            wf_res = self.run_kova(
                ["check", "--release", "--emit-llvm", "--prove-stats", f"--use-verified-facts={wrong_file_path}", str(meth_src)],
                cwd=work,
            )
            self.assertEqual(wf_res.returncode, 0, wf_res.stderr)
            self.assertEqual(parse_pco_stats(wf_res.stderr)["elided"], 0, wf_res.stderr)

            # 5. Blocker 5: `@loop_invariant` (inductive) fingerprint MUST include loop invariant and invalidate on edit.
            loop_v1_text = """\
package pco_loop

@requires(n >= 0 && n <= 100)
pub fn loop_inductive(n: i64) -> i64 {
    let mut i: i64 = 0
    let mut acc: i64 = 0
    @loop_invariant(i >= 0 && i <= n && acc >= 0 && acc <= 10000)
    while i < n {
        acc = acc + i
        i = i + 1
    }
    return acc
}

fn main() {
    println(f"{loop_inductive(5)}")
}
"""
            loop_v1 = work / "pco_loop_v1.kova"
            loop_v1.write_text(loop_v1_text, encoding="utf-8")
            loop_v2 = work / "pco_loop_v2.kova"
            loop_v2.write_text(loop_v1_text.replace("acc <= 10000", "acc <= 10001"), encoding="utf-8")
            fp_v1 = self.probe_fn_fingerprints(loop_v1, ["loop_inductive"], work)["loop_inductive"]
            fp_v2 = self.probe_fn_fingerprints(loop_v2, ["loop_inductive"], work)["loop_inductive"]
            self.assertNotEqual(fp_v1, fp_v2, "Editing @loop_invariant MUST change fn_hir_fingerprint!")


if __name__ == "__main__":
    unittest.main()
