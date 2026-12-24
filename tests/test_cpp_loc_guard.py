"""Contract tests for the C++ LOC budget and LLVM bridge cache key."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_cpp_loc_guard.py"
SPEC = importlib.util.spec_from_file_location("check_cpp_loc_guard", SCRIPT)
GUARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)

HEADER = "compiler/backend/llvm/bridge/llvm_bridge.h"
SOURCE = "compiler/backend/llvm/bridge/emit.cpp"
PRIVATE_HEADER = "compiler/backend/llvm/bridge/detail/emit.hpp"


class GuardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, path, contents, *, root=None):
        file = (root or self.root) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(contents)
        return file

    def run_guard(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(self.root), *args],
            cwd=self.root, text=True, capture_output=True, check=False,
        )


class CacheKeyTests(GuardTests):
    def setUp(self):
        super().setUp()
        self.inputs = {
            HEADER: b"#define KEEL_LLVM_BRIDGE_ABI_VERSION 1\r\n",
            SOURCE: b'#include "detail/emit.hpp"\nint emit() { return 1; }\n',
            PRIVATE_HEADER: b"int emit();\n",
        }
        for path, content in self.inputs.items():
            self.write(path, content)
        self.configuration = {
            "target": "arm64-apple-darwin",
            "toolchain": {"cxx": "AppleClang 21", "llvm": "23.1", "lld": "23.1"},
            "build_options": {
                "type": "Release", "flags": ["-O2", "-DNDEBUG"],
                "features": {"rtti": False, "pic": True},
            },
        }

    def key(self, *, root=None, **changes):
        return GUARD.bridge_cache_key(root or self.root, **(self.configuration | changes))

    def test_key_is_stable_across_checkout_locations_and_object_order(self):
        other = self.root / "relocated-checkout"
        for path, content in reversed(self.inputs.items()):
            self.write(path, content, root=other)
        # Files and metadata outside the bridge do not participate.
        self.write("src/unrelated.cpp", b"int unrelated;\n", root=other)
        key = self.key()
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.assertEqual(key, self.key(
            root=other,
            toolchain={"lld": "23.1", "cxx": "AppleClang 21", "llvm": "23.1"},
            build_options={
                "features": {"pic": True, "rtti": False},
                "flags": ["-O2", "-DNDEBUG"], "type": "Release",
            },
        ))
        source = self.root / SOURCE
        os.utime(source, (1_000_000_000, 1_000_000_000))
        self.assertEqual(key, self.key())

    def test_bridge_file_content_changes_invalidate_the_key(self):
        baseline = self.key()
        for path, content in {
            SOURCE: self.inputs[SOURCE].replace(b"return 1", b"return 2"),
            HEADER: self.inputs[HEADER] + b"int public_export();\n",
            PRIVATE_HEADER: b"int link();\n",
        }.items():
            with self.subTest(path=path):
                stat = (self.root / path).stat()
                changed = self.write(path, content)
                os.utime(changed, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertNotEqual(baseline, self.key())
                self.write(path, self.inputs[path])
                self.assertEqual(baseline, self.key())

    def test_adding_moving_or_removing_bridge_input_changes_key(self):
        baseline = self.key()
        extra = self.write("compiler/backend/llvm/bridge/link.cc", b"")
        with_extra = self.key()
        self.assertNotEqual(baseline, with_extra)
        moved = extra.rename(extra.with_suffix(".cpp"))
        self.assertNotEqual(with_extra, self.key())
        moved.unlink()
        self.assertEqual(baseline, self.key())
        (self.root / PRIVATE_HEADER).unlink()
        self.assertNotEqual(baseline, self.key())

    def test_target_toolchain_abi_and_options_invalidate_the_key(self):
        baseline = self.key()
        self.assertNotEqual(baseline, self.key(target="wasm32-unknown-wasi"))
        for tool in ("cxx", "llvm", "lld"):
            with self.subTest(tool=tool):
                changed_tools = self.configuration["toolchain"] | {tool: "next"}
                self.assertNotEqual(baseline, self.key(toolchain=changed_tools))
        for options in (
            {"type": "Debug"},
            {"flags": ["-DNDEBUG", "-O2"]},
            {"features": {"rtti": True, "pic": True}},
        ):
            with self.subTest(options=options):
                changed_options = self.configuration["build_options"] | options
                self.assertNotEqual(baseline, self.key(build_options=changed_options))
        self.write(HEADER, self.inputs[HEADER].replace(b"1\r\n", b"2\r\n"))
        self.assertNotEqual(baseline, self.key())

    def test_missing_or_ambiguous_abi_fails(self):
        header = self.root / HEADER
        header.unlink()
        with self.assertRaisesRegex(ValueError, "missing bridge ABI header"):
            self.key()
        for content in (b"// Missing version\n", self.inputs[HEADER] * 2):
            with self.subTest(content=content):
                self.write(HEADER, content)
                with self.assertRaisesRegex(ValueError, "KEEL_LLVM_BRIDGE_ABI_VERSION"):
                    self.key()

    def test_cache_key_cli_uses_supplied_configuration(self):
        result = self.run_guard(
            "cache-key", "--target", self.configuration["target"],
            "--toolchain", json.dumps(self.configuration["toolchain"]),
            "--build-options", json.dumps(self.configuration["build_options"]),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), self.key())


class LocReportTests(GuardTests):
    def test_fixed_scope_and_physical_lines(self):
        self.write(HEADER, b"#define KEEL_LLVM_BRIDGE_ABI_VERSION 1\r\n")
        self.write(SOURCE, b"// comment\r\n\r\nint emit() {\r\n    return 1;\r\n}")
        self.write("src/build/options.inc", b"int option;\n")
        self.write("include/keel/types.HPP", b"\n")
        self.write("native/alternate.C", b"int alternate;\rint another;\r")
        self.write("runtime/native/cpp_adapter.cpp", b"int adapter;\n")
        self.write("src/empty.cc", b"")
        self.write("build-unified/CMakeCache.txt", b"")

        for path in (
            "src/main.c", "runtime/native/transport.inc", "runtime/abi/include/keel/runtime/rt_core.h",
            "runtime/abi/include/kova/runtime/rt_core.h",
            "sdk/runtime/include/abi.h", "tests/probe.cpp", "benchmarks/bench.hpp",
            "build/generated.cxx", "cmake-build-debug/generated.hpp", "generated/config.h",
            "build-unified/CMakeFiles/generated.cpp",
            "third_party/lib.hpp", "vendor/lib.cpp", ".git/metadata.cpp",
        ):
            self.write(path, b"excluded\n" * 3000)

        report = GUARD.cpp_loc_report(self.root)
        self.assertEqual(report["cpp_loc"], 11)
        self.assertEqual(report["remaining_file_count"], 7)
        self.assertTrue(report["passed"])
        self.assertIn("cmake-build-*", report["exclusions"]["root_directories"])
        self.assertIn("tests", report["exclusions"]["root_directories"])
        self.assertIn("runtime/abi/include/keel/runtime", report["exclusions"]["c_header_directories"])

    def test_observability_c_headers_and_fragments_are_excluded(self):
        self.write("runtime/native/flight_recorder.h", b"int recorder;\n")
        self.write("runtime/native/flight_recorder.inc", b"int recorder;\n")
        self.write("runtime/obs/cpp_adapter.cpp", b"int adapter;\n")

        report = GUARD.cpp_loc_report(self.root)
        self.assertEqual(report["cpp_loc"], 1)
        self.assertEqual(report["remaining_file_count"], 1)

    def test_cli_reports_only_by_default(self):
        self.write(SOURCE, b"// bridge implementation\n")
        result = self.run_guard()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertIs(report["passed"], True)
        self.assertIs(report["enforced"], False)
        self.assertIsNone(report["limit"])

    def test_cli_limit_alone_does_not_enforce(self):
        self.write(SOURCE, b"// bridge implementation\n")
        result = self.run_guard("--limit", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIs(json.loads(result.stdout)["passed"], True)

    def test_cli_enforces_explicit_limit(self):
        limit = 10
        self.write(HEADER, b"// bridge ABI\n")
        for loc, exit_code in ((limit - 1, 0), (limit, 0), (limit + 1, 1)):
            with self.subTest(loc=loc):
                self.write(SOURCE, b"// bridge implementation\n" * (loc - 1))
                result = self.run_guard("--enforce", "--limit", str(limit))
                self.assertEqual(result.returncode, exit_code, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["cpp_loc"], loc)
                self.assertEqual(report["limit"], limit)
                self.assertIs(report["enforced"], True)
                self.assertEqual(report["passed"], exit_code == 0)
                self.assertEqual(report["remaining_file_count"], 2)
                self.assertIn("exclusions", report)

    def test_cli_enforce_requires_limit(self):
        result = self.run_guard("--enforce")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--enforce requires --limit", result.stderr)

    def test_missing_source_root_fails(self):
        with self.assertRaisesRegex(ValueError, "source root is not a directory"):
            GUARD.cpp_loc_report(self.root / "missing")


if __name__ == "__main__":
    unittest.main()
