#!/usr/bin/env python3
"""Unit tests for C3-01 (KOV-765) Zero-VFS Streaming KBIR Remote Codegen RPC."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c3_01_remote_kbir_rpc.run_c3_01_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c3_01_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC301RemoteKbirRpc(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "remote_kbir_rpc_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["corrupt_rejected"])
        self.assertEqual(oracle["worker_temp_files"], 0)
        self.assertEqual(oracle["remote_digest"], oracle["ref_digest"])
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_4worker_tcp_rpc_and_wx_exec(self) -> None:
        work = Path.home() / ".cache" / "test_c3_01_rpc"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c3_01_oracle(work)
            self.assertTrue(res["passed"])
            self.assertEqual(res["worker_temp_files"], 0)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
