"""End-to-end CLI integration for DWU 053."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import support
from tools.registry.index_format import serialize_snapshot


class CliTests(unittest.TestCase):
    def _run(self, snapshot, *arguments: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "snapshot.json"
            path.write_bytes(
                serialize_snapshot(snapshot).encode("utf-8")
            )
            environment = dict(os.environ)
            environment["PYTHONPATH"] = str(support.REPO_ROOT)
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "tools.registry.solver",
                    str(path),
                    *arguments,
                ],
                cwd=support.REPO_ROOT,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )

    def test_cli_resolves_json_output(self) -> None:
        completed = self._run(
            support.ecosystem_snapshot(),
            "--require",
            "app=^1",
            "--format",
            "json",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        versions = {
            item["name"]: item["version"]
            for item in payload["selections"]
        }
        self.assertEqual(versions["left"], "1.0.0")
        self.assertEqual(versions["shared"], "1.5.0")

    def test_cli_prints_conflict_and_exits_nonzero(self) -> None:
        completed = self._run(
            support.unsatisfiable_snapshot(),
            "--require",
            "app=^1",
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("version solving failed", completed.stderr)
        self.assertIn(
            "no published version of shared satisfies all requirements",
            completed.stderr,
        )


if __name__ == "__main__":
    unittest.main()
