#!/usr/bin/env python3
"""KOV-747 (G00): Baseline SHA Audit, Governed Entrypoints & `--sanitize=mem` Test."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov747G00Contract(unittest.TestCase):
    def test_g00_manifest_and_keelc_sanitize_mem(self) -> None:
        manifest = json.loads((REPO_ROOT / "contracts/arg-governor/g00_entrypoint_audit.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["locked_baseline_sha"], "ffa00842cd1f8b085ea75c797a48b40ec6a33988")
        self.assertFalse(manifest["invariants"]["semantic_action_key_depends_on_resource_budget"])
        for entry in manifest["governed_entrypoints"]:
            self.assertTrue((REPO_ROOT / entry["driver_file"]).exists(), entry["driver_file"])
            self.assertTrue((REPO_ROOT / entry["engine_file"]).exists(), entry["engine_file"])

        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            shutil.copy2(REPO_ROOT / "compiler/arg_governor/g00_baseline_contract.keel", pkg / "g00_baseline_contract.keel")
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov747_g00_contract.keel", pkg / "test_kov747_g00_contract.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov747_g00_contract.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
