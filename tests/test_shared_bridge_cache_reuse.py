#!/usr/bin/env python3
"""Test cache publication. Pass --integration to also build two Stage-1 compilers."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PUBLISHER = ROOT / "scripts/toolchain_cache.py"
INTEGRATION = False
CMAKE_ARGS = []


class CacheTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="keel-toolchain-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.env = os.environ.copy()
        self.env.pop("DYLD_LIBRARY_PATH", None)
        self.env.pop("LD_LIBRARY_PATH", None)

    def run_logged(self, name, *args, expected=0):
        log = self.root / f"{name}.log"
        with log.open("wb") as output:
            result = subprocess.run(args, env=self.env, stdout=output, stderr=subprocess.STDOUT,
                                    timeout=1200, check=False)
        if result.returncode != expected:
            with log.open(encoding="utf-8", errors="replace") as stream:
                self.fail(f"{args!r} exited {result.returncode}\n{''.join(deque(stream, maxlen=80))}")
        return log.read_text(encoding="utf-8", errors="replace")

    def test_concurrent_publication_keeps_one_complete_entry(self):
        key = "a" * 64
        artifact = self.root / "cache" / key / "libkeel_llvm_bridge.so"
        source = self.root / "bridge.h"
        source.write_text("#define ABI_VERSION 1\n", encoding="utf-8")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        manifest = self.root / "inputs"
        manifest.write_text(f"{key}\n{digest}\t{source}\n", encoding="utf-8")
        candidates = [self.root / "one", self.root / "two"]
        for candidate in candidates:
            candidate.write_bytes(candidate.name.encode() * 1024 * 1024)

        def publish(index):
            return self.run_logged(f"publish-{index}", sys.executable, PUBLISHER, "publish",
                                   artifact, candidates[index], manifest)

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(publish, index) for index in range(2)]
            while not all(result.done() for result in pending):
                if artifact.parent.exists():
                    self.assertTrue(artifact.is_file())
                    self.assertTrue(artifact.with_name("metadata.json").is_file())
                    break
            for result in pending:
                result.result()
        self.run_logged("check", sys.executable, PUBLISHER, "check", artifact)
        self.assertIn(artifact.read_bytes(), [candidate.read_bytes() for candidate in candidates])
        self.assertEqual(set(artifact.parent.iterdir()), {artifact, artifact.parent / "metadata.json"})
        self.assertEqual(list(artifact.parent.parent.iterdir()), [artifact.parent])

        source.write_text("#define ABI_VERSION 2\n", encoding="utf-8")
        diagnostic = self.run_logged("changed-input", sys.executable, PUBLISHER, "publish",
                                     artifact, candidates[0], manifest, expected=1)
        self.assertIn("input changed during build", diagnostic)
        artifact.write_bytes(b"corrupted")
        diagnostic = self.run_logged("corrupt", sys.executable, PUBLISHER, "check", artifact, expected=1)
        self.assertIn("receipt mismatch", diagnostic)

    def test_stage1_reuses_both_artifacts_and_loads_the_selected_bridge(self):
        if not INTEGRATION:
            self.skipTest("pass --integration with a static LLVM and LLD SDK")
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            self.skipTest("automatic toolchain cache is a macOS/Linux feature")
        source_a = self.root / "source-a"
        source_b = self.root / "checkout" / "source-b"
        tracked = subprocess.check_output(["git", "-C", ROOT, "ls-files", "-z"]).split(b"\0")
        for source in (source_a, source_b):
            for name in filter(None, tracked):
                relative = Path(os.fsdecode(name))
                destination = source / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, destination, follow_symlinks=False)

        cache = self.root / "cache"
        for variable in ("KOVA_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR", "KEEL_CACHE_DIR"):
            self.env[variable] = str(cache)
        build_a, build_b, changed = (self.root / name for name in ("build-a", "build-b", "changed"))
        config = ["-G", "Ninja", "-DCMAKE_BUILD_TYPE=Debug", "-DKEEL_CACHE_STAGE1_OBJECTS=ON"]

        def configure(source, build, name, *options):
            # Match the checkout-specific flags used by Swarm.
            mappings = f"-ffile-prefix-map={source}=. -fdebug-prefix-map={source}/build=./build"
            output = self.run_logged(name, "cmake", "-S", source, "-B", build, *config,
                                     f"-DCMAKE_C_FLAGS={mappings}", f"-DCMAKE_CXX_FLAGS={mappings}",
                                     *CMAKE_ARGS, *options)
            matches = re.findall(r"Kova toolchain cache (hit|miss) \(([^)]+)\): ([0-9a-f]{64})", output)
            return {kind: (status, key) for status, kind, key in matches}

        cold = configure(source_a, build_a, "configure-a")
        self.assertEqual({kind: status for kind, (status, _) in cold.items()},
                         {"llvm-bridge": "miss", "runtime-core": "miss"})
        self.run_logged("build-a", "cmake", "--build", build_a, "--target", "kova")
        bridge_key = cold["llvm-bridge"][1]
        bridge_dir = cache / "toolchains" / "llvm-bridge" / bridge_key
        suffix = ".dylib" if sys.platform == "darwin" else ".so"
        bridge = bridge_dir / ("libkeel_llvm_bridge" + suffix)
        for artifact in (bridge, cache / "toolchains/runtime-core" / cold["runtime-core"][1] / "libkova_rt_core.a"):
            self.assertTrue(artifact.is_file())
            self.assertTrue(artifact.with_name("metadata.json").is_file())

        warm = configure(source_b, build_b, "configure-b")
        self.assertEqual(warm, {kind: ("hit", key) for kind, (_, key) in cold.items()})
        output = self.run_logged("build-b", "cmake", "--build", build_b, "--target", "kova")
        self.assertNotIn("llvm_bridge.cpp", output)
        self.assertNotIn("Linking CXX shared library", output)
        self.assertNotIn("Compiling Kova runtime object", output)
        self.assertFalse(list(build_b.rglob(bridge.name)))
        self.assertEqual((build_b / "libkova_rt_core.a").read_bytes(),
                         (build_a / "libkova_rt_core.a").read_bytes())

        exe = build_b / "stage1-bin/kova"
        flags = ["otool", "-l"] if sys.platform == "darwin" else ["readelf", "-d"]
        output = self.run_logged("rpaths", *flags, exe)
        self.assertIn(str(bridge_dir), output)
        self.assertIn("@loader_path" if sys.platform == "darwin" else "$ORIGIN", output)
        self.run_logged("run-stage1", exe, "--version")

        restored = self.root / "restored-objects"
        restored.mkdir()
        restored_object = restored / "kova.o"
        shutil.copy2(build_a / "stage1-bin/kova.o", restored_object)
        prebuilt_option = f"-DKEEL_PREBUILT_STAGE1_OBJECTS={restored}"
        prebuilt = configure(source_b, self.root / "build-restored", "configure-restored", prebuilt_option)
        self.assertEqual(prebuilt["llvm-bridge"], warm["llvm-bridge"])
        self.assertEqual(prebuilt["runtime-core"][0], "miss")
        self.assertNotEqual(prebuilt["runtime-core"][1], warm["runtime-core"][1])
        with restored_object.open("ab") as stream:
            stream.write(b"changed object bytes")
        replaced = configure(source_b, self.root / "build-restored", "configure-replaced", prebuilt_option)
        self.assertEqual(replaced["llvm-bridge"], prebuilt["llvm-bridge"])
        self.assertEqual(replaced["runtime-core"][0], "miss")
        self.assertNotEqual(replaced["runtime-core"][1], prebuilt["runtime-core"][1])

        header = source_b / "compiler/backend/llvm/bridge/llvm_bridge.h"
        header.touch()
        self.assertEqual(configure(source_b, changed, "configure-touched"), warm)
        with header.open("a", encoding="utf-8") as stream:
            stream.write("\n/* Cache regression input. */\n")
        updated = configure(source_b, changed, "configure-modified")
        self.assertEqual(updated["llvm-bridge"][0], "miss")
        self.assertNotEqual(updated["llvm-bridge"][1], bridge_key)
        self.assertEqual(updated["runtime-core"][0], "miss")
        self.assertNotEqual(updated["runtime-core"][1], warm["runtime-core"][1])
        self.run_logged("build-modified", "cmake", "--build", changed, "--target", "kova-seed-boot")
        output = self.run_logged("rpaths-modified", *flags, changed / "kova-seed-boot")
        self.assertIn(str(changed / "llvm-bridge" / updated["llvm-bridge"][1]), output)
        self.assertNotIn(str(bridge_dir), output)

        runtime_header = source_b / "runtime/abi/include/keel/runtime/rt_wait_core.h"
        with runtime_header.open("a", encoding="utf-8") as stream:
            stream.write("\n/* Runtime cache regression input. */\n")
        runtime_changed = configure(source_b, changed, "configure-runtime-modified")
        self.assertEqual(runtime_changed["llvm-bridge"], ("hit", updated["llvm-bridge"][1]))
        self.assertEqual(runtime_changed["runtime-core"][0], "miss")
        self.assertNotEqual(runtime_changed["runtime-core"][1], updated["runtime-core"][1])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--integration", action="store_true")
    parser.add_argument("--cmake-arg", action="append", default=[])
    options, remaining = parser.parse_known_args()
    INTEGRATION, CMAKE_ARGS = options.integration, options.cmake_arg
    unittest.main(argv=[sys.argv[0], *remaining])
