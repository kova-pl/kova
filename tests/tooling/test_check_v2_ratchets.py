"""Unit tests for scripts/check_v2_ratchets.py."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import check_v2_ratchets as ratchets

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_clean_repo(root: Path) -> None:
    (root / "compiler/diagnostics").mkdir(parents=True)
    (root / "compiler/ct_jit/worker").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "tests/tooling").mkdir(parents=True)
    (root / ".github/workflows").mkdir(parents=True)

    (root / "compiler/daemon_session.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/daemon_scheduler.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/daemon_worker.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/diagnostics/registry.kova").write_text("// ok\n", encoding="utf-8")
    (root / "compiler/ct_jit/protocol.kova").write_text(
        'pub const PROTO: str = "CTJ2"\n', encoding="utf-8"
    )
    proj_lines = "\n".join(f"pub struct {name} {{}}" for name in ratchets.SEMANTIC_PROJECTIONS)
    (root / "compiler/projections.kova").write_text(proj_lines + "\n", encoding="utf-8")
    (root / "compiler/ct_jit/worker/ct_worker.kova").write_text(
        "import x.isa.exec_mem\n", encoding="utf-8"
    )
    (root / "scripts/check_compiler_mem_hygiene.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (root / "tests/tooling/test_cbpir_schema_parity.py").write_text("# test\n", encoding="utf-8")
    (root / ".github/workflows/nightly.yml").write_text(
        "inputs:\n  bootstrap_checkpoint:\n    type: boolean\n", encoding="utf-8"
    )
    (root / "bootstrap.lock").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "stage0_version": "v0.0.0-nightly.202701011435",
                "artifacts": {
                    "linux-aarch64": {},
                    "linux-x86_64": {},
                    "macos-arm64": {},
                    "windows-x86_64": {},
                },
            }
        ),
        encoding="utf-8",
    )


class CheckV2RatchetsTests(unittest.TestCase):
    def test_clean_fixture_passes_enforce_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_repo(root)
            report = ratchets.run_ratchets(root, mode="enforce")
            self.assertEqual(report["summary"]["total"], 13)
            self.assertTrue(report["passed"], report)
            self.assertEqual(report["summary"]["failed"], 0)
            self.assertEqual(report["summary"]["passed_clean"], 13)

    def test_enforce_mode_catches_retired_markers_and_stage1_exec_mem(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_repo(root)
            (root / "compiler/bad.kova").write_text(
                "\n".join(
                    [
                        "import x.isa.exec_mem",
                        "fn f() { a.merge_from(b) }",
                        'const M = "KQEX v15"',
                        'const B = "foo.bmeta json"',
                        'const C = "CTJ1"',
                        'const K = "KTH1"',
                        "struct PersistentTestHost {}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (root / "scripts/bad.sh").write_text("export KEEL_BOOTSTRAP_REWRITE=1\n", encoding="utf-8")
            report = ratchets.run_ratchets(root, mode="enforce")
            self.assertFalse(report["passed"])
            by_id = {item["id"]: item for item in report["ratchets"]}
            for rid in ("R07", "R09", "R11", "R12", "R13"):
                with self.subTest(ratchet=rid):
                    self.assertFalse(by_id[rid]["passed"])
                    self.assertTrue(by_id[rid]["violations"])

    def test_baseline_mode_fails_when_root_monolith_exceeds_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_clean_repo(root)
            for idx in range(ratchets.BASELINE_LIMITS["root_kova_files"] + 1):
                (root / f"compiler/f{idx}.kova").write_text("\n", encoding="utf-8")
            report = ratchets.run_ratchets(root, mode="baseline", only={"R02"})
            self.assertFalse(report["passed"])
            self.assertEqual(report["ratchets"][0]["id"], "R02")
            self.assertIn("files", report["ratchets"][0]["violations"][0])

    def test_repo_baseline_mode_cli_json(self):
        proc = subprocess.run(
            [sys.executable, "-B", "scripts/check_v2_ratchets.py", "--mode", "baseline", "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["mode"], "baseline")
        self.assertEqual(payload["summary"]["total"], 13)
        self.assertTrue(payload["passed"])
        self.assertEqual([r["id"] for r in payload["ratchets"]], [f"R{i:02d}" for i in range(1, 14)])

    def test_repo_enforce_mode_reports_expected_debt(self):
        report = ratchets.run_ratchets(REPO_ROOT, mode="enforce")
        self.assertFalse(report["passed"])
        failed_ids = {item["id"] for item in report["ratchets"] if not item["passed"]}
        self.assertTrue({"R07", "R11", "R12", "R13"}.issubset(failed_ids))


if __name__ == "__main__":
    unittest.main()
