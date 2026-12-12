#!/usr/bin/env python3
"""Verify that the MCP import closure runs as one native test image."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile

SUITE = Path(__file__).resolve().parent
ROOT = SUITE.parent.parent
HARNESS = ROOT / "tools" / "mcp" / "batch_test.kova"


def run(compiler, command, cache, env):
    result = subprocess.run(
        [str(compiler), command, str(HARNESS), "--global-cache-dir", str(cache), "--timings"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if result.returncode:
        raise RuntimeError(f"kova {command} exited {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout + result.stderr


def verify_run(compiler, workspace, phase, env, expected, warm):
    images = workspace / f"{phase}.images"
    cache = workspace / "cache"
    env = {**env, "KEEL_TEST_CAPTURE_IDS": str(images)}
    run(compiler, "check", cache, env)
    output = run(compiler, "test", cache, env)
    passed = re.findall(r"^\[PASS\] (.+)$", output, re.MULTILINE)
    if sorted(passed) != sorted(expected):
        raise RuntimeError(f"{phase} batch discovered the wrong tests\n{output}")
    build_ids = images.read_text().splitlines() if images.exists() else []
    if len(build_ids) != 1 or not re.fullmatch(r"blake3:[0-9a-f]{64}", build_ids[0]):
        raise RuntimeError(f"{phase} batch must run one linked image, saw {build_ids!r}")
    if len(re.findall(r"^\s*lld_link\s+\d+$", output, re.MULTILINE)) != 1:
        raise RuntimeError(f"{phase} batch must report one native link\n{output}")
    hits = re.search(r"^\s*cgu_hits\s+(\d+)$", output, re.MULTILINE)
    if hits is None or (int(hits[1]) > 0) != warm:
        raise RuntimeError(f"{phase} batch reported unexpected codegen cache hits\n{output}")
    print(f"{phase}: {len(passed)} tests, one native link, {hits[1]} codegen cache hits", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kova", type=Path)
    compiler = parser.parse_args().kova.resolve(strict=True)
    imports = re.findall(r"^import (\w+)$", HARNESS.read_text(), re.MULTILINE)
    expected = [
        name
        for module in imports
        for name in re.findall(r'^@test\("([^"]+)"\)', (HARNESS.parent / f"{module}.kova").read_text(), re.MULTILINE)
    ]
    if not expected or len(expected) != len(set(expected)):
        raise RuntimeError("batch test names must be present and unique")
    env = {**os.environ, "KOVA": str(compiler), "KOVA_STD_DIR": str(ROOT / "std")}
    for key in ("KOVA_NO_CACHE", "KEEL_NO_CACHE", "KEEL_TEST_CAPTURE_IDS"):
        env.pop(key, None)
    with tempfile.TemporaryDirectory(prefix="keel-mcp-batch-") as directory:
        workspace = Path(directory)
        verify_run(compiler, workspace, "cold", {**env, "KEEL_NO_CACHE": "1"}, expected, warm=False)
        run(compiler, "test", workspace / "cache", env)
        verify_run(compiler, workspace, "warm", env, expected, warm=True)


if __name__ == "__main__":
    main()
