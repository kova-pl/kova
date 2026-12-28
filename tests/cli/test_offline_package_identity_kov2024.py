"""Shared RFC 0032 identity cases for 190, 246 and 302."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


FIX = Path(__file__).parent / "fixtures" / "kov2024"
EXPECTED = json.loads((FIX / "expected.json").read_text())


def stage(work, *groups):
    for group in groups:
        for source in (FIX / group).glob("*.kova"):
            shutil.copy(source, work / source.name)


def cli(work, *args, ok=True):
    result = subprocess.run([os.environ["KOVA_BIN"], *args], cwd=work,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode >= 0 and (result.returncode == 0) == ok, result
    return result.stdout + ("" if ok else result.stderr)


def test_same_package_multiple_files(tmp_path):
    stage(tmp_path, "origin_a", "same_package")
    cli(tmp_path, "check", "helper.kova")


@pytest.mark.parametrize("reverse", [False, True])
def test_order_and_aliases(tmp_path, reverse):
    stage(tmp_path, "origin_a")
    imports = ["import identity as first", "import identity as second"]
    (tmp_path / "main.kova").write_text(
        "package app\n" + "\n".join(imports[::-1] if reverse else imports)
        + "\nfn main() -> i64 {\n    let v: first.Token = second.make()\n"
        "    let w: second.Token = v\n    return first.read(w) - second.read(v)\n}\n")
    cli(tmp_path, "check", "main.kova")


def assert_origin(work):
    record = json.loads(cli(work, "query", EXPECTED["symbol"], "--file", "main.kova", "--json"))
    assert record["reexport_of"] == record["canonical_symbol"] == EXPECTED["canonical_symbol"]
    assert record["defining_package"] == "identity"
    assert record["definition"]["col"] > 0
    assert EXPECTED["definition"].items() <= record["definition"].items()
    direct = json.loads(cli(work, "query", "identity.Token", "--file", "main.kova", "--json"))
    assert record["defining_package_id"] == direct["defining_package_id"]
    return record["defining_package_id"]


def test_query_and_diagnostic_origin(tmp_path):
    stage(tmp_path, "origin_a", "forward_b", "consumer_c")
    assert assert_origin(tmp_path)
