"""Constant lookup must preserve local and package precedence after index growth."""
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


@pytest.mark.parametrize("order", [("first", "second"), ("second", "first")])
def test_constant_lookup_precedence(tmp_path, order):
    values = {"first": 11, "second": 31}
    for pkg, value in values.items():
        padding = "".join(f"const N{i} = {i}\n" for i in range(150))
        (tmp_path / f"{pkg}.kova").write_text(
            f"package {pkg}\npub const LIMIT = {value}\n" + padding +
            f"pub fn get_{pkg}() -> i64 {{ return LIMIT }}\n"
        )
    imports = "".join(f"import {pkg}.{{get_{pkg}}}\n" for pkg in order)
    (tmp_path / "main.kova").write_text(
        "package app\n" + imports +
        "fn fallback() -> i64 { return LIMIT }\n"
        "fn main() -> i64 {\n"
        "    let LIMIT = 5\n"
        "    return get_first() + get_second() + LIMIT + fallback()\n"
        "}\n"
    )
    subprocess.run([KOVA, "check", "main.kova", "--emit-cbpir=out.kir"],
                   cwd=tmp_path, check=True, timeout=45)
    kir = (tmp_path / "out.kir").read_text()
    for pkg, value in values.items():
        assert f"FN get_{pkg} i64\nRET (scalar i64 {value})" in kir
    # Preserve the existing first-declaration fallback outside either package.
    assert f"FN fallback i64\nRET (scalar i64 {values[order[0]]})" in kir
    assert "(var LIMIT)" in kir


@pytest.mark.parametrize("body,diagnostic", [
    ("fn use_limit() -> i64 { return LIMIT2 }", "E0201"),
    ("const LIMIT = 2", "E0200"),
])
def test_constant_lookup_errors(tmp_path, body, diagnostic):
    (tmp_path / "main.kova").write_text(f"package app\nconst LIMIT = 1\n{body}\n")
    run = subprocess.run([KOVA, "check", "main.kova"], cwd=tmp_path,
                         capture_output=True, text=True, timeout=45)
    assert run.returncode != 0
    assert diagnostic in run.stdout + run.stderr
