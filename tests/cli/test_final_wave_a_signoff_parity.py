#!/usr/bin/env python3
"""KOV-2007 / KOV-2015 Dual-Manager DMA parity & joint 4-RFC signoff tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _final_wave_a_harness import run_kova


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")


def _valid_dma_payload() -> dict:
    return {
        "schema": "dual_manager_dma_v1",
        "host_manager": {
            "lease_id": "lease-001",
            "buffer_len": 4096,
            "align": 64,
            "owner_state": "handed_off",
            "fence_digest": "fence-abc123",
        },
        "device_manager": {
            "lease_id": "lease-001",
            "buffer_len": 4096,
            "align": 64,
            "owner_state": "active_dma",
            "fence_digest": "fence-abc123",
        },
        "dma_transfer": {
            "src_range": [0, 1024],
            "dst_range": [2048, 3072],
            "direction": "same_buffer",
            "completed": True,
        },
    }


def _valid_receipts_payload() -> dict:
    return {
        "schema": "rfc_receipts_v1",
        "rfc1_ownership": {"name": "rfc1_ownership", "status": "pass", "quarantined": False},
        "rfc2_verify_quarantine": {"name": "rfc2_verify_quarantine", "status": "pass", "quarantined": False},
        "rfc3_g2_resource_facts": {"name": "rfc3_g2_resource_facts", "status": "pass", "quarantined": False},
        "rfc4_dual_manager_dma": {"name": "rfc4_dual_manager_dma", "status": "pass", "quarantined": False},
    }


class FinalWaveASignoffParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gfwa-signoff-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_joint_signoff_returns_go_when_dma_and_all_four_rfcs_pass(self) -> None:
        ev_dir = self.tmp / "evidence_go"
        out_path = self.tmp / "signoff_go.json"
        _write_json(ev_dir / "dual_manager_dma.json", _valid_dma_payload())
        _write_json(ev_dir / "rfc_receipts.json", _valid_receipts_payload())

        proc = run_kova(
            [
                "verify",
                "--joint-signoff",
                "--evidence-dir",
                str(ev_dir),
                "--signoff-out",
                str(out_path),
            ],
            cwd=self.tmp,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(report["schema"], "rfc_joint_signoff_v1")
        self.assertTrue(report["dma_parity_ok"])
        self.assertEqual(report["release_recommendation"], "GO")

    def test_joint_signoff_returns_no_go_on_dma_overlap_or_quarantined_rfc(self) -> None:
        ev_dir = self.tmp / "evidence_nogo"
        out_path = self.tmp / "signoff_nogo.json"
        bad_dma = _valid_dma_payload()
        bad_dma["dma_transfer"]["dst_range"] = [512, 1536]
        bad_receipts = _valid_receipts_payload()
        bad_receipts["rfc2_verify_quarantine"]["quarantined"] = True
        _write_json(ev_dir / "dual_manager_dma.json", bad_dma)
        _write_json(ev_dir / "rfc_receipts.json", bad_receipts)

        proc = run_kova(
            [
                "verify",
                "--joint-signoff",
                "--evidence-dir",
                str(ev_dir),
                "--signoff-out",
                str(out_path),
            ],
            cwd=self.tmp,
        )
        self.assertNotEqual(proc.returncode, 0, "expected overlapping DMA + quarantined RFC to fail signoff")
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["dma_parity_ok"])
        self.assertEqual(report["release_recommendation"], "NO_GO")


if __name__ == "__main__":
    unittest.main()
