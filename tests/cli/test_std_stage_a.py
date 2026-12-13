"""Verify the transitive Stage-A build inputs and both CI cache keys."""

import os
from pathlib import Path
import subprocess
import sys

import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_cache_helper


class StageAIsolationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_ninja_compiler_inputs_exclude_batteries(self):
        build = Path(os.environ.get("KOVA_BUILD_DIR", ROOT / "build"))
        if not (build / "build.ninja").is_file():
            self.skipTest("set KOVA_BUILD_DIR to a configured Ninja build")
        commands = (build / "CMakeCache.txt").read_text().splitlines()
        ninja = next(line.split("=", 1)[1] for line in commands
                     if line.startswith("CMAKE_MAKE_PROGRAM:"))
        executable = "stage1-bin/kova" + (".exe" if os.name == "nt" else "")
        inputs = subprocess.check_output([ninja, "-C", build, "-t", "inputs", executable], text=True)
        assert "std/bytes/bytes.kova" in inputs
        assert "std/compress/lz4.kova" in inputs
        assert "std/http/" not in inputs
        assert "std/archive/" not in inputs
        assert "std_core_manifest.json" not in inputs
        public_inputs = subprocess.check_output([ninja, "-C", build, "-t", "inputs", "kova"], text=True)
        assert "std_capability_index.json" in public_inputs
        assert "std/http/server.kova" in public_inputs


    def test_battery_changes_preserve_stage1_cache_keys(self):
        tmp_path = self.directory
        for name in ("bootstrap.lock", "cmake/prepare_stage0_std.py", "cmake/std_bootstrap_tier0.txt"):
            destination = tmp_path / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes((ROOT / name).read_bytes())
        entry = tmp_path / ci_cache_helper.STAGE1_ENTRY
        entry.parent.mkdir()
        entry.write_text("import std.bytes\n")
        harness = tmp_path / ci_cache_helper.HARNESS_INPUTS[1]
        harness.parent.mkdir(parents=True)
        harness.write_text("import kova_s1\n")
        core = tmp_path / "std/bytes/bytes.kova"
        core.parent.mkdir(parents=True)
        core.write_text("package std.bytes\n")
        battery = tmp_path / "std/http/server.kova"
        battery.parent.mkdir()
        battery.write_text("package std.http.server\n")
        manifest = tmp_path / "contracts/std_core_manifest.json"
        manifest.parent.mkdir()
        manifest.write_text("{}\n")

        def keys():
            values = ci_cache_helper.stage1_keys(
                tmp_path,
                {"os": "macos", "arch": "aarch64", "build_type": "Release", "native_bridge_key": "bridge"},
                "toolchain",
                executable_identity={},
            )
            return tuple(values[key] for key in ("stage1_objects_action_key", "stage1_exe_action_key"))

        baseline = keys()
        battery.write_text(battery.read_text() + "pub fn new_battery() {}\n")
        manifest.write_text('{"updated":true}\n')
        assert keys() == baseline
        core.write_text(core.read_text() + "// core edit\n")
        edited = keys()
        assert all(old != new for old, new in zip(baseline, edited))
        preparation = tmp_path / "cmake/prepare_stage0_std.py"
        preparation.write_text(preparation.read_text() + "\n# preparation edit\n")
        assert all(old != new for old, new in zip(edited, keys()))
