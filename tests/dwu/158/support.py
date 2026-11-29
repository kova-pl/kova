"""Shared helpers for the DWU 158 acceptance suite."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import unittest


sys.dont_write_bytecode = True
TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
TOOL_ROOT = REPO_ROOT / "wasm" / "wit-bindgen"
WIT_ROOT = TOOL_ROOT / "wit"
GOLDEN_ROOT = TOOL_ROOT / "golden"
FIXTURES = TEST_DIR / "fixtures"

if str(TOOL_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOL_ROOT))

from wit_bindgen.generator import generate_registry, write_generation
from wit_bindgen.manifest import (
    build_manifest,
    load_manifest,
    manifest_bytes,
    validate_manifest,
)
from wit_bindgen.registry import load_registry


EXPECTED_WORLDS = {
    "keel:wit-bindgen-fixtures@0.1.0/lifecycle",
    "wasi:cli@0.2.0/command",
    "wasi:clocks@0.2.0/imports",
    "wasi:http@0.2.0/proxy",
}

ARTIFACT_NAMES = {
    "SHA256SUMS",
    "bindings.c",
    "bindings.h",
    "exports.keel",
    "handles.json",
    "imports.keel",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-B", str(TOOL_ROOT / "generate.py"), *args]
    return subprocess.run(
        command,
        cwd=cwd or REPO_ROOT,
        env={**os.environ, **(env or {})},
        text=True,
        capture_output=True,
        check=False,
    )


def fresh_registry():
    return load_registry(WIT_ROOT)


def generated_tree(registry=None) -> dict[str, bytes]:
    return generate_registry(
        registry or fresh_registry(),
        wit_root=WIT_ROOT,
    )


def materialize(files: dict[str, bytes]) -> tempfile.TemporaryDirectory:
    directory = tempfile.TemporaryDirectory(prefix="dwu-158-")
    write_generation(Path(directory.name), files)
    return directory


class ToolTestCase(unittest.TestCase):
    maxDiff = None
