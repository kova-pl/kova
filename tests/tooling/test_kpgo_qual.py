from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import kpgo_training_corpus as corpus
from scripts import run_kpgo_qual as qual

REPO_ROOT = Path(__file__).resolve().parents[2]
CMAKE_PATH = REPO_ROOT / "cmake" / "KovaSelfPGO.cmake"
HOLDOUT_IDS = list(qual.REQUIRED_HOLDOUT_IDS)


def _make_full_variant_data(
    *,
    a_wall: dict[str, float] | None = None,
    d_wall: dict[str, float] | None = None,
    a_rss: float | None = 100000.0,
    d_rss: float | None = 101000.0,
    a_size: int = 10_000_000,
    d_size: int = 10_500_000,
    parity_ok: bool = True,
    d_digests: list[str] | None = None,
    d_rel_mad: float = 0.01,
    instructions_a: int | None = None,
    instructions_d: int | None = None,
    cycles_a: int | None = None,
    cycles_d: int | None = None,
    include_bc: bool = True,
) -> dict[str, dict]:
    aw = a_wall if a_wall is not None else {hid: 100.0 for hid in HOLDOUT_IDS}
    dw = d_wall if d_wall is not None else {hid: 90.0 for hid in HOLDOUT_IDS}
    bw = {hid: 96.0 for hid in HOLDOUT_IDS}
    cw = {hid: 94.0 for hid in HOLDOUT_IDS}

    def pack(
        vid: str,
        walls: dict[str, float],
        rss: float | None,
        size: int,
        mad: float,
        digests: list[str],
        inst: int | None = None,
        cyc: int | None = None,
    ) -> dict:
        return {
            "binary": f"/tmp/{vid}/kova",
            "binary_sha256": hashlib.sha256(vid.encode()).hexdigest(),
            "binary_size_bytes": size,
            "workloads": {
                wid: {
                    "median_wall_ms": val,
                    "median_rss_kb": rss,
                    "rel_mad": mad,
                    "parity_ok": parity_ok if vid == "D" else True,
                    "output_digests": list(digests),
                    "output_digest": digests[-1],
                    "instructions": inst,
                    "cycles": cyc,
                }
                for wid, val in walls.items()
            },
        }

    out = {
        "A": pack("A", aw, a_rss, a_size, 0.01, ["same", "same", "same"], instructions_a, cycles_a),
        "D": pack(
            "D", dw, d_rss, d_size, d_rel_mad,
            d_digests if d_digests is not None else ["same", "same", "same"],
            instructions_d, cycles_d,
        ),
    }
    if include_bc:
        out["B"] = pack("B", bw, a_rss, a_size, 0.01, ["same", "same", "same"])
        out["C"] = pack("C", cw, a_rss, a_size, 0.01, ["same", "same", "same"])
    return out


def _valid_provenance(profile_path: Path, *, hot_matched: int = 95, hot_total: int = 100) -> dict:
    sha = hashlib.sha256(profile_path.read_bytes()).hexdigest()
    return {
        "schema": 2,
        "compiler_git_sha": "a" * 40,
        "source_sha": "a" * 40,
        "target_triple": "aarch64-apple-darwin",
        "target": "aarch64-apple-darwin",
        "llvm_major": "21",
        "profile_path": str(profile_path),
        "profile_sha256": sha,
        "complete": True,
        "profile_partial": False,
        "hot_mass_matched": hot_matched,
        "hot_mass_total": hot_total,
        "matched_functions": 120,
        "matched_edges": 480,
        "lost_entry_mass": 0,
        "training_lane_manifest": [
            {"id": lid, "weight": w, "status": "ok"}
            for lid, w, _ in corpus.TRAINING_LANES
        ],
    }


def _build_synthetic_kpgo_v2(entries: list[tuple[int, int]], *, flags: int = 1) -> bytes:
    """Build a minimal valid KPGO v2 binary matching kpgo_codec_v2.kova layout."""
    triple = b"aarch64-apple-darwin"
    abi = b"macho"
    nf = len(entries)
    ns = len(entries)
    nr = 0
    nslow = 0
    fn_buf = bytearray()
    site_buf = bytearray()
    for idx, (count, lost) in enumerate(entries):
        pkg = f"pkg{idx}".encode()
        sym = f"fn{idx}".encode()
        fn_buf += b"\x00" * 96
        fn_buf += struct.pack("<IIHH", idx, 1, len(pkg), len(sym))
        fn_buf += pkg + sym
        site_buf += struct.pack("<IIBBHI", idx, 0, 1, 1, 0, 8)
        site_buf += b"\x00" * 16
        site_buf += struct.pack("<QQQ", count, lost, count)
    total = 160 + len(triple) + len(abi) + len(fn_buf) + len(site_buf)
    hdr = bytearray(160)
    hdr[0:4] = b"KPGO"
    struct.pack_into("<HHIBBB", hdr, 4, 2, 160, flags, 2, 1, 8)
    struct.pack_into("<QIIIIHH", hdr, 16, total, nf, ns, nr, nslow, len(triple), len(abi))
    return bytes(hdr) + triple + abi + bytes(fn_buf) + bytes(site_buf)


def _valid_receipts(profile_sha: str, log_path: Path, data: dict[str, dict] | None = None) -> dict[str, dict]:
    log_sha = hashlib.sha256(log_path.read_bytes()).hexdigest()

    def bsha(vid: str, fallback: str) -> str:
        return data[vid]["binary_sha256"] if data and vid in data else fallback

    common = {"build_log_path": str(log_path), "build_log_sha256": log_sha}
    return {
        "A": {**common, "variant": "A", "binary_sha256": bsha("A", "1" * 64), "thinlto": False, "applied_profile": False},
        "B": {**common, "variant": "B", "binary_sha256": bsha("B", "2" * 64), "thinlto": True, "thinlto_shards": 4, "applied_profile": False},
        "C": {
            **common, "variant": "C", "binary_sha256": bsha("C", "3" * 64), "thinlto": False,
            "applied_profile": True, "matched_sites": 50, "profile_sha256": profile_sha,
        },
        "D": {
            **common, "variant": "D", "binary_sha256": bsha("D", "4" * 64), "thinlto": True, "thinlto_shards": 4,
            "applied_profile": True, "matched_sites": 50, "profile_sha256": profile_sha,
        },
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

    def test_holdout_disjointness_and_on_disk_digest_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t, h, tfx, hfx = corpus.generate_manifests(5301001, 5301999, smoke=True)
            corpus._write_fixtures(root, tfx)
            corpus._write_fixtures(root, hfx)
            corpus.verify_disjointness(t, h, train_root=root, holdout_root=root)

            # Mutate one holdout file on disk -> fail closed on drift!
            rel = h["workloads"][0]["files"][0]["relpath"]
            (root / rel).write_text("// tampered\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "on-disk SHA-256 drift"):
                corpus.verify_disjointness(t, h, train_root=root, holdout_root=root)

            # Inject digest overlap -> fail closed!
            tampered = dict(h)
            tampered["content_digests"] = [*h["content_digests"], t["content_digests"][0]]
            with self.assertRaisesRegex(ValueError, "content digests overlap"):
                corpus.verify_disjointness(t, tampered)

    def test_weighted_lane_normalization_and_merge_wiring(self):
        targets = dict(corpus.TARGET_LANE_WEIGHTS)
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
        for weight in plan.weights.values():
            self.assertGreaterEqual(weight, 1)
            self.assertLessEqual(weight, 1_000_000)

        # Verify _merge_profiles actually invokes compute_lane_weights and passes
        # normalized weights (NOT raw [25, 20, 20, 15, 10, 10]) to kova pgo merge.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            merged_dir = root / "merged"
            receipts = []
            for lid, w in targets.items():
                raw = root / f"{lid}.kpgo"
                raw.write_bytes(f"raw-{lid}".encode())
                receipts.append({
                    "id": lid,
                    "weight": w,
                    "status": "ok",
                    "raw_profiles": [{"path": str(raw), "bytes": raw.stat().st_size, "sha256": corpus.sha256_file(raw)}],
                    "entry_mass": masses[lid],
                })

            captured_cmds: list[list[str]] = []

            def fake_run_cmd(cmd, *, env, cwd=None, timeout=120.0, expected_profile=None):
                captured_cmds.append(list(cmd))
                out_idx = cmd.index("--out") + 1
                Path(cmd[out_idx]).write_bytes(b"merged-kpgo-bytes")
                return {"cmd": list(cmd), "returncode": 0, "elapsed_ms": 1.0}

            with patch.object(corpus, "_run_cmd", side_effect=fake_run_cmd):
                res = corpus._merge_profiles(
                    kova=Path("/bin/echo"), receipts=receipts,
                    merged_dir=merged_dir, llvm_profdata=None, require_all_lanes=True,
                )
            self.assertTrue(res["complete"], res)
            self.assertEqual(res["profile_path"], str(merged_dir / "compiler.kpgo"))
            self.assertIsNotNone(res["weight_plan"])
            self.assertEqual(len(captured_cmds), 1)
            merge_cmd = captured_cmds[0]
            # Confirm normalized weight for generics_verify (1_000_000) != raw manifest weight (10).
            gv_idx = merge_cmd.index(str(root / "generics_verify.kpgo"))
            self.assertEqual(int(merge_cmd[gv_idx + 2]), plan.weights["generics_verify"])
            self.assertNotEqual(int(merge_cmd[gv_idx + 2]), 10)

            # Fail closed when a required lane is missing!
            incomplete = corpus._merge_profiles(
                kova=Path("/bin/echo"), receipts=receipts[:-1],
                merged_dir=merged_dir, llvm_profdata=None, require_all_lanes=True,
            )
            self.assertFalse(incomplete["complete"])
            self.assertEqual(incomplete["profile_mode"], "collection_failed")

            # Fail closed when measured entry mass is missing/uninspectable!
            no_mass = [{**r, "entry_mass": 0} for r in receipts]
            with patch.object(corpus, "_inspect_profile_entry_mass", return_value=0):
                fail_mass = corpus._merge_profiles(
                    kova=Path("/bin/echo"), receipts=no_mass,
                    merged_dir=merged_dir, llvm_profdata=None, require_all_lanes=True,
                )
            self.assertFalse(fail_mass["complete"])
            self.assertEqual(fail_mass["profile_mode"], "kpgo_merge_failed")

    def test_unique_profile_export_failure_and_daemon_pid_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            expected = Path(tmp) / "inv_0001.kpgo"
            # Exit code 0 without writing KOVA_PGO_OUT must fail closed!
            res = corpus._run_cmd([os.environ.get("PYTHON", "python3"), "-c", "pass"],
                                  env=os.environ, expected_profile=expected)
            self.assertNotEqual(res["returncode"], 0)
            self.assertIn("missing or empty KOVA_PGO_OUT", res["stderr_tail"])

        self.assertEqual(corpus._extract_daemon_pid('{"pid": 12345}'), 12345)
        self.assertEqual(corpus._extract_daemon_pid('{"daemon_pid": 99}'), 99)
        self.assertIsNone(corpus._extract_daemon_pid('{"pid": true}'))
        self.assertIsNone(corpus._extract_daemon_pid("not-json"))

    def test_kpgo_v2_binary_entry_mass_and_apply_match_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            merged = root / "merged"
            merged.mkdir()
            prof = merged / "compiler.kpgo"
            prof.write_bytes(_build_synthetic_kpgo_v2([(1200, 0), (800, 0), (500, 0)], flags=1))
            stats = corpus.parse_kpgo_v2_stats(prof)
            self.assertEqual(stats["total_entry_mass"], 2500)
            self.assertEqual(stats["lost_entry_mass"], 0)
            self.assertEqual(stats["functions"], 3)
            self.assertEqual(stats["sites"], 3)
            self.assertEqual(stats["profile_partial"], 0)

            match_file = merged / "match_report.json"
            match_file.write_text(json.dumps({
                "schema": "kova.kpgo-match.v2",
                "overall": {
                    "matched_fns": 3,
                    "eligible_profile_fns": 3,
                    "matched_entries": 3,
                    "matched_edges": 12,
                    "hot_mass_matched": 2375,
                    "hot_mass_total": 2500,
                },
            }))
            prov = corpus.apply_match_report_to_provenance(
                merged_dir=merged, match_report_path=match_file, out_dir=root, min_hot_mass_pct=90,
            )
            self.assertTrue(prov["complete"])
            self.assertEqual(prov["hot_mass_total"], 2500)
            self.assertEqual(prov["hot_mass_matched"], 2375)
            self.assertEqual(prov["matched_functions"], 3)
            self.assertEqual(prov["matched_edges"], 12)
            self.assertEqual(prov["lost_entry_mass"], 0)
            self.assertFalse(prov["profile_partial"])

            # Rounded-percentage-only match report must fail closed!
            pct_only = merged / "match_pct_only.json"
            pct_only.write_text(json.dumps({
                "schema": "kova.kpgo-match.v2",
                "overall": {
                    "matched_fns": 3,
                    "matched_entries": 3,
                    "edge_match_pct": 100.0,
                    "hot_coverage_pct": 94.5,
                },
            }))
            with self.assertRaisesRegex(ValueError, "exact integer"):
                corpus.apply_match_report_to_provenance(
                    merged_dir=merged, match_report_path=pct_only, out_dir=root,
                )

            # Truncated top[] JSON inspect fallback must return 0 (fail closed)!
            fake_proc = type("Proc", (), {
                "returncode": 0,
                "stdout": json.dumps({"functions": 10, "top": [{"source": 1, "entries": 500}]}),
            })()
            with patch.object(corpus.subprocess, "run", return_value=fake_proc):
                self.assertEqual(corpus._inspect_profile_entry_mass(Path("/bin/echo"), root / "nonexistent.kpgo"), 0)

    def test_provenance_validation_mandatory_hot_mass_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "compiler.kpgo"
            prof.write_bytes(b"kpgo-v2-payload")
            good = _valid_provenance(prof)
            ok, errs = corpus.validate_provenance(good, profile_path=prof)
            self.assertTrue(ok, errs)

            bad_cases = [
                ("schema", {**good, "schema": 1}),
                ("unknown_sha", {**good, "compiler_git_sha": "unknown"}),
                ("wrong_hash", {**good, "profile_sha256": "0" * 64}),
                ("incomplete", {**good, "complete": False}),
                ("partial", {**good, "profile_partial": True}),
                ("missing_partial_flag", {k: v for k, v in good.items() if k != "profile_partial"}),
                ("missing_hot_mass", {k: v for k, v in good.items() if k not in ("hot_mass_matched", "hot_mass_total")}),
                ("zero_matched", {**good, "hot_mass_matched": 0, "hot_mass_total": 100}),
                ("matched_gt_total", {**good, "hot_mass_matched": 101, "hot_mass_total": 100}),
                ("low_hot_mass", {**good, "hot_mass_matched": 89, "hot_mass_total": 100}),
                ("missing_edges", {**good, "matched_edges": 0}),
                ("missing_fns", {**good, "matched_functions": 0}),
                ("lost_entry_mass", {**good, "lost_entry_mass": 1}),
                ("missing_lane", {**good, "training_lane_manifest": good["training_lane_manifest"][:-1]}),
                ("failed_lane", {**good, "training_lane_manifest": [
                    {**item, "status": "failed"} if i == 0 else item
                    for i, item in enumerate(good["training_lane_manifest"])
                ]}),
            ]
            for label, payload in bad_cases:
                with self.subTest(case=label):
                    ok, errs = corpus.validate_provenance(payload, profile_path=prof)
                    self.assertFalse(ok, f"{label} should have failed validation")
                    self.assertTrue(errs)


class KpgoQualificationGatesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.prof = self.base / "compiler.kpgo"
        self.prof.write_bytes(b"kpgo-merged-data")
        self.log = self.base / "build.log"
        self.log.write_text("thinlto_shards=4 kpgo_applied=true\n", encoding="utf-8")
        self.prov = _valid_provenance(self.prof)
        self.receipts = _valid_receipts(self.prov["profile_sha256"], self.log)

    def _eval(self, data, **overrides):
        d_sha = data["D"]["binary_sha256"] if "D" in data else "4" * 64
        kwargs = dict(
            provenance=self.prov,
            profile_path=self.prof,
            variant_receipts=_valid_receipts(self.prov["profile_sha256"], self.log, data),
            fixed_point_receipt={
                "candidate_sha256": d_sha,
                "stage2_sha256": "f" * 64,
                "stage3_sha256": "f" * 64,
                "fixed_point_verified": True,
            },
            holdout_disjoint_verified=True,
        )
        kwargs.update(overrides)
        return qual.evaluate_promotion(data, **kwargs)

    def test_promotion_passes_full_matrix_with_all_receipts(self):
        data = _make_full_variant_data(
            instructions_a=1000, instructions_d=990, cycles_a=1000, cycles_d=920
        )
        decision = self._eval(data, require_pmu=True)
        self.assertTrue(decision["promote"], decision["reasons"])
        self.assertEqual(decision["decision"], "PROMOTE")

    def test_promotion_rejects_incomplete_matrix_mad_rss_digests_and_fixed_point(self):
        # Missing B/C variants
        no_bc = _make_full_variant_data(include_bc=False)
        self.assertFalse(self._eval(no_bc)["gates"]["variants_present"]["passed"])

        # Missing one holdout workload
        partial = _make_full_variant_data()
        del partial["D"]["workloads"]["H8"]
        self.assertFalse(self._eval(partial)["gates"]["workload_matrix_complete"]["passed"])

        # Persistent MAD instability > 3%
        unstable = _make_full_variant_data(d_rel_mad=0.05)
        self.assertFalse(self._eval(unstable)["gates"]["stability_mad"]["passed"])

        # Round-0 digest mismatch even when final round matches!
        r0_bad = _make_full_variant_data(d_digests=["diff", "same", "same"])
        self.assertFalse(self._eval(r0_bad)["gates"]["functional_parity"]["passed"])

        # Variant B missing H5 must fail cleanly without KeyError!
        b_missing = _make_full_variant_data()
        del b_missing["B"]["workloads"]["H5"]
        dec_b = self._eval(b_missing)
        self.assertFalse(dec_b["promote"])
        self.assertFalse(dec_b["gates"]["workload_matrix_complete"]["passed"])
        self.assertFalse(dec_b["gates"]["rss_geomean_ratio"]["passed"])
        self.assertIn("B:H5", dec_b["gates"]["rss_geomean_ratio"]["detail"])

        # Missing per-process RSS
        no_rss = _make_full_variant_data(a_rss=None, d_rss=None)
        self.assertFalse(self._eval(no_rss)["gates"]["rss_geomean_ratio"]["passed"])

        # Single incomplete RSS round on H5 must fail BOTH RSS gates closed!
        h5_incomplete = _make_full_variant_data()
        h5_incomplete["D"]["workloads"]["H5"]["rss_complete"] = False
        h5_incomplete["D"]["workloads"]["H5"]["median_rss_kb"] = None
        h5_incomplete["D"]["workloads"]["H5"]["peak_rss_kb"] = None
        dec_h5 = self._eval(h5_incomplete)
        self.assertFalse(dec_h5["gates"]["rss_geomean_ratio"]["passed"])
        self.assertFalse(dec_h5["gates"]["rss_worst_ratio"]["passed"])
        self.assertIn("D:H5", dec_h5["gates"]["rss_geomean_ratio"]["detail"])

        # Missing fixed-point receipt & mismatched candidate SHA binding
        good = _make_full_variant_data()
        self.assertFalse(self._eval(good, fixed_point_receipt=None, fixed_point_verified=False)["gates"]["fixed_point_verified"]["passed"])
        wrong_fp = {
            "candidate_sha256": "9" * 64,
            "stage2_sha256": "f" * 64,
            "stage3_sha256": "f" * 64,
            "fixed_point_verified": True,
        }
        self.assertFalse(self._eval(good, fixed_point_receipt=wrong_fp)["gates"]["fixed_point_verified"]["passed"])

        # Unverified holdout disjointness
        self.assertFalse(self._eval(good, holdout_disjoint_verified=False)["gates"]["holdout_disjoint"]["passed"])

        # Bad ThinLTO / KPGO variant receipt, mismatched binary SHA & tampered build.log SHA
        bad_receipts = _valid_receipts(self.prov["profile_sha256"], self.log, good)
        bad_receipts["D"]["thinlto_shards"] = 0
        self.assertFalse(self._eval(good, variant_receipts=bad_receipts)["gates"]["variant_receipts_verified"]["passed"])
        bad_sha_receipts = _valid_receipts(self.prov["profile_sha256"], self.log, good)
        bad_sha_receipts["D"]["binary_sha256"] = "0" * 64
        self.assertFalse(self._eval(good, variant_receipts=bad_sha_receipts)["gates"]["variant_receipts_verified"]["passed"])
        bad_log_receipts = _valid_receipts(self.prov["profile_sha256"], self.log, good)
        bad_log_receipts["D"]["build_log_sha256"] = "0" * 64
        self.assertFalse(self._eval(good, variant_receipts=bad_log_receipts)["gates"]["variant_receipts_verified"]["passed"])
        missing_log_receipts = _valid_receipts(self.prov["profile_sha256"], self.log, good)
        del missing_log_receipts["D"]["build_log_path"]
        del missing_log_receipts["D"]["build_log_sha256"]
        self.assertFalse(self._eval(good, variant_receipts=missing_log_receipts)["gates"]["variant_receipts_verified"]["passed"])

    def test_promotion_rejects_speedup_slowdown_rss_size_pmu_and_hot_mass(self):
        slow = _make_full_variant_data(d_wall={h: 98.0 for h in HOLDOUT_IDS})
        self.assertFalse(self._eval(slow)["gates"]["geomean_speedup_d_vs_a"]["passed"])

        reg = {h: 85.0 for h in HOLDOUT_IDS}
        reg["H8"] = 106.0
        self.assertFalse(self._eval(_make_full_variant_data(d_wall=reg))["gates"]["worst_holdout_slowdown"]["passed"])

        self.assertFalse(self._eval(_make_full_variant_data(d_rss=106000.0))["gates"]["rss_worst_ratio"]["passed"])
        self.assertFalse(self._eval(_make_full_variant_data(d_size=12_000_000))["gates"]["binary_size_ratio"]["passed"])
        self.assertFalse(self._eval(_make_full_variant_data(), require_pmu=True)["gates"]["pmu_available"]["passed"])

        low_mass = {**self.prov, "hot_mass_matched": 89, "hot_mass_total": 100}
        dec = self._eval(_make_full_variant_data(), provenance=low_mass)
        self.assertFalse(dec["gates"]["profile_hot_mass"]["passed"])

    def test_atomic_promote_rejects_symlinks_missing_sha_and_forbidden_paths(self):
        cand = self.base / "cand_kova"
        cand.write_bytes(b"real-compiler-binary")
        cand_sha = hashlib.sha256(cand.read_bytes()).hexdigest()

        # Missing SHA-256 must fail closed!
        dec_nosha = self.base / "dec_nosha.json"
        dec_nosha.write_text(json.dumps({
            "promote": True, "decision": "PROMOTE", "candidate_binary": str(cand),
            "gates": {g: {"passed": True} for g in qual.MANDATORY_PROMOTION_GATES},
        }))
        with self.assertRaisesRegex(RuntimeError, "candidate_sha256"):
            qual.promote_binary(dec_nosha, self.base / "out1")

        # Missing mandatory gate in decision.json must fail closed!
        dec_missing_gate = self.base / "dec_missing_gate.json"
        partial_gates = {g: {"passed": True} for g in qual.MANDATORY_PROMOTION_GATES if g != "fixed_point_verified"}
        dec_missing_gate.write_text(json.dumps({
            "promote": True, "decision": "PROMOTE",
            "candidate_binary": str(cand), "candidate_sha256": cand_sha,
            "gates": partial_gates,
        }))
        with self.assertRaisesRegex(RuntimeError, "fixed_point_verified"):
            qual.promote_binary(dec_missing_gate, self.base / "out_mg")

        # Symlinked destination must fail closed!
        dec_ok = self.base / "dec_ok.json"
        dec_ok.write_text(json.dumps({
            "promote": True, "decision": "PROMOTE",
            "candidate_binary": str(cand), "candidate_sha256": cand_sha,
            "gates": {g: {"passed": True} for g in qual.MANDATORY_PROMOTION_GATES},
        }))
        kova_exe_name = "kova.exe" if sys.platform == "win32" else "kova"
        out_sym = self.base / "out_sym"
        out_sym.mkdir()
        target_victim = self.base / "victim"
        target_victim.write_bytes(b"victim")
        os.symlink(target_victim, out_sym / kova_exe_name)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            qual.promote_binary(dec_ok, out_sym)
        self.assertEqual(target_victim.read_bytes(), b"victim")

        # Forbidden overwrite path must fail closed!
        out_forb = self.base / "out_forb"
        out_forb.mkdir()
        prod = out_forb / kova_exe_name
        prod.write_bytes(b"bootstrap")
        with self.assertRaisesRegex(RuntimeError, "producer/bootstrap"):
            qual.promote_binary(dec_ok, out_forb, forbid_overwrite=[prod])

        # Clean promotion succeeds and writes verified receipt!
        out_good = self.base / "out_good"
        dest = qual.promote_binary(dec_ok, out_good, forbid_overwrite=[prod])
        self.assertEqual(dest.read_bytes(), b"real-compiler-binary")
        rec = json.loads((out_good / "promotion_receipt.json").read_text())
        self.assertEqual(rec["sha256"], cand_sha)

    def test_distinct_holdout_runners_and_wait4_rss(self):
        # Verify _run_with_process_rss uses per-process execution without RUSAGE_CHILDREN.
        rc, out, _, ms, rss = qual._run_with_process_rss(
            [os.environ.get("PYTHON", "python3"), "-c", "print('hello')"],
            env=os.environ,
            cwd=self.base,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "hello")
        self.assertGreaterEqual(ms, 0.0)
        if hasattr(os, "wait4"):
            self.assertIsNotNone(rss)
            self.assertGreater(rss, 0)

        # Ensure run_kpgo_qual.py contains explicit branches for H1..H8.
        src = (REPO_ROOT / "scripts" / "run_kpgo_qual.py").read_text(encoding="utf-8")
        for hid in ("H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8"):
            self.assertIn(f'"{hid}"', src)

    def test_r4_combine_rss_and_training_files_binding(self):
        # Missing client or daemon RSS must return None (fail closed, never coerce to 0).
        self.assertEqual(qual.combine_client_daemon_rss(1000, 2000), 3000)
        self.assertIsNone(qual.combine_client_daemon_rss(None, 2000))
        self.assertIsNone(qual.combine_client_daemon_rss(1000, None))
        self.assertIsNone(qual.combine_client_daemon_rss(0, 2000))
        self.assertIsNone(qual.combine_client_daemon_rss(1000, 0))

        # Exact (realpath, sha256) binding against provenance["training_files"].
        t, h, tfx, hfx = corpus.generate_manifests(5301001, 5301999, smoke=True)
        troot = self.base / "train_r4"
        hroot = self.base / "hold_r4"
        corpus._write_fixtures(troot, tfx)
        corpus._write_fixtures(hroot, hfx)
        tm_path = troot / "train_manifest.json"
        tm_path.write_text(json.dumps(t), encoding="utf-8")
        h_digests, h_paths = corpus.collect_manifest_disk_digests(h, hroot)
        training_files = [
            {"realpath": os.path.realpath(str(troot / f["relpath"])), "sha256": f["sha256"]}
            for w in t["workloads"] for f in w["files"]
        ]
        good_prov = {
            "training_manifest_path": str(tm_path),
            "training_files": training_files,
            "training_content_digests": t["content_digests"],
        }
        self.assertTrue(qual.verify_training_manifest_binding(good_prov, h_digests, h_paths))

        # Missing training_files -> False
        self.assertFalse(qual.verify_training_manifest_binding(
            {k: v for k, v in good_prov.items() if k != "training_files"}, h_digests, h_paths
        ))
        # Tampered realpath -> False
        bad_path = {**good_prov, "training_files": [{**training_files[0], "realpath": "/tmp/wrong.kova"}, *training_files[1:]]}
        self.assertFalse(qual.verify_training_manifest_binding(bad_path, h_digests, h_paths))
        # Tampered digest -> False
        bad_sha = {**good_prov, "training_files": [{**training_files[0], "sha256": "0" * 64}, *training_files[1:]]}
        self.assertFalse(qual.verify_training_manifest_binding(bad_sha, h_digests, h_paths))


class KovaSelfPgoCmakeTest(unittest.TestCase):
    def setUp(self):
        self.text = CMAKE_PATH.read_text(encoding="utf-8")

    def test_balanced_cmake_control_blocks_and_no_invalid_regex_quantifier(self):
        for opener, closer in (("if", "endif"), ("foreach", "endforeach"), ("function", "endfunction")):
            opens = len(re.findall(rf"(?m)^\s*{opener}\s*\(", self.text))
            closes = len(re.findall(rf"(?m)^\s*{closer}\s*\(", self.text))
            self.assertEqual(opens, closes, f"unbalanced {opener}/{closer}: {opens} vs {closes}")
        self.assertNotIn("{40}", self.text, "CMake regex does not support {40} repetition quantifier")
        self.assertIn("string(LENGTH", self.text)

    def test_required_options_variants_canonical_path_and_forwarding(self):
        self.assertNotIn("KOVA_SELF_PGO_REQUIRE_PROVENANCE", self.text)
        for token in (
            "KOVA_SELF_PGO",
            "KOVA_SELF_THINLTO",
            "KOVA_SELF_PGO_STAGE",
            "KOVA_SELF_PGO_PROFDATA",
            "OFF|GEN|USE",
            'set(_merged "${_merged_dir}/compiler.kpgo")',
            "--merged-dir",
            "--merge-only",
            "--no-merge",
            "--apply-match-report",
            "kova_pgo_match",
            "kova_pgo_fixed_point",
            "fixed_point_receipt.json",
            "build_log_path",
            "build_log_sha256",
            "kpgo_applied=true",
            "kova_pgo_baseline_a",
            "kova_pgo_baseline_b",
            "kova_pgo_opt_c",
            "kova_pgo_opt_d",
            "kova_pgo_opt",
            "kova_pgo_qualify",
            "kova_pgo_promote",
            "KOVA_MUSL_SYSROOT",
            "CMAKE_TOOLCHAIN_FILE",
            "CMAKE_MSVC_RUNTIME_LIBRARY",
            "VCPKG_TARGET_TRIPLET",
            "CMAKE_PROJECT_kova_INCLUDE=",
            "KOVA_THINLTO=",
            "KOVA_NO_CACHE=1",
            "cmake_language(DEFER CALL kova_self_pgo)",
        ):
            self.assertIn(token, self.text, f"missing required CMake token: {token}")


if __name__ == "__main__":
    unittest.main()
