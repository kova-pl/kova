"""Minimum compiler versions apply throughout a local dependency graph."""
import os
from pathlib import Path
import re
import subprocess

import pytest


@pytest.mark.parametrize("dependency", [False, True])
@pytest.mark.parametrize("field", ["kova_version", "kova"])
@pytest.mark.parametrize("minimum", ["0.1.0", "equal", "0.10.0", "1.0.0"])
def test_minimum_version(tmp_path, dependency, field, minimum):
    binary = Path(os.environ["KOVA_BIN"]).resolve()
    version = subprocess.check_output([binary, "--version"], text=True, timeout=30)
    running = re.search(r"\d+\.\d+\.\d+", version).group()
    if minimum == "equal":
        minimum = running
    (tmp_path / "main.kova").write_text("fn main() -> i64 { return 0 }\n")
    root = tmp_path
    package = "client"
    if dependency:
        (root / "mod.kova").write_text('Mod {name: "client", deps: {helper: {path: "helper"}}}')
        root = root / "helper"
        root.mkdir()
        package = "helper"
        (root / "helper.kova").write_text("package helper\npub fn value() -> i64 { return 1 }\n")
    (root / "mod.kova").write_text(f'Mod {{name: "{package}", {field}: "{minimum}"}}')
    result = subprocess.run([binary, "check", "main.kova"], cwd=tmp_path,
                            capture_output=True, text=True, timeout=90)
    output = result.stdout + result.stderr
    if tuple(map(int, minimum.split("."))) > tuple(map(int, running.split("."))):
        assert result.returncode != 0
        assert f"package `{package}` requires Kova >= {minimum}, running Kova {running}" in output
    else:
        assert result.returncode == 0, output
