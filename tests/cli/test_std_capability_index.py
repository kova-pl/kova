"""Test the offline index and its compact CLI reader."""

import json
import os
from pathlib import Path
import subprocess
import sys

import tempfile
import unittest
from unittest.mock import patch

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
GENERATOR = ROOT / "scripts/generate_std_capability_index.py"


class CapabilityIndexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_generation_with_gbk_default_encoding(self):
        script = """
import pathlib
import runpy
import sys

read_text = pathlib.Path.read_text
def gbk_default(self, encoding=None, errors=None):
    return read_text(self, encoding=encoding or "gbk", errors=errors)
pathlib.Path.read_text = gbk_default
sys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent))
sys.argv = [sys.argv[1], "--out", sys.argv[2]]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        subprocess.run([sys.executable, "-c", script, str(GENERATOR), str(self.directory)],
                       check=True, capture_output=True)
        self.assertTrue((self.directory / "std_capability_index.json").is_file())

    def test_level_zero_and_signatures(self):
        tmp_path = self.directory
        subprocess.run([sys.executable, GENERATOR, "--out", tmp_path], check=True, capture_output=True)
        summary = (tmp_path / "std_capability_index.json").read_bytes()
        assert len(summary) <= 550
        index = json.loads(summary)
        assert set(index) == {"prefix", "Stable", "Beta"}
        assert index["prefix"] == "std."
        assert "json" in index["Stable"]
        packages = json.loads((ROOT / "contracts/std_core_manifest.json").read_text())["packages"]
        for group, tier in (("Stable", "TIER1_FREEZE"), ("Beta", "STD_EXPERIMENTAL")):
            assert {"std." + name.split(".")[0] for name in index[group]} == {
                name for name, row in packages.items() if row["tier"] == tier
            }
        for group in ("Stable", "Beta"):
            for module in index[group]:
                assert (tmp_path / f"std/std.{module}.txt").is_file()
        signatures = (tmp_path / "std/std.json.txt").read_text()
        assert "pub fn encode[T: JsonEncode](value: T) -> String\n" in signatures
        assert "JsonCursor.expect_eof(self) -> Result[void, JsonDecodeErr]\n" in signatures
        assert "return " not in signatures
        for private in ("std.internal", "std.sys", "std.contracts"):
            assert private[4:] not in index["Stable"] + index["Beta"]
            assert not list((tmp_path / "std").glob(private + ".*"))
            assert private not in summary.decode() + signatures
        assert not any("internal" in path.name for path in (tmp_path / "std").iterdir())


    def test_only_public_stable_and_beta_exports(self):
        tmp_path = self.directory
        (tmp_path / "contracts").mkdir()
        (tmp_path / "contracts/std_core_manifest.json").write_text(json.dumps({
            "query_files": {"std/sample.kova": "std.sample"},
            "packages": {
                "std.sample": {"tier": "TIER1_FREEZE"},
                "std.draft": {"tier": "TIER1_FREEZE", "stability": "Experimental"},
                "std.internal": {"tier": "TIER1_FREEZE"},
                "x.sample": {"tier": "TIER1_FREEZE"},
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
        (index / "std").mkdir(parents=True)
        (index / "std/x.sample.txt").write_text("stale slice\n")
        subprocess.run([sys.executable, GENERATOR, "--root", tmp_path, "--out", index], check=True, capture_output=True)
        assert json.loads((index / "std_capability_index.json").read_text()) == {
            "prefix": "std.", "Stable": ["sample"], "Beta": [],
        }
        files = (index / "std_capability_files.txt").read_text().splitlines()
        assert files == ["std_capability_index.json", "std/std.sample.txt"]
        assert (index / files[1]).read_text() == "pub fn visible( value: i64, ) -> i64\n"


    def test_compact_cli_ignores_std_source_override(self):
        tmp_path = self.directory
        kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
        with patch.dict(os.environ, {"KOVA_STD_DIR": str(tmp_path / "no-stdlib")}):
            self.check_compact_cli(kova)


    def check_compact_cli(self, kova):
        compact = kova.run("std", "json", "--compact").stdout
        assert compact == kova.run("std", "std.json", "--compact").stdout
        assert b"JsonCursor.expect_eof" in compact
        assert b"pub fn encode[T: JsonEncode](value: T) -> String" in compact
        assert b"pub " in kova.run("std", "bytes.bitpack", "--compact").stdout
        assert b"pub " in kova.run("std", "x.toml", "--compact").stdout
        assert b"TarEntry" in kova.run("std", "x.archive.tar", "--compact").stdout
        for invalid in ("../std.json", "std.internal", "std.internal.rt", "std.sys", "std.contracts",
                        "archive.tar", "x.archive.unknown", "x.unknown"):
            rejected = kova.run("std", invalid, "--compact", status=1)
            assert not rejected.stdout
            assert b"no offline signature slice" in rejected.stderr
