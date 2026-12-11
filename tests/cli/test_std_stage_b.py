"""Check SDK packaging and native/Wasm output isolation."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from precompile_std import publish, write_archive


class StageBSdkTests(unittest.TestCase):
    def test_unused_battery_does_not_change_binary(self):
        for target in ("native", "wasm32-unknown-unknown"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                self.check_unused_battery(Path(directory), target)


    def check_unused_battery(self, tmp_path, target):
        kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
        std = tmp_path / "std"
        used = std / "used_battery"
        used.mkdir(parents=True)
        (used / "used_battery.kova").write_text(
            "package std.used_battery\npub fn answer() -> i64 { return 42 }\n",
            encoding="utf-8",
        )
        source = kova.source("used.kova", """import std.used_battery.{answer}
    fn main() -> i64 { return answer() - 42 }
    """)
        output = tmp_path / ("used.exe" if target == "native" else "used.wasm")
        flags = [] if target == "native" else [f"--target={target}"]
        command = ("build", source, "--release", *flags, "-o", output)
        with patch.dict(os.environ, {"KOVA_STD_DIR": str(std), "KEEL_NO_CACHE": "1"}):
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
        with patch.dict(os.environ, {"KOVA_STD_DIR": str(std), "KEEL_NO_CACHE": "1"}):
            kova.run(*command)
        assert output.read_bytes() == baseline


    def test_offline_sdk_archive_layout(self):
        directory = Path(os.environ.get("KOVA_STD_SDK", ROOT / "build/std-sdk"))
        archives = sorted(directory.glob("kova-std-*.tar.gz"))
        if not archives:
            self.skipTest("build std-precompile or set KOVA_STD_SDK")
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

    def test_concurrent_publication_serializes_cache_and_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            triple = "arm64-apple-darwin"
            relative = Path("std/cache") / triple
            final_cache = root / relative
            final_cache.parent.mkdir(parents=True)
            final_archive = root / "sdk.tar.gz"
            index = root / "index"
            (index / "std").mkdir(parents=True)
            (index / "std/x.stale.txt").write_text("stale\n")
            (index / "std_capability_index.json").write_text("{}\n")
            (index / "std_capability_files.txt").write_text("std_capability_index.json\n")

            def stage(label):
                cache = root / label / relative
                cache.mkdir(parents=True)
                (cache / "packages.json").write_text(label)
                archive = root / label / "sdk.tar.gz"
                write_archive(archive, cache, index, triple)
                return cache, archive

            first_cache, first_archive = stage("first")
            second_cache, second_archive = stage("second")
            first_locked = Event()
            release_first = Event()
            second_started = Event()
            second_locked = Event()
            replace = Path.replace

            def delayed_replace(path, destination):
                if path == first_archive:
                    first_locked.set()
                    assert release_first.wait(10)
                if path == second_archive:
                    second_locked.set()
                return replace(path, destination)

            def second_publish():
                second_started.set()
                publish(second_cache, second_archive, final_cache, final_archive)

            with patch.object(Path, "replace", delayed_replace), ThreadPoolExecutor(2) as workers:
                first = workers.submit(publish, first_cache, first_archive, final_cache, final_archive)
                try:
                    assert first_locked.wait(10)
                    second = workers.submit(second_publish)
                    assert second_started.wait(10)
                    assert not second_locked.wait(0.2)
                finally:
                    release_first.set()
                first.result()
                second.result()
            assert (final_cache / "packages.json").read_text() == "second"
            with tarfile.open(final_archive) as sdk:
                assert sdk.extractfile(f"{relative.as_posix()}/packages.json").read() == b"second"
                assert sdk.getnames() == ["index/std_capability_index.json", f"{relative.as_posix()}/packages.json"]
