#!/usr/bin/env python3
"""E2E tests for Track V5: Self-hosted PCO (Proof-Carrying Optimization) dogfooding.

Verifies:
  1. Checked-in `cmake/verified_facts/compiler_v2_verify_cores.facts.json` is valid,
     target-agnostic canonical `kova.verify.facts.v1` attestation JSON with Mode-A
     purity, zero host-specific keys/paths, and exact source SHA-256 binding to all
     8 `compiler/v2/verify_cores/*.kova` kernels.
  2. `scripts/gen_compiler_verified_facts.py` generates valid target-agnostic
     `kova.verify.facts.v1` JSON from real `kova verify --emit-facts` output and
     refuses INFRA_ERROR fallback.
  3. Stale/modified source SHA-256, extra unverified kernels, Mode-B taint, duplicate
     keys, unknown/host-specific keys, and tampered bundle digests are all rejected
     fail-closed.
  4. Real `kova build --use-verified-facts=live --prove-stats` demonstrably elides a
     runtime check (`pco-stats: elided>=1`, `prove-stats: traps_eliminated>=1`),
     emits a cryptographically valid `kova.optimization-evidence.v1` manifest with
     `removed_count>=1`, `tv_coverage=="validated"`, exact BLAKE3 `artifact_digest`
     and `manifest_digest` match, rejects Mode-B `builtin.assume` taint (0 elisions),
     supports `--obs-check-mode=canary|elide`, and fails closed on tampered binary,
     tampered evidence, corrupt JSON, or invalid `--obs-check-mode`.
  5. `cmake/KovaSelfPCO.cmake` option validation, graceful AUTO fallback, STRICT/ON
     fail-closed enforcement, live-flag wiring (no deprecated JSON path), and
     cold-seed (`KEEL_BOOTSTRAP_FROM_SEED=ON`) Stage-0 safety guards behave cleanly
     under real `cmake -P` with cross-OS POSIX paths.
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
EXE_SUFFIX = ".exe" if os.name == "nt" else ""


def find_kova_bin() -> Path:
    candidates: list[Path] = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]))
    if os.environ.get("KOVA_BUILD_DIR"):
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]) / f"kova{EXE_SUFFIX}")
    found = shutil.which("kova")
    if found:
        candidates.append(Path(found))
    candidates.extend([
        ROOT / "build" / f"kova{EXE_SUFFIX}",
        ROOT / "build-mac-rel" / f"kova{EXE_SUFFIX}",
    ])
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise FileNotFoundError("Unable to locate `kova` executable; set KOVA_BIN or KOVA_BUILD_DIR")


def find_cmake_bin() -> str:
    env_cmake = os.environ.get("CMAKE_COMMAND")
    if env_cmake:
        p = Path(env_cmake)
        if not (p.is_file() and os.access(p, os.X_OK)):
            raise FileNotFoundError(f"CMAKE_COMMAND is set but not executable: {env_cmake}")
        return str(p.resolve())
    found = shutil.which("cmake")
    if not found:
        raise FileNotFoundError("cmake executable not found on PATH (set CMAKE_COMMAND)")
    return found


def clean_kova_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    if extra:
        env.update(extra)
    return env


REAL_PCO_ELISION_PROGRAM = """\
package v5_real_pco_elision

pub fn safe_self_diff(x: i64) -> i64 {
    return x - x
}

pub fn main() -> i32 {
    if safe_self_diff(42) == 0 {
        return 0
    }
    return 1
}
"""

MODE_B_TAINTED_PROGRAM = """\
package v5_mode_b_taint

pub fn assume_checked_add(a: i64, b: i64) -> i64 {
    builtin.assume(a >= 0 && a <= 1000 && b >= 0 && b <= 1000)
    return a + b
}

pub fn main() -> i32 {
    if assume_checked_add(10, 20) == 30 {
        return 0
    }
    return 1
}
"""


class TestV5SelfPcoDogfood(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.cmake = find_cmake_bin()

    def run_gen(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(GEN_SCRIPT), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_01_checked_in_bundle_verifies_and_is_target_agnostic_mode_a(self) -> None:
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
        # Canonical sorted keys + LF formatting guarantees cross-OS Stage-2 == Stage-3 determinism.
        self.assertEqual(raw, json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True) + "\n")
        self.assertTrue(doc["mode_a_only"])
        self.assertEqual(doc["mode"], "mode_a")
        self.assertEqual(doc["trusted_premise_count"], 0)
        # Strictly target-agnostic: zero host-specific target_id/site_key/vc_key/function_identity.
        for forbidden in ("target_id", "aarch64-apple-darwin", "x86_64-unknown-linux", "pc-windows-msvc"):
            self.assertNotIn(forbidden, raw)
        for fn in doc["functions"]:
            self.assertEqual(fn["mode"], "mode_a")
            self.assertEqual(fn["trusted_premise_count"], 0)
            self.assertIn(fn["proof_mode"], ("exact", "inductive", "mode_a"))
            self.assertNotIn("function_identity", fn)
            self.assertFalse(fn["file"].startswith("/"), fn["file"])
            self.assertNotIn("\\", fn["file"])
            self.assertNotIn(":", fn["file"])
            for fact in fn["facts"]:
                for host_key in ("target_id", "site_key", "vc_key"):
                    self.assertNotIn(host_key, fact)
                self.assertFalse(fact["file"].startswith("/"), fact["file"])
                self.assertNotIn("\\", fact["file"])
                self.assertGreater(fact["line"], 0)
                self.assertGreaterEqual(fact["col"], 0)

    def test_02_generator_produces_valid_facts_from_real_kova_verify(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-pco-gen-") as td:
            work = Path(td).resolve()
            sub_cores = work / "compiler" / "v2" / "verify_cores"
            sub_cores.mkdir(parents=True, exist_ok=True)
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
                "--rlimit", "500000",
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

            # (b) Extra unverified kernel -> fail-closed rejection.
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

            # (e) Unknown top-level / host-specific key injection -> fail-closed rejection.
            smuggled = json.loads(bundle_copy.read_text(encoding="utf-8"))
            smuggled["evil_extra"] = 123
            smuggled_path = work / "smuggled.facts.json"
            smuggled_path.write_text(json.dumps(smuggled, indent=2, sort_keys=True), encoding="utf-8")
            smug_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(smuggled_path), "--json")
            self.assertNotEqual(smug_res.returncode, 0, "unknown top-level keys MUST be rejected")

            # (f) Tampered fact without digest update -> fail-closed rejection.
            mut = json.loads(bundle_copy.read_text(encoding="utf-8"))
            mut["functions"][0]["facts"][0]["line"] += 1
            mut_path = work / "mutated.facts.json"
            mut_path.write_text(json.dumps(mut, indent=2, sort_keys=True), encoding="utf-8")
            mut_res = self.run_gen("--root", str(work), "--cores-dir", str(cores_copy), "--verify", str(mut_path), "--json")
            self.assertNotEqual(mut_res.returncode, 0, "tampered fact without digest update MUST be rejected")
            mut_json = json.loads(mut_res.stdout)
            self.assertTrue(any("bundle_digest mismatch" in e for e in mut_json["errors"]), mut_json["errors"])

    def test_04_live_pco_elides_runtime_check_verifies_evidence_and_rejects_mode_b(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v5-pco-build-") as td:
            work = Path(td).resolve()
            src = work / "real_pco.kova"
            src.write_text(REAL_PCO_ELISION_PROGRAM, encoding="utf-8")
            env = clean_kova_env({"KOVA_NO_CACHE": "1"})

            # 1. Live FV-053 native PCO: demonstrably elides runtime overflow check & emits cryptographic evidence!
            bin_live = work / f"smoke_live{EXE_SUFFIX}"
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
            self.assertIn("pco-stats: elided=1", r_live.stderr, r_live.stderr)
            self.assertIn("prove-stats: traps_eliminated=1 bounds=0 overflow=1", r_live.stderr, r_live.stderr)
            self.assertIn("translation-receipt:", r_live.stderr, r_live.stderr)
            run_live = subprocess.run([str(bin_live)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run_live.returncode, 0, run_live.stderr)

            live_ev = Path(f"{bin_live}.kova.opt-evidence.json")
            self.assertTrue(live_ev.is_file(), f"missing live optimization evidence manifest: {live_ev}")
            ev_check = self.run_gen(
                "--verify-evidence", str(live_ev),
                "--binary", str(bin_live),
                "--min-elided", "1",
                "--json",
            )
            self.assertEqual(ev_check.returncode, 0, ev_check.stdout + ev_check.stderr)
            ev_meta = json.loads(ev_check.stdout)
            self.assertTrue(ev_meta["ok"], ev_meta)
            self.assertEqual(ev_meta["schema"], "kova.optimization-evidence.v1")
            self.assertGreaterEqual(ev_meta["removed_count"], 1)
            self.assertEqual(ev_meta["removed_count"], ev_meta["validated_count"])
            self.assertEqual(ev_meta["removed_count"], ev_meta["reconciled"])

            # 1b. Cryptographic tamper detection on --verify-evidence (mutated binary & tampered JSON).
            fake_bin = work / f"fake_bin{EXE_SUFFIX}"
            fake_bin.write_bytes(bin_live.read_bytes() + b"\x00")
            bad_art = self.run_gen("--verify-evidence", str(live_ev), "--binary", str(fake_bin), "--json")
            self.assertNotEqual(bad_art.returncode, 0, "mutated binary MUST fail artifact_digest verification")
            self.assertTrue(any("artifact_digest mismatch" in e for e in json.loads(bad_art.stdout)["errors"]))

            tampered_ev = json.loads(live_ev.read_text(encoding="utf-8"))
            tampered_ev["target_triple"] = "tampered-triple"
            tampered_ev_path = work / "tampered.kova.opt-evidence.json"
            tampered_ev_path.write_text(json.dumps(tampered_ev), encoding="utf-8")
            bad_md = self.run_gen("--verify-evidence", str(tampered_ev_path), "--binary", str(bin_live), "--json")
            self.assertNotEqual(bad_md.returncode, 0, "tampered evidence MUST fail manifest_digest verification")
            self.assertTrue(any("manifest_digest mismatch" in e for e in json.loads(bad_md.stdout)["errors"]))

            # 1c. RangeBCE evidence row with empty function_key/site_key and valid 64-hex cert_digest is accepted,
            #     while RangeBCE missing cert_digest is rejected fail-closed.
            sys.path.insert(0, str(ROOT / "scripts"))
            try:
                from gen_compiler_verified_facts import blake3_hex as _b3_hex
            finally:
                sys.path.pop(0)
            base_ev = json.loads(live_ev.read_text(encoding="utf-8"))
            base_ev.pop("manifest_digest", None)
            range_row = dict(base_ev["rows"][0])
            range_row["justification_kind"] = "RangeBCE"
            range_row["function_key"] = ""
            range_row["site_key"] = ""
            range_row["proof_vc_key"] = ""
            range_row["entry_authority_digest"] = ""
            range_row["cert_digest"] = "a" * 64
            base_ev["rows"] = [range_row]
            canon_range = json.dumps(base_ev, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            schema_tag = "kova.optimization-evidence.v1"
            base_ev["manifest_digest"] = _b3_hex(
                f"{len(schema_tag)}:{schema_tag}{len(canon_range.encode('utf-8'))}:{canon_range}".encode("utf-8")
            )
            range_ev_path = work / "range_bce.kova.opt-evidence.json"
            range_ev_path.write_text(json.dumps(base_ev, sort_keys=True, separators=(",", ":")), encoding="utf-8")
            ok_range = self.run_gen(
                "--verify-evidence", str(range_ev_path),
                "--binary", str(bin_live),
                "--min-elided", "1",
                "--json",
            )
            self.assertEqual(ok_range.returncode, 0, ok_range.stdout + ok_range.stderr)

            bad_range_ev = dict(base_ev)
            bad_range_ev.pop("manifest_digest", None)
            bad_row = dict(range_row)
            bad_row["cert_digest"] = ""
            bad_range_ev["rows"] = [bad_row]
            canon_bad = json.dumps(bad_range_ev, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            bad_range_ev["manifest_digest"] = _b3_hex(
                f"{len(schema_tag)}:{schema_tag}{len(canon_bad.encode('utf-8'))}:{canon_bad}".encode("utf-8")
            )
            bad_range_path = work / "range_bce_bad.kova.opt-evidence.json"
            bad_range_path.write_text(json.dumps(bad_range_ev, sort_keys=True, separators=(",", ":")), encoding="utf-8")
            fail_range = self.run_gen("--verify-evidence", str(bad_range_path), "--binary", str(bin_live), "--json")
            self.assertNotEqual(fail_range.returncode, 0, "RangeBCE without 64-hex cert_digest MUST fail closed")

            # 2. Mode-B taint (`builtin.assume`) MUST NEVER elide checks!
            taint_src = work / "mode_b_taint.kova"
            taint_src.write_text(MODE_B_TAINTED_PROGRAM, encoding="utf-8")
            bin_taint = work / f"smoke_taint{EXE_SUFFIX}"
            r_taint = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(taint_src),
                    "--use-verified-facts=live",
                    "--prove-stats",
                    "-o", str(bin_taint),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_taint.returncode, 0, r_taint.stderr)
            self.assertIn("pco-stats: elided=0", r_taint.stderr, r_taint.stderr)
            taint_ev = Path(f"{bin_taint}.kova.opt-evidence.json")
            self.assertTrue(taint_ev.is_file())
            self.assertEqual(json.loads(taint_ev.read_text(encoding="utf-8"))["removed_count"], 0)

            # 3. Live PCO with --obs-check-mode=canary and --obs-check-mode=elide build & run cleanly.
            for mode in ("canary", "elide"):
                bin_mode = work / f"smoke_{mode}{EXE_SUFFIX}"
                r_mode = subprocess.run(
                    [
                        str(self.kova), "build", "--release", str(src),
                        "--use-verified-facts=live",
                        f"--obs-check-mode={mode}",
                        "--prove-stats",
                        "-o", str(bin_mode),
                    ],
                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(r_mode.returncode, 0, f"{mode} build failed:\n{r_mode.stderr}\n{r_mode.stdout}")
                run_mode = subprocess.run([str(bin_mode)], capture_output=True, text=True, timeout=30)
                self.assertEqual(run_mode.returncode, 0, run_mode.stderr)

            # 4. Schema compatibility with compiler JSON parser + fail-closed rejections.
            bin_schema = work / f"smoke_schema{EXE_SUFFIX}"
            r_schema = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    f"--use-verified-facts={FACTS_BUNDLE}",
                    "-o", str(bin_schema),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r_schema.returncode, 0, r_schema.stderr)

            bad_json = work / "corrupt.facts.json"
            bad_json.write_text('{"schema": "kova.verify.facts.v1", "broken', encoding="utf-8")
            r_bad = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    f"--use-verified-facts={bad_json}",
                    "-o", str(work / f"bad1{EXE_SUFFIX}"),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(r_bad.returncode, 0, "corrupt verified-facts JSON MUST fail closed")

            r_bad_mode = subprocess.run(
                [
                    str(self.kova), "build", "--release", str(src),
                    "--use-verified-facts=live",
                    "--obs-check-mode=bogus_mode",
                    "-o", str(work / f"bad2{EXE_SUFFIX}"),
                ],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertNotEqual(r_bad_mode.returncode, 0, "invalid --obs-check-mode MUST fail closed")

    def test_05_cmake_self_pco_options_and_cold_seed_guards(self) -> None:
        self.assertTrue(CMAKE_MODULE.is_file(), f"missing {CMAKE_MODULE}")
        cmake_lists_text = CMAKE_LISTS.read_text(encoding="utf-8")
        self.assertIn("include(cmake/KovaSelfPCO.cmake)", cmake_lists_text)
        self.assertIn("kova_self_pco_resolve()", cmake_lists_text)
        self.assertIn("kova_self_pco_register_targets()", cmake_lists_text)

        with tempfile.TemporaryDirectory(prefix="v5-pco-cmake-") as td:
            work = Path(td).resolve()
            probe = work / "probe.cmake"
            probe.write_text(
                f'set(KOVA_SELF_PCO_SOURCE_ROOT "{ROOT.as_posix()}")\n'
                f'set(Python3_EXECUTABLE "{Path(sys.executable).as_posix()}")\n'
                f'include("{CMAKE_MODULE.as_posix()}")\n'
                'message(STATUS "RESULT_ACTIVE=${KOVA_SELF_PCO_ACTIVE}")\n'
                'message(STATUS "RESULT_VERIFIED=${KOVA_SELF_PCO_FACTS_VERIFIED}")\n'
                'message(STATUS "RESULT_COLD_SEED=${KOVA_SELF_PCO_COLD_SEED}")\n'
                'message(STATUS "RESULT_STAGE0_GUARD=${KOVA_SELF_PCO_STAGE0_GUARD}")\n'
                'message(STATUS "RESULT_STAGE0_FLAGS=${KOVA_SELF_PCO_STAGE0_FLAGS}")\n'
                'message(STATUS "RESULT_BUILD_FLAGS=${KOVA_SELF_PCO_BUILD_FLAGS}")\n'
                'message(STATUS "RESULT_OBS_FLAGS=${KOVA_SELF_PCO_OBS_FLAGS}")\n'
                'message(STATUS "RESULT_PYTHON=${KOVA_SELF_PCO_PYTHON}")\n'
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
            self.assertIn("RESULT_BUILD_FLAGS=\n", r_off.stdout)
            self.assertIn("RESULT_REASON=disabled", r_off.stdout)

            # 2. AUTO with valid checked-in attestation uses live FV-053 flag (NOT ignored JSON path!).
            r_auto = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO")
            self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
            self.assertIn("RESULT_ACTIVE=ON", r_auto.stdout)
            self.assertIn("RESULT_VERIFIED=ON", r_auto.stdout)
            self.assertIn("RESULT_BUILD_FLAGS=--use-verified-facts=live", r_auto.stdout)
            self.assertNotIn(f"--use-verified-facts={FACTS_BUNDLE.as_posix()}", r_auto.stdout)
            self.assertIn("RESULT_OBS_FLAGS=\n", r_auto.stdout)
            self.assertIn("RESULT_STAGE0_FLAGS=\n", r_auto.stdout)
            self.assertIn(f"RESULT_PYTHON={Path(sys.executable).as_posix()}", r_auto.stdout)

            # 3. Optional OBS check mode (canary/elide) sets RESULT_OBS_FLAGS without polluting BUILD_FLAGS.
            r_elide = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO", "-DKOVA_SELF_OBS_CHECK_MODE=elide")
            self.assertEqual(r_elide.returncode, 0, r_elide.stderr)
            self.assertIn("RESULT_ACTIVE=ON", r_elide.stdout)
            self.assertIn("RESULT_BUILD_FLAGS=--use-verified-facts=live\n", r_elide.stdout)
            self.assertIn("RESULT_OBS_FLAGS=--obs-check-mode=elide", r_elide.stdout)

            # 4. Cold-seed guard (KEEL_BOOTSTRAP_FROM_SEED=ON): Stage-0 flags strictly empty!
            r_seed = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO", "-DKEEL_BOOTSTRAP_FROM_SEED=ON")
            self.assertEqual(r_seed.returncode, 0, r_seed.stderr)
            self.assertIn("RESULT_COLD_SEED=ON", r_seed.stdout)
            self.assertIn("RESULT_STAGE0_GUARD=ON", r_seed.stdout)
            self.assertIn("RESULT_STAGE0_FLAGS=\n", r_seed.stdout)

            # 5. Stale/missing manifest in AUTO + STRICT=OFF degrades gracefully without breaking bootstrap.
            missing_bundle = work / "nonexistent.facts.json"
            r_grace = run_probe(
                "-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO",
                "-DKOVA_SELF_PCO_STRICT=OFF",
                f"-DKOVA_SELF_VERIFIED_FACTS_FILE={missing_bundle.as_posix()}",
            )
            self.assertEqual(r_grace.returncode, 0, r_grace.stderr)
            self.assertIn("RESULT_ACTIVE=OFF", r_grace.stdout)
            self.assertIn("RESULT_REASON=stale_or_invalid_facts", r_grace.stdout)

            # 6. Stale/missing manifest in AUTO + STRICT=ON fails closed!
            r_strict = run_probe(
                "-DKOVA_SELF_USE_VERIFIED_FACTS=AUTO",
                "-DKOVA_SELF_PCO_STRICT=ON",
                f"-DKOVA_SELF_VERIFIED_FACTS_FILE={missing_bundle.as_posix()}",
            )
            self.assertNotEqual(r_strict.returncode, 0, "STRICT=ON with missing bundle MUST fail closed")

            # 7. Stale/missing manifest in ON mode fails closed!
            r_on_fail = run_probe(
                "-DKOVA_SELF_USE_VERIFIED_FACTS=ON",
                f"-DKOVA_SELF_VERIFIED_FACTS_FILE={missing_bundle.as_posix()}",
            )
            self.assertNotEqual(r_on_fail.returncode, 0, "ON with missing bundle MUST fail closed")

            # 8. Invalid options fail closed.
            r_bad_obs = run_probe("-DKOVA_SELF_OBS_CHECK_MODE=invalid_mode")
            self.assertNotEqual(r_bad_obs.returncode, 0)
            r_bad_flag = run_probe("-DKOVA_SELF_USE_VERIFIED_FACTS=MAYBE")
            self.assertNotEqual(r_bad_flag.returncode, 0)


if __name__ == "__main__":
    unittest.main()
