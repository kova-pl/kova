"""Check SDK packaging and native/Wasm output isolation."""

import json
import os
from pathlib import Path
import subprocess
import tarfile

import pytest

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("target", ["native", "wasm32-unknown-unknown"])
def test_unused_battery_does_not_change_binary(tmp_path, monkeypatch, target):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    std = tmp_path / "std"
    used = std / "used_battery"
    used.mkdir(parents=True)
    (used / "used_battery.kova").write_text(
        "package std.used_battery\npub fn answer() -> i64 { return 42 }\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("KOVA_STD_DIR", str(std))
    monkeypatch.setenv("KEEL_NO_CACHE", "1")
    source = kova.source("used.kova", """import std.used_battery.{answer}
fn main() -> i64 { return answer() - 42 }
""")
    output = tmp_path / ("used.exe" if target == "native" else "used.wasm")
    flags = [] if target == "native" else [f"--target={target}"]
    command = ("build", source, "--release", *flags, "-o", output)
    kova.run(*command)
    baseline = output.read_bytes()
    assert baseline
    if target.startswith("wasm"):
        assert baseline.startswith(b"\x00asm")
    else:
        subprocess.run([output], check=True, timeout=30)

    battery = std / "unused_battery"
    battery.mkdir()
    (battery / "unused_battery.kova").write_text(
        "package std.unused_battery\npub fn unreferenced() -> i64 { return 1384 }\n",
        encoding="utf-8",
    )
    output.unlink()
    kova.run(*command)
    assert output.read_bytes() == baseline


def test_offline_sdk_archive_layout():
    directory = Path(os.environ.get("KOVA_STD_SDK", ROOT / "build/std-sdk"))
    archives = sorted(directory.glob("kova-std-*.tar.gz"))
    if not archives:
        pytest.skip("build std-precompile or set KOVA_STD_SDK")
    for archive in archives:
        triple = archive.name.removeprefix("kova-std-").removesuffix(".tar.gz")
        cache = f"std/cache/{triple}"
        with tarfile.open(archive) as package:
            assert package.getnames() == sorted(package.getnames())
            assert all(item.isfile() and item.mtime == 0 for item in package.getmembers())
            assert len(package.extractfile("index/std_capability_index.json").read()) <= 550
            assert b"JsonCursor.expect_eof" in package.extractfile("index/std/std.json.txt").read()
            records = json.load(package.extractfile(f"{cache}/packages.json"))
            assert records["target"] == triple
            assert {"std.archive.tar", "std.http", "std.decimal"} <= records["packages"].keys()
            for name, row in records["packages"].items():
                metadata = json.load(package.extractfile(f"{cache}/{row['bmeta']}"))
                assert metadata["version"] == 1 and metadata["fingerprint"]
                assert package.extractfile(f"{cache}/{row['archive']}").read(8) == b"!<arch>\n", name
                if "comptime" in row:
                    assert package.getmember(f"{cache}/{row['comptime']}").size > 0
