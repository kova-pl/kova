"""Shared helpers for the Giant-P1-Pack3 compiler inspection suites."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KOVA = PROJECT_ROOT / "build" / "kova"


def kova_bin() -> Path:
    configured = os.environ.get("KOVA_BIN")
    return Path(configured).expanduser() if configured else DEFAULT_KOVA


class Pack3Harness:
    """Small, deterministic wrapper around the Kova command line."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.kova = kova_bin()
        self.env = {
            **os.environ,
            "KOVA_CACHE_DIR": str(root / "cache"),
            "KEEL_FRONTEND_CACHE": "1",
            "KEEL_CGU_CACHE": "1",
        }

    def write(self, relative: str, source: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def run(
        self,
        args: Sequence[str | os.PathLike[str]],
        *,
        timeout: float = 30,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [str(self.kova), *(str(arg) for arg in args)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"command failed ({result.returncode}): {self.kova} {' '.join(map(str, args))}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        return result

    def run_json(
        self,
        args: Sequence[str | os.PathLike[str]],
        *,
        timeout: float = 30,
        check: bool = True,
    ) -> dict[str, Any]:
        result = self.run(args, timeout=timeout, check=check)
        output = result.stdout.strip()
        if not output:
            raise AssertionError(f"expected JSON on stdout from {self.kova} {' '.join(map(str, args))}")
        decoder = json.JSONDecoder()
        for line in reversed(output.splitlines()):
            candidate = line.strip()
            if candidate.startswith(("{", "[")):
                try:
                    value, _ = decoder.raw_decode(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    return value
        raise AssertionError(f"no JSON object found in stdout:\n{result.stdout}")

    def build(self, source: Path, output: Path | None = None) -> Path:
        artifact = output or (self.root / "program")
        self.run(["build", source, "--opt=0", "-o", artifact], timeout=45)
        return artifact

    def execute(self, artifact: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(artifact)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=20,
        )


class Pack3TestCase(unittest.TestCase):
    """Base test case providing an isolated Kova workspace."""

    def setUp(self) -> None:
        super().setUp()
        self._directory = Path(tempfile.mkdtemp(prefix="kova-pack3-"))
        self.harness = Pack3Harness(self._directory)
        if not self.harness.kova.is_file():
            self.skipTest(f"Kova binary not found at {self.harness.kova}; set KOVA_BIN")

    def tearDown(self) -> None:
        shutil.rmtree(self._directory, ignore_errors=True)
        super().tearDown()

    def assertDiagnostic(self, result: subprocess.CompletedProcess[str], code: str) -> None:
        combined = result.stdout + result.stderr
        self.assertIn(code, combined)

    def assertJsonContains(self, value: Mapping[str, Any], expected: Mapping[str, Any]) -> None:
        for key, item in expected.items():
            self.assertIn(key, value)
            self.assertEqual(value[key], item, msg=f"key {key!r}")
