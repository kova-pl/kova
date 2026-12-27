"""Check that zero-method derived impls appear in semantic provenance."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
EXE = Path(sys.argv[1]).resolve()
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
           KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
           KEEL_FRONTEND_CACHE="0")

with tempfile.TemporaryDirectory(prefix="kov2057-provenance-") as folder:
    path = Path(folder) / "main.kova"
    path.write_text("""package main
import std.cmp.{PartialEq, Eq}
@derive(PartialEq, Eq)
pub struct Subject { pub field: i64 }
fn main() -> void {}
""", encoding="utf-8", newline="\n")
    result = subprocess.run([str(EXE), "check", str(path), "--emit-sema-json"],
                            cwd=ROOT, env=ENV, capture_output=True, text=True,
                            timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    marker = next(item for item in report["derived_impls"]
                  if item["trait"].endswith(".Eq"))
    assert marker["methods"] == [], marker
    assert marker["recipe"] == "Eq", marker
    assert marker["file"].endswith("main.kova"), marker
print("PASS derived Eq provenance")
