from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest

from scripts import kpgo_training_corpus as corpus
from scripts import run_kpgo_qual as qual

REPO_ROOT = Path(__file__).resolve().parents[2]
CMAKE_PATH = REPO_ROOT / "cmake" / "KovaSelfPGO.cmake"


def _make_variant_data(
    *,
    a_wall: dict[str, float],
    d_wall: dict[str, float],
    a_rss: float = 100000.0,
    d_rss: float = 101000.0,
    a_size: int = 10_000_000,
    d_size: int = 10_500_000,
    parity_ok: bool = True,
    d_digest: str = "same",
    instructions_a: int | None = None,
    instructions_d: int | None = None,
    cycles_a: int | None = None,
    cycles_d: int | None = None,
) -> dict[str, dict]:
    def pack(vid: str, walls: dict[str, float], rss: float, size: int, inst: int | None, cyc: int | None, digest: str):
        return {
            "binary": f"/tmp/{vid}/kova",
            "binary_sha256": hashlib.sha256(vid.encode()).hexdigest(),
            "binary_size_bytes": size,
            "workloads": {
                wid: {
                    "median_wall_ms": val,
                    "median_rss_kb": rss,
                    "rel_mad": 0.01,
                    "parity_ok": parity_ok if vid == "D" else True,
                    "output_digest": digest,
                    "instructions": inst,
                    "cycles": cyc,
                }
                for wid, val in walls.items()
            },
        }

    return {
        "A": pack("A", a_wall, a_rss, a_size, instructions_a, cycles_a, "same"),
        "D": pack("D", d_wall, d_rss, d_size, instructions_d, cycles_d, d_digest),
    }


def _valid_provenance(profile_path: Path, *, hot_matched: int = 95, hot_total: int = 100) -> dict:
    sha = hashlib.sha256(profile_path.read_bytes()).hexdigest()
    return {
        "schema": 2,
        "compiler_git_sha": "a" * 40,
        "source_sha": "a" * 40,
        "target_triple": "aarch64-apple-darwin",
        "target": "aarch64-apple-darwin",
        "llvm_major": "20",
        "profile_path": str(profile_path),
        "profile_sha256": sha,
        "complete": True,
        "hot_mass_matched": hot_matched,
        "hot_mass_total": hot_total,
        "lost_entry_mass": 0,
        "training_lane_manifest": [
            {"id": lid, "weight": w, "status": "ok"}
            for lid, w, _ in corpus.TRAINING_LANES
        ],
    }


class KpgoCorpusTest(unittest.TestCase):
    def test_corpus_determinism(self):
        t1, h1, _, _ = corpus.generate_manifests(5301001, 5301999, smoke=True)
        t2, h2, _, _ = corpus.generate_manifests(5301001, 5301999, smoke=True)
        self.assertEqual(t1["corpus_digest"], t2["corpus_digest"])
        self.assertEqual(h1["corpus_digest"], h2["corpus_digest"])
        self.assertEqual(len(t1["workloads"]), 6)
        self.assertEqual(len(h1["workloads"]), 8)
        self.assertEqual(sum(w["weight"] for w in t1["workloads"]), 100)

        t3, _, _, _ = corpus.generate_manifests(5301002, 5301999, smoke=True)
        self.assertNotEqual(t1["corpus_digest"], t3["corpus_digest"])

    def test_holdout_disjointness_and_overlap_rejection(self):
        t, h, _, _ = corpus.generate_manifests(5301001, 5301999, smoke=True)
        corpus.verify_disjointness(t, h)
        self.assertFalse(set(t["content_digests"]) & set(h["content_digests"]))

        tampered = dict(h)
        tampered["content_digests"] = [*h["content_digests"], t["content_digests"][0]]
        with self.assertRaisesRegex(ValueError, "content digests overlap"):
            corpus.verify_disjointness(t, tampered)

        tampered_path = {
            "content_digests": h["content_digests"],
            "workloads": [{"files": [{"relpath": t["workloads"][0]["files"][0]["relpath"]}]}],
        }
        with self.assertRaisesRegex(ValueError, "relative paths overlap"):
            corpus.verify_disjointness(t, tampered_path)

    def test_weighted_lane_normalization(self):
        targets = {lid: w for lid, w, _ in corpus.TRAINING_LANES}
        masses = {
            "stage1": 100_000_000,
            "b10_cold": 20_000_000,
            "b10_edits": 5_000_000,
            "daemon": 2_000_000,
            "direct": 1_000_000,
            "generics_verify": 500_000,
        }
        plan = corpus.compute_lane_weights(targets, masses)
        self.assertTrue(plan.within_tolerance)
        self.assertLessEqual(plan.max_error_pp, 0.10)
        for lane, weight in plan.weights.items():
            self.assertGreaterEqual(weight, 1)
            self.assertLessEqual(weight, 1_000_000)

    def test_provenance_validation_pass_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "compiler.kpgo"
            prof.write_bytes(b"kpgo-v2-payload")
            good = _valid_provenance(prof)
            ok, errs = corpus.validate_provenance(
                good, profile_path=prof, required_lanes=[l for l, _, _ in corpus.TRAINING_LANES]
            )
            self.assertTrue(ok, errs)

            bad_cases = [
                ("schema", {**good, "schema": 1}),
                ("unknown_sha", {**good, "compiler_git_sha": "unknown"}),
                ("wrong_hash", {**good, "profile_sha256": "0" * 64}),
                ("incomplete", {**good, "complete": False}),
                ("partial", {**good, "profile_partial": True}),
                ("low_hot_mass", {**good, "hot_mass_matched": 89, "hot_mass_total": 100}),
                ("lost_entry_mass", {**good, "lost_entry_mass": 1}),
                ("missing_lane", {**good, "training_lane_manifest": good["training_lane_manifest"][:-1]}),
            ]
            for label, payload in bad_cases:
                with self.subTest(case=label):
                    ok, errs = corpus.validate_provenance(
                        payload, profile_path=prof, required_lanes=[l for l, _, _ in corpus.TRAINING_LANES]
                    )
                    self.assertFalse(ok, f"{label} should have failed validation")
                    self.assertTrue(errs)


class KpgoQualificationGatesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.prof = Path(self._tmp.name) / "compiler.kpgo"
        self.prof.write_bytes(b"kpgo-merged-data")
        self.prov = _valid_provenance(self.prof)
        self.a_wall = {f"H{i}": 100.0 for i in range(1, 9)}

    def test_promotion_passes_when_all_gates_met(self):
        d_wall = {f"H{i}": 90.0 for i in range(1, 9)}  # ~11.1% speedup
        data = _make_variant_data(
            a_wall=self.a_wall,
            d_wall=d_wall,
            instructions_a=1000,
            instructions_d=990,
            cycles_a=1000,
            cycles_d=920,
        )
        decision = qual.evaluate_promotion(
            data, provenance=self.prov, profile_path=self.prof, require_pmu=True
        )
        self.assertTrue(decision["promote"], decision["reasons"])
        self.assertEqual(decision["decision"], "PROMOTE")
        self.assertGreater(decision["comparisons"]["A_to_D"]["geomean_speedup"], 0.10)

    def test_promotion_rejects_insufficient_geomean_speedup(self):
        d_wall = {f"H{i}": 98.0 for i in range(1, 9)}  # ~2% speedup (< 5%)
        data = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall)
        decision = qual.evaluate_promotion(data, provenance=self.prov, profile_path=self.prof)
        self.assertFalse(decision["promote"])
        self.assertFalse(decision["gates"]["geomean_speedup_d_vs_a"]["passed"])

    def test_promotion_rejects_single_holdout_regression(self):
        d_wall = {f"H{i}": 85.0 for i in range(1, 8)}
        d_wall["H8"] = 106.0  # 6% slowdown (> 3%) despite strong geomean
        data = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall)
        decision = qual.evaluate_promotion(data, provenance=self.prov, profile_path=self.prof)
        self.assertFalse(decision["promote"])
        self.assertFalse(decision["gates"]["worst_holdout_slowdown"]["passed"])

    def test_promotion_rejects_rss_size_parity_and_pmu_regressions(self):
        d_wall = {f"H{i}": 90.0 for i in range(1, 9)}

        rss_bad = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall, d_rss=106000.0)
        dec_rss = qual.evaluate_promotion(rss_bad, provenance=self.prov, profile_path=self.prof)
        self.assertFalse(dec_rss["promote"])
        self.assertFalse(dec_rss["gates"]["rss_worst_ratio"]["passed"])

        size_bad = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall, d_size=12_000_000)
        dec_size = qual.evaluate_promotion(size_bad, provenance=self.prov, profile_path=self.prof)
        self.assertFalse(dec_size["promote"])
        self.assertFalse(dec_size["gates"]["binary_size_ratio"]["passed"])

        parity_bad = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall, d_digest="different")
        dec_parity = qual.evaluate_promotion(parity_bad, provenance=self.prov, profile_path=self.prof)
        self.assertFalse(dec_parity["promote"])
        self.assertFalse(dec_parity["gates"]["functional_parity"]["passed"])

        no_pmu = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall)
        dec_pmu = qual.evaluate_promotion(no_pmu, provenance=self.prov, profile_path=self.prof, require_pmu=True)
        self.assertFalse(dec_pmu["promote"])
        self.assertFalse(dec_pmu["gates"]["pmu_available"]["passed"])

    def test_promotion_rejects_missing_or_tampered_provenance_and_low_hot_mass(self):
        d_wall = {f"H{i}": 90.0 for i in range(1, 9)}
        data = _make_variant_data(a_wall=self.a_wall, d_wall=d_wall)

        dec_none = qual.evaluate_promotion(data, provenance=None, require_provenance=True)
        self.assertFalse(dec_none["promote"])

        low_mass_prov = {**self.prov, "hot_mass_matched": 89, "hot_mass_total": 100}
        dec_mass = qual.evaluate_promotion(data, provenance=low_mass_prov, profile_path=self.prof)
        self.assertFalse(dec_mass["promote"])
        self.assertFalse(dec_mass["gates"]["profile_hot_mass"]["passed"])

    def test_plan_only_and_promote_safety_guard(self):
        plan = qual.make_plan(
            variants=["A", "B", "C", "D"],
            rounds=3,
            warmups=3,
            seed=5301999,
            build_root=None,
            llvm_profdata=None,
            thresholds=qual.GateThresholds(),
        )
        self.assertEqual(set(plan["variants"].keys()), {"A", "B", "C", "D"})
        self.assertEqual(len(plan["rotation_schedule"]), 3)
        self.assertEqual(len(plan["holdout_workloads"]), 8)

        base = Path(self._tmp.name)
        decision_file = base / "decision.json"
        decision_file.write_text(json.dumps({"promote": False, "decision": "REJECT", "reasons": ["slow"]}))
        with self.assertRaisesRegex(RuntimeError, "promotion blocked"):
            qual.promote_binary(decision_file, base / "promoted")


class KovaSelfPgoCmakeTest(unittest.TestCase):
    def setUp(self):
        self.text = CMAKE_PATH.read_text(encoding="utf-8")

    def test_balanced_cmake_control_blocks(self):
        pairs = [("if", "endif"), ("foreach", "endforeach"), ("function", "endfunction")]
        for opener, closer in pairs:
            opens = len(re.findall(rf"(?m)^\s*{opener}\s*\(", self.text))
            closes = len(re.findall(rf"(?m)^\s*{closer}\s*\(", self.text))
            self.assertEqual(opens, closes, f"unbalanced {opener}/{closer}: {opens} vs {closes}")

    def test_required_options_variants_and_provenance_keys(self):
        for token in (
            "KOVA_SELF_PGO",
            "KOVA_SELF_THINLTO",
            "KOVA_SELF_PGO_STAGE",
            "KOVA_SELF_PGO_PROFDATA",
            "OFF|GEN|USE",
            "kova_pgo_baseline_a",
            "kova_pgo_baseline_b",
            "kova_pgo_opt_c",
            "kova_pgo_opt_d",
            "kova_pgo_opt",
            "kova_pgo_qualify",
            "kova_pgo_promote",
            "compiler_git_sha",
            "target_triple",
            "llvm_major",
            "profile_sha256",
            "training_lane_manifest",
            "CMAKE_EXECUTABLE_SUFFIX",
            "CMAKE_PROJECT_kova_INCLUDE=",
            "KOVA_THINLTO=",
            "KOVA_NO_CACHE=1",
            "cmake_language(DEFER CALL kova_self_pgo)",
        ):
            self.assertIn(token, self.text, f"missing required CMake token: {token}")


if __name__ == "__main__":
    unittest.main()
