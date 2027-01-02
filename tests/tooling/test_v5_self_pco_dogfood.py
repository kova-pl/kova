#!/usr/bin/env python3
"""E2E tests for Track V5: Self-hosted PCO (Proof-Carrying Optimization) dogfooding.

Verifies:
  1. Checked-in `cmake/verified_facts/compiler_v2_verify_cores.facts.json` is valid
     canonical `kova.verify.facts.v1` JSON with Mode-A purity and exact source SHA-256
     binding to all 8 `compiler/v2/verify_cores/*.kova` kernels.
  2. `scripts/gen_compiler_verified_facts.py` generates valid `kova.verify.facts.v1`
     JSON from real `kova verify --emit-facts` output.
  3. Stale/modified source SHA-256, extra unverified kernels, Mode-B taint, duplicate
     keys, and tampered bundle digests are all rejected fail-closed.
  4. Real `kova build` accepts the generated bundle with `--obs-check-mode=canary`,
     `--obs-check-mode=elide`, and default evidence mode, records valid
     `kova.optimization-evidence.v1` manifests, and fails closed on corrupt JSON or
     invalid `--obs-check-mode`.
  5. `cmake/KovaSelfPCO.cmake` option validation, graceful AUTO fallback, STRICT/ON
     fail-closed enforcement, and cold-seed (`KEEL_BOOTSTRAP_FROM_SEED=ON`) Stage-0
     safety guards behave cleanly under real `cmake -P`.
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
GEN_SCRIPT = ROOT / "scripts" / "gen_compiler_verified_facts.py"
CORES_DIR = ROOT / "compiler" / "v2" / "verify_cores"
FACTS_BUNDLE = ROOT / "cmake" / "verified_facts" / "compiler_v2_verify_cores.facts.json"
CMAKE_MODULE = ROOT / "cmake" / "KovaSelfPCO.cmake"
CMAKE_LISTS = ROOT / "CMakeLists.txt"


def find_kova_bin() -> Path:
    candidates: list[Path] = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]))
    if os.environ.get("KOVA_BUILD_DIR"):
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]) / "kova")
    found = shutil.which("kova")
    if found:
        candidates.append(Path(found))
    candidates.extend([
        ROOT / "build" / "kova",
        ROOT / "build-mac-rel" / "kova",
        Path("/tmp/bld-053-final/kova"),
    ])
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise FileNotFoundError("Unable to locate `kova` executable; set KOVA_BIN")


def clean_kova_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    if extra:
        env.update(extra)
    return env


SAMPLE_PCO_DRIVER = """\
package v5_self_pco_smoke

@requires(a <= 1000 && b <= 1000)
pub fn checked_sum(a: u64, b: u64) -> u64 {
    return a + b
}

pub fn main() -> i32 {
    let total = checked_sum(123, 456)
    if total == 579 {
        return 0
    }
    return 1
}
"""


class TestV5SelfPcoDogfood(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.cmake = shutil.which("cmake")

    def run_gen(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(GEN_SCRIPT), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_01_checked_in_bundle_verifies_and_is_canonical_mode_a(self) -> None:
        self.assertTrue(FACTS_BUNDLE.is_file(), f"missing checked-in bundle: {FACTS_BUNDLE}")
        res = self.run_gen("--root", str(ROOT), "--cores-dir", str(CORES_DIR), "--verify", str(FACTS_BUNDLE), "--json")
        self.assertEqual(res.returncode, 0, f"verify failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")
        summary = json.loads(res.stdout)
        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["schema"], "kova.verify.facts.v1")
        self.assertEqual(summary["kernels_total"], 8)
        self.assertGreater(summary["goals_total"], 0)
        self.assertEqual(summary["goals_proved_total"], summary["goals_total"])
        self.assertGreater(summary["pco_functions"], 0)
        self.assertGreater(summary["pco_facts"], 0)

        raw = FACTS_BUNDLE.read_text(encoding="utf-8")
        doc = json.loads(raw)
        # Canonical sorted keys + Unix newline formatting preserves Stage-2 == Stage-3 determinism.
        self.assertEqual(raw, json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True) + "\n")
        self.assertTrue(doc["mode_a_only"])
        self.assertEqual(doc["mode"], "mode_a")
        self.assertEqual(doc["trusted_premise_count"], 0)
        # Zero host-specific absolute paths anywhere in function or fact records.
        for fn in doc["functions"]:
            self.assertEqual(fn["mode"], "mode_a")
            self.assertEqual(fn["trusted_premise_count"], 0)
            self.assertIn(fn["proof_mode"], ("exact", "inductive", "mode_a"))
            self.assertFalse(fn["file"].startswith("/"), fn["file"])
            self.assertNotIn("\\", fn["file"])
            for fact in fn["facts"]:
                self.assertFalse(fact["file"].startswith("/"), fact["file"])
                self.assertNotIn("\\", fact["file"])
                self.assertGreater(fact["line"], 0)
                self.assertGreaterEqual(fact["col"], 0)

    def test_02_generator_produces_valid_facts_from_real_kova_verify(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-pco-gen-") as td:
            work = Path(td).resolve()
            sub_cores = work / "compiler" / "v2" / "verify_cores"
            sub_cores.mkdir(parents=True, exist_ok=True)
            # Exercise real verify_cores kernels plus a fast Mode-A PCO-fact-emitting kernel via real kova verify.
            for name in ("gen_handle.kova", "kqex_bounds.kova"):
                shutil.copy2(CORES_DIR / name, sub_cores / name)
            (sub_cores / "pco_arith_core.kova").write_text(
                "package v5_pco_arith_core\n\n"
                "@spec\n"
                "fn pow2_pad_fast(offset: u64, alignment: u64) -> u64 {\n"
                "    if alignment == 0 {\n"
                "        return 0\n"
                "    }\n"
                "    let rem = offset & (alignment - 1)\n"
                "    return if rem == 0 { 0 } else { alignment - rem }\n"
                "}\n\n"
                "@pure\n"
                "@requires(alignment > 0 && (alignment & (alignment - 1)) == 0)\n"
                "@ensures(result == pow2_pad_fast(offset, alignment))\n"
                "pub fn pad_for_pow2(offset: u64, alignment: u64) -> u64 {\n"
                "    let rem = offset & (alignment - 1)\n"
                "    if rem == 0 {\n"
                "        return 0\n"
                "    }\n"
                "    return alignment - rem\n"
                "}\n",
                encoding="utf-8",
            )
            out_facts = work / "generated.facts.json"

            gen = self.run_gen(
                "--root", str(work),
                "--cores-dir", str(sub_cores),
                "--kova", str(self.kova),
                "--out", str(out_facts),
                "--timeout-ms", "15000",
                "--jobs", "3",
                "--json",
            )
            self.assertEqual(gen.returncode, 0, f"generate failed:\nSTDOUT: {gen.stdout}\nSTDERR: {gen.stderr}")
            meta = json.loads(gen.stdout)
            self.assertTrue(meta["ok"], meta)
            self.assertEqual(meta["schema"], "kova.verify.facts.v1")
            cov = meta["proof_coverage"]
            self.assertEqual(cov["kernels_total"], 3)
            self.assertEqual(cov["goals_proved_total"], cov["goals_total"])
            self.assertGreaterEqual(cov["goals_total"], 98)
            self.assertGreaterEqual(cov["pco_functions_count"], 1)
            self.assertGreaterEqual(cov["pco_facts_count"], 1)

            # Offline verification passes on the freshly generated bundle.
            ver = self.run_gen("--root", str(work), "--cores-dir", str(sub_cores), "--verify", str(out_facts), "--json")
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertTrue(json.loads(ver.stdout)["ok"])

    def test_03_stale_source_and_tampering_rejected_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-pco-stale-") as td:
            work = Path(td).resolve()
            cores_copy = work / "compiler" / "v2" / "verify_cores"
            shutil.copytree(CORES_DIR, cores_copy)
            bundle_copy = work / "bundle.facts.json"
            shutil.copy2(FACTS_BUNDLE, bundle_copy)

            # Baseline passes cleanly against copied cores.
            ok_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(bundle_copy), "--json")
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            # (a) 1-byte source modification -> fail-closed SHA-256 drift rejection.
            target_kernel = cores_copy / "alloc_sizing.kova"
            orig_bytes = target_kernel.read_bytes()
            target_kernel.write_bytes(orig_bytes + b"\n// stale drift\n")
            drift_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(bundle_copy), "--json")
            self.assertNotEqual(drift_res.returncode, 0, "stale source SHA-256 MUST be rejected")
            drift_json = json.loads(drift_res.stdout)
            self.assertFalse(drift_json["ok"])
            self.assertTrue(any("SHA-256 drift" in e for e in drift_json["errors"]), drift_json["errors"])
            target_kernel.write_bytes(orig_bytes)

            # (b) Extra unverified kernel dropped into verify_cores -> fail-closed rejection.
            extra_kernel = cores_copy / "unverified_extra.kova"
            extra_kernel.write_text("package extra\npub fn f(x: i64) -> i64 { return x }\n", encoding="utf-8")
            extra_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(bundle_copy), "--json")
            self.assertNotEqual(extra_res.returncode, 0, "extra unverified kernel MUST be rejected")
            extra_kernel.unlink()

            # (c) Mode-B taint injection -> fail-closed rejection.
            tainted = json.loads(bundle_copy.read_text(encoding="utf-8"))
            tainted["mode_a_only"] = False
            tainted_path = work / "tainted.facts.json"
            tainted_path.write_text(json.dumps(tainted, indent=2, sort_keys=True), encoding="utf-8")
            taint_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(tainted_path), "--json")
            self.assertNotEqual(taint_res.returncode, 0, "mode_a_only=false MUST be rejected")

            # (d) Duplicate JSON key smuggling -> fail-closed rejection.
            dup_path = work / "dup.facts.json"
            dup_path.write_text('{"mode_a_only": false, "mode_a_only": true, "schema": "kova.verify.facts.v1"}\n', encoding="utf-8")
            dup_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(dup_path), "--json")
            self.assertNotEqual(dup_res.returncode, 0, "duplicate JSON keys MUST be rejected")

            # (e) Tampered bundle_digest / mutated fact line -> fail-closed rejection.
            mut = json.loads(bundle_copy.read_text(encoding="utf-8"))
            mut["functions"][0]["facts"][0]["line"] += 1
            mut_path = work / "mutated.facts.json"
            mut_path.write_text(json.dumps(mut, indent=2, sort_keys=True), encoding="utf-8")
            mut_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(mut_path), "--json")
            self.assertNotEqual(mut_res.returncode, 0, "tampered fact without digest update MUST be rejected")
            mut_json = json.loads(mut_res.stdout)
            self.assertTrue(any("bundle_digest mismatch" in e for e in mut_json["errors"]), mut_json["errors"])

    def test_04_kova_build_accepts_bundle_canary_elide_and_records_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-pco-build-") as td:
            work = Path(td).resolve()
            src = work / "smoke.kova"
            src.write_text(SAMPLE_PCO_DRIVER, encoding="utf-8")
            env = clean_kova_env({"KOVA_NO_CACHE": "1"})

            # 1. --use-verified-facts=<facts.json> --obs-check-mode=canary
            bin_canary = work / "smoke_canary"
            r_can = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    f"--use-verified-facts={FACTS_BUNDLE}",
                    "--obs-check-mode=canary",
                    "--prove-stats",
                    "-o", str(bin_canary),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_can.returncode, 0, f"canary build failed:\n{r_can.stderr}\n{r_can.stdout}")
            self.assertIn("prove-stats:", r_can.stderr)
            run_can = subprocess.run([str(bin_canary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_can.returncode, 0, run_can.stderr)

            # 2. --use-verified-facts=<facts.json> --obs-check-mode=elide
            bin_elide = work / "smoke_elide"
            r_el = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    f"--use-verified-facts={FACTS_BUNDLE}",
                    "--obs-check-mode=elide",
                    "--prove-stats",
                    "-o", str(bin_elide),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_el.returncode, 0, f"elide build failed:\n{r_el.stderr}\n{r_el.stdout}")
            self.assertIn("prove-stats:", r_el.stderr)
            run_el = subprocess.run([str(bin_elide)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_el.returncode, 0, run_el.stderr)

            # 3. --use-verified-facts=<facts.json> (default evidence mode) emits kova.optimization-evidence.v1
            bin_ev = work / "smoke_ev"
            r_ev = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    f"--use-verified-facts={FACTS_BUNDLE}",
                    "--prove-stats",
                    "-o", str(bin_ev),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_ev.returncode, 0, f"evidence build failed:\n{r_ev.stderr}\n{r_ev.stdout}")
            ev_path = Path(f"{bin_ev}.kova.opt-evidence.json")
            self.assertTrue(ev_path.is_file(), f"missing optimization evidence manifest: {ev_path}")
            ev_check = self.run_gen("--verify-evidence", str(ev_path), "--binary", str(bin_ev), "--json")
            self.assertEqual(ev_check.returncode, 0, ev_check.stdout + ev_check.stderr)
            ev_meta = json.loads(ev_check.stdout)
            self.assertTrue(ev_meta["ok"], ev_meta)
            self.assertEqual(ev_meta["schema"], "kova.optimization-evidence.v1")

            # 4. --use-verified-facts=live records pco-stats, translation-receipt, AND opt-evidence
            bin_live = work / "smoke_live"
            r_live = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    "--use-verified-facts=live",
                    "--prove-stats",
                    "-o", str(bin_live),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_live.returncode, 0, f"live PCO build failed:\n{r_live.stderr}\n{r_live.stdout}")
            self.assertIn("pco-stats:", r_live.stderr)
            self.assertIn("translation-receipt:", r_live.stderr)
            live_ev = Path(f"{bin_live}.kova.opt-evidence.json")
            self.assertTrue(live_ev.is_file(), f"missing live optimization evidence manifest: {live_ev}")
            live_check = self.run_gen("--verify-evidence", str(live_ev), "--binary", str(bin_live), "--json")
            self.assertEqual(live_check.returncode, 0, live_check.stdout + live_check.stderr)

            # 5. Fail-closed compiler rejections: corrupt JSON and invalid --obs-check-mode
            bad_json = work / "corrupt.facts.json"
            bad_json.write_text('{"schema": "kova.verify.facts.v1", "broken', encoding="utf-8")
            r_bad = subprocess.run(
                [str(self.kova), "build", "--release", str(src), f"--use-verified-facts={bad_json}", "-o", str(work / "bad1")],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(r_bad.returncode, 0, "corrupt verified-facts JSON MUST fail closed")

            r_bad_mode = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    f"--use-verified-facts={FACTS_BUNDLE}",
                    "--obs-check-mode=bogus_mode",
                    "-o", str(work / "bad2"),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(r_bad_mode.returncode, 0, "invalid --obs-check-mode MUST fail closed")

    def test_05_cmake_self_pco_options_and_cold_seed_guards(self) -> None:
        self.assertTrue(CMAKE_MODULE.is_file(), f"missing {CMAKE_MODULE}")
        self.assertIn("include(cmake/KovaSelfPCO.cmake)", CMAKE_LISTS.read_text(encoding="utf-8"))
        if not self.cmake:
            self.skipTest("cmake not installed on PATH")

        with tempfile.TemporaryDirectory(prefix="v5-pco-cmake-") as td:
            work = Path(td).resolve()
            probe = work / "probe.cmake"
            probe.write_text(
                f'set(KOVA_SELF_PCO_SOURCE_ROOT "{ROOT}")\n'
                f'set(Python3_EXECUTABLE "{sys.executable}")\n'
                f'include("{CMAKE_MODULE}")\n'
                'message(STATUS "RESULT_ACTIVE=${KOVA_SELF_PCO_ACTIVE}")\n'
                'message(STATUS "RESULT_VERIFIED=${KOVA_SELF_PCO_FACTS_VERIFIED}")\n'
                'message(STATUS "RESULT_STAGE0_GUARD=${KOVA_SELF_PCO_STAGE0_GUARD}")\n'
                'message(STATUS "RESULT_STAGE0_FLAGS=${KOVA_SELF_PCO_STAGE0_FLAGS}")\n'
                'message(STATUS "RESULT_BUILD_FLAGS=${KOVA_SELF_PCO_BUILD_FLAGS}")\n'
                'message(STATUS "RESULT_REASON=${KOVA_SELF_PCO_REASON}")\n',
                encoding="utf-8",
            )

            def run_probe(*defs: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [self.cmake, *defs, "-P", str(probe)],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            # 1. OFF disables self-PCO completely.
            r_off = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=OFF")
            self.assertEqual(r_off.returncode, 0, r_off.stderr)
            self.assertIn("RESULT_ACTIVE=OFF", r_off.stdout)
            self.assertIn("RESULT_BUILD_FLAGS=", r_off.stdout)
            self.assertIn("RESULT_REASON=disabled", r_off.stdout)

            # 2. AUTO with valid checked-in bundle activates with default canary mode.
            r_auto = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO")
            self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
            self.assertIn("RESULT_ACTIVE=ON", r_auto.stdout)
            self.assertIn("RESULT_VERIFIED=ON", r_auto.stdout)
            self.assertIn(f"--use-verified-facts={FACTS_BUNDLE}", r_auto.stdout)
            self.assertIn("--obs-check-mode=canary", r_auto.stdout)
            self.assertIn("RESULT_STAGE0_FLAGS=\n", r_auto.stdout)

            # 3. AUTO with elide mode propagates --obs-check-mode=elide.
            r_elide = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO", "-DKOVA_SELF_OBS_CHECK_MODE=elide")
            self.assertEqual(r_elide.returncode, 0, r_elide.stderr)
            self.assertIn("RESULT_ACTIVE=ON", r_elide.stdout)
            self.assertIn("--obs-check-mode=elide", r_elide.stdout)

            # 4. Cold-seed guard (KEEL_BOOTSTRAP_FROM_SEED=ON): Stage-0 flags remain strictly empty!
            r_seed = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO", "-DKEEL_BOOTSTRAP_FROM_SEED=ON")
            self.assertEqual(r_seed.returncode, 0, r_seed.stderr)
            self.assertIn("RESULT_STAGE0_GUARD=ON", r_seed.stdout)
            self.assertIn("RESULT_STAGE0_FLAGS=\n", r_seed.stdout)

            # 5. Stale/missing facts in AUTO + STRICT=OFF degrades gracefully without breaking bootstrap.
            missing_bundle = work / "nonexistent.facts.json"
            r_grace = run_probe(
                "-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO",
                "-DKOVA_SELF_PCO_STRICT=OFF",
                f"-DKOVA_SELF_VERIFIED_FACTS_FILE={missing_bundle}",
            )
            self.assertEqual(r_grace.returncode, 0, r_grace.stderr)
            self.assertIn("RESULT_ACTIVE=OFF", r_grace.stdout)
            self.assertIn("RESULT_REASON=stale_or_invalid_facts", r_grace.stdout)

            # 6. Stale/missing facts in AUTO + STRICT=ON fails closed!
            r_strict = run_probe(
                "-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO",
                "-DKOVA_SELF_PCO_STRICT=ON",
                f"-DKOVA_SELF_VERIFIED_FACTS_FILE={missing_bundle}",
            )
            self.assertNotEqual(r_strict.returncode, 0, "STRICT=ON with missing bundle MUST fail closed")

            # 7. Stale/missing facts in ON mode fails closed!
            r_on_fail = run_probe(
                "-DKOVA_SELF_USE_VERIFIED_FACTS=ON",
                f"-DKOVA_SELF_VERIFIED_FACTS_FILE={missing_bundle}",
            )
            self.assertNotEqual(r_on_fail.returncode, 0, "ON with missing bundle MUST fail closed")

            # 8. Invalid options fail closed.
            r_bad_obs = run_probe("-DKOVA_SELF_OBS_CHECK_MODE=invalid_mode")
            self.assertNotEqual(r_bad_obs.returncode, 0)
            r_bad_flag = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=MAYBE")
            self.assertNotEqual(r_bad_flag.returncode, 0)


if __name__ == "__main__":
    unittest.main()
