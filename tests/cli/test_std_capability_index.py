"""Test the offline index and its compact CLI reader."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
GENERATOR = ROOT / "scripts/generate_std_capability_index.py"


def test_level_zero_and_signatures(tmp_path):
    subprocess.run([sys.executable, GENERATOR, "--out", tmp_path], check=True, capture_output=True)
    summary = (tmp_path / "std_capability_index.json").read_bytes()
    assert len(summary) <= 550
    index = json.loads(summary)
    assert set(index) == {"prefix", "Stable", "Beta"}
    assert index["prefix"] == "std."
    assert "json" in index["Stable"]
    assert {"archive.tar", "http"} <= set(index["Beta"])
    for group in ("Stable", "Beta"):
        for module in index[group]:
            assert (tmp_path / f"std/std.{module}.txt").is_file()
    signatures = (tmp_path / "std/std.json.txt").read_text()
    assert "pub fn encode[T: JsonEncode](value: T) -> String\n" in signatures
    assert "JsonCursor.expect_eof(self) -> Result[void, JsonDecodeErr]\n" in signatures
    assert "return " not in signatures
    assert "std.internal" not in summary.decode() + signatures
    assert not any("internal" in path.name or path.name.startswith("x.") for path in (tmp_path / "std").iterdir())


def test_only_public_stable_and_beta_exports(tmp_path):
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/std_core_manifest.json").write_text(json.dumps({
        "packages": {
            "std.sample": {"tier": "core"},
            "std.draft": {"tier": "core", "stability": "Experimental"},
            "std.internal": {"tier": "core"},
            "x.sample": {"tier": "core"},
        },
    }))
    for module in ("std.sample", "std.draft", "std.internal", "x.sample"):
        path = tmp_path / module.replace(".", "/")
        path.parent.mkdir(exist_ok=True)
        path.with_suffix(".kova").write_text(f"""package {module}
/* pub fn commented() {{}} */
@internal
pub fn hidden() {{}}
fn private_helper() {{}}
pub fn visible(
    value: i64,
) -> i64 {{ return value }}
""")
    index = tmp_path / "index"
    subprocess.run([sys.executable, GENERATOR, "--root", tmp_path, "--out", index], check=True, capture_output=True)
    assert json.loads((index / "std_capability_index.json").read_text()) == {
        "prefix": "std.", "Stable": ["sample"], "Beta": [],
    }
    [signature] = (index / "std").iterdir()
    assert signature.read_text() == "pub fn visible( value: i64, ) -> i64\n"


def test_compact_cli_ignores_std_source_override(tmp_path, monkeypatch):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    monkeypatch.setenv("KOVA_STD_DIR", str(tmp_path / "no-stdlib"))
    compact = kova.run("std", "json", "--compact").stdout
    assert compact == kova.run("std", "std.json", "--compact").stdout
    assert b"JsonCursor.expect_eof" in compact
    assert b"pub fn encode[T: JsonEncode](value: T) -> String" in compact
    assert b"pub " in kova.run("std", "archive.tar", "--compact").stdout
    for invalid in ("../std.json", "std.internal", "std.internal.rt", "x.toml"):
        rejected = kova.run("std", invalid, "--compact", status=1)
        assert not rejected.stdout
        assert b"no offline signature slice" in rejected.stderr
