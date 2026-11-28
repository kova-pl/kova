"""CLI and hash-seed determinism checks for DWU 014."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import support


class CLITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.json_bytes = support.GOLDEN_JSON.read_bytes()
        cls.ndjson_bytes = support.GOLDEN_NDJSON.read_bytes()

    def run_cli(
        self,
        *arguments: str,
        stdin: bytes | None = None,
        seed: str | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        if seed is not None:
            environment["PYTHONHASHSEED"] = seed
        return subprocess.run(
            [sys.executable, "-B", "-m", "tools.registry.index_format", *arguments],
            cwd=support.REPO_ROOT,
            env=environment,
            input=stdin,
            capture_output=True,
            check=False,
        )

    def test_validate_reports_the_verified_digest(self) -> None:
        completed = self.run_cli("validate", str(support.GOLDEN_JSON))
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        output = completed.stdout.decode()
        self.assertIn(support.GOLDEN_DIGEST, output)
        self.assertIn("packages=5", output)
        self.assertEqual(completed.stderr, b"")

    def test_digest_command_accepts_ndjson(self) -> None:
        completed = self.run_cli("digest", str(support.GOLDEN_NDJSON))
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(completed.stdout.decode().strip(), support.GOLDEN_DIGEST)

    def test_canonicalize_matches_golden_ndjson(self) -> None:
        completed = self.run_cli(
            "canonicalize",
            "-",
            "--format",
            "ndjson",
            stdin=self.json_bytes,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(completed.stdout, self.ndjson_bytes)

    def test_canonical_bytes_are_hash_seed_independent(self) -> None:
        outputs = []
        for seed in ("1", "987654", "random"):
            completed = self.run_cli(
                "canonicalize",
                "-",
                stdin=self.json_bytes,
                seed=seed,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            outputs.append(completed.stdout)
        self.assertEqual(outputs, [self.json_bytes] * len(outputs))

    def test_invalid_input_exits_nonzero_without_output(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kovar-dwu014-") as directory:
            path = Path(directory) / "broken.json"
            path.write_bytes((support.MALFORMED_DIR / "bad-epoch.json").read_bytes())
            completed = self.run_cli("canonicalize", str(path))
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"invalid_epoch", completed.stderr)

    def test_output_file_is_written_only_on_success(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kovar-dwu014-") as directory:
            output = Path(directory) / "canonical.ndjson"
            completed = self.run_cli(
                "canonicalize",
                "-",
                "--format",
                "ndjson",
                "-o",
                str(output),
                stdin=self.json_bytes,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            self.assertEqual(output.read_bytes(), self.ndjson_bytes)


if __name__ == "__main__":
    unittest.main()
