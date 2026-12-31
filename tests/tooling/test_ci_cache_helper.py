"""Unit coverage for scripts/ci_cache_helper.py."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_cache_helper as helper


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        text=True, capture_output=True, check=True,
    )


class RepositoryFixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Cache Test")
        git(self.root, "config", "user.email", "cache@example.invalid")
        self.write("compiler/compiler.kova", "package compiler\n")
        self.write(helper.STAGE1_ENTRY, "package compiler\nimport compiler\nimport std.bytes\n")
        self.write(helper.HARNESS_INPUTS[1], "package harness\nimport kova_s1\n")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "int bridge = 1;\n")
        self.write("runtime/native/runtime.c", "int runtime = 1;\n")
        self.write("runtime/abi/include/kova/runtime/rt.h", "#define RT 1\n")
        self.write("bootstrap.lock", json.dumps(self.lock_document()))
        self.write("CMakeLists.txt", self.cmake_document())
        self.write("CMakePresets.json", "{}\n")
        self.write(
            "toolchain-sdk.lock.json",
            json.dumps({
                "schema_version": 1,
                "tag": "llvm-23.1.6-sdk-v3",
                "llvm_version": "23.1.6",
                "targets": {},
            }),
        )
        git(self.root, "add", ".")
        git(self.root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture")

    def write(self, relative: str, contents: str | bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, str):
            contents = contents.encode()
        path.write_bytes(contents)
        return path

    @staticmethod
    def lock_document(**changes) -> dict:
        document = {
            "schema_version": 1,
            "stage0_version": "v0.4.3",
            "channel": "stable",
            "native_abi_version": 1,
            "artifacts": {
                target: {
                    "url": f"https://example.invalid/kova-{target}.tar.gz",
                    "sha256": str(index) * 64,
                }
                for index, target in enumerate(helper.bootstrap_lock.TARGETS)
            },
        }
        document.update(changes)
        return document

    @staticmethod
    def cmake_document() -> str:
        return """\
cmake_minimum_required(VERSION 3.20)
if(KEEL_PREBUILT_LLVM_BRIDGE)
    project(kova VERSION 0.2.0 LANGUAGES C)
else()
    project(kova VERSION 0.2.0 LANGUAGES C CXX)
endif()
set(_keel_bridge_libs bridge)
if(KEEL_PREBUILT_LLVM_BRIDGE)
    if(NOT EXISTS "${KEEL_PREBUILT_LLVM_BRIDGE}")
        message(FATAL_ERROR "missing bridge")
    endif()
    add_library(kova_llvm_bridge STATIC IMPORTED)
else()
    add_executable(kova_llvm_bridge_worker compiler/backend/llvm/bridge/llvm_bridge.cpp)
endif()
set(_keel_bridge_libs ${_keel_bridge_libs})
"""

    def keys(self, *arguments: str) -> dict:
        with redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()) as error:
            code = helper.main([
                "--root", str(self.root),
                "keys", "--os", "macos", "--arch", "aarch64",
                "--json", *arguments,
            ])
        self.assertEqual(code, 0, error.getvalue())
        return json.loads(output.getvalue())

    def make_sdk(self, *, marker: str = "1" * 64, metadata: dict | None = None) -> Path:
        sdk = self.root / "sdk"
        sdk.mkdir(parents=True, exist_ok=True)
        document = {
            "schema_version": 2,
            "tag": "llvm-23.1.6-sdk-v3",
            "target": "macos-arm64",
            "llvm_version": "23.1.6",
        }
        if metadata:
            document.update(metadata)
        self.write("sdk/sdk-metadata.json", json.dumps(document))
        self.write("sdk/.kova-sdk-sha256", marker + "\n")
        return sdk

    def native_keys(
        self, *arguments: str, environment: dict[str, str] | None = None,
    ) -> dict:
        isolated = {"PATH": os.environ.get("PATH", "")}
        isolated.update(environment or {})
        with patch.dict(os.environ, isolated, clear=True), \
                redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()) as error:
            code = helper.main([
                "--root", str(self.root),
                "native-keys", "--os", "macos", "--arch", "aarch64",
                "--build-type", "Release", "--json", *arguments,
            ])
        self.assertEqual(code, 0, error.getvalue())
        return json.loads(output.getvalue())


class KeysTests(RepositoryFixture):
    def test_unsupported_stage0_sdk_is_reported_as_a_cache_error(self):
        keys = helper.compute_keys(self.root, "macos", "x86_64", "Release")
        with self.assertRaisesRegex(helper.CacheError, "no Stage-0 SDK for macos-x86_64"):
            helper.stage1_keys(self.root, keys, "llvm-23")

    def test_promoting_bootstrap_lock_invalidates_stage1_cache_keys(self):
        keys = helper.compute_keys(self.root, "macos", "aarch64", "Release")
        identity = {"compatibility": "fixture"}

        def stage1_keys():
            return helper.stage1_keys(
                self.root, keys, "llvm-23", executable_identity=identity,
            )

        baseline = stage1_keys()
        self.assertEqual(baseline["stage0_version"], "0.4.3")
        promoted = self.lock_document(stage0_version="v0.4.5-nightly.20261209")
        promoted["artifacts"]["macos-arm64"]["sha256"] = "f" * 64
        self.write("bootstrap.lock", json.dumps(promoted))
        changed = stage1_keys()
        self.assertEqual(changed["stage0_version"], "0.4.5-nightly.20261209")
        for key in ("stage1_exe_action_key", "stage1_objects_action_key"):
            self.assertNotEqual(baseline[key], changed[key])

    def test_stage1_object_keys_track_codegen_inputs_without_the_linker_inputs(self):
        options = ("--stage1-toolchain", "llvm-23")
        self.write("std/bytes.kova", "package std.bytes\n")
        baseline = self.keys(*options)
        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        self.write("std/README.md", "documentation\n")
        self.write("tests/unrelated.kova", "package test\n")
        runtime = self.keys(*options)
        self.assertNotEqual(baseline["runtime_action_key"], runtime["runtime_action_key"])
        for key in ("stage1_objects_action_key", "stage1_harness_action_key", "stage1_cas_action_key"):
            self.assertEqual(baseline[key], runtime[key])

        self.write(helper.HARNESS_INPUTS[0], "# New harness staging code\n")
        harness = self.keys(*options)
        self.assertEqual(baseline["stage1_objects_action_key"], harness["stage1_objects_action_key"])
        self.assertNotEqual(baseline["stage1_harness_action_key"], harness["stage1_harness_action_key"])

        for source in ("std/bytes.kova", "compiler/compiler.kova"):
            with self.subTest(source=source):
                self.write(source, "package changed\n")
                changed = self.keys(*options)
                self.assertNotEqual(harness["stage1_objects_action_key"], changed["stage1_objects_action_key"])
                self.assertEqual(harness["stage1_cas_restore_prefix"], changed["stage1_cas_restore_prefix"])
                harness = changed

        for arguments in (("--stage1-toolchain", "llvm-24"),
                          (*options, "--os", "linux", "--arch", "x86_64")):
            changed = self.keys(*arguments)
            self.assertNotEqual(harness["stage1_objects_action_key"], changed["stage1_objects_action_key"])
            self.assertNotEqual(harness["stage1_cas_restore_prefix"], changed["stage1_cas_restore_prefix"])

        lock = self.lock_document()
        lock["artifacts"]["macos-arm64"]["sha256"] = "f" * 64
        self.write("bootstrap.lock", json.dumps(lock))
        changed = self.keys(*options)
        self.assertNotEqual(harness["stage0_digest"], changed["stage0_digest"])
        self.assertNotEqual(harness["stage1_objects_action_key"], changed["stage1_objects_action_key"])

    def test_stage1_keys_follow_transitive_imports_and_shadowing(self):
        options = ("--stage1-toolchain", "llvm-23")
        self.write("compiler/compiler.kova", """\
package compiler
/* An outer comment /* import std.http.wire */ import std.sql.engine */
lazy import std . bytes . { Bytes as Buffer }
""")
        self.write("std/bytes.kova", "package std.bytes\nimport std.buffer\n")
        self.write("std/buffer.kova", "package std.buffer\n")
        self.write("std/sql/engine.kova", "package std.sql.engine\n")
        self.write("std/http/wire.kova", "package std.http.wire\n")
        baseline = self.keys(*options)
        for source in ("std/sql/engine.kova", "std/http/wire.kova", "compiler/unused.kova"):
            self.write(source, "package changed\n")
            changed = self.keys(*options)
            for key in ("stage1_objects_action_key", "stage1_harness_action_key", "stage1_cas_action_key"):
                self.assertEqual(baseline[key], changed[key], source)

        self.write("std/buffer.kova", "package std.buffer\n// transitive edit\n")
        changed = self.keys(*options)
        self.assertNotEqual(baseline["stage1_objects_action_key"], changed["stage1_objects_action_key"])
        self.write("std/bytes/bytes.kova", (self.root / "std/bytes.kova").read_bytes())
        shadowed = self.keys(*options)
        self.assertNotEqual(changed["stage1_objects_action_key"], shadowed["stage1_objects_action_key"])
        self.assertNotEqual(changed["stage1_harness_action_key"], shadowed["stage1_harness_action_key"])
        (self.root / "std/bytes/bytes.kova").unlink()
        self.assertEqual(changed, self.keys(*options))

    def test_harness_keys_follow_fixture_overlay_and_its_imports(self):
        options = ("--stage1-toolchain", "llvm-23")
        self.write(helper.HARNESS_INPUTS[1], "package harness\nimport cgu_codegen_probe\n")
        self.write(helper.HARNESS_INPUTS[-1], "package probe\nimport std.harness_only\n")
        self.write("std/harness_only.kova", "package std.harness_only\n")
        baseline = self.keys(*options)
        self.write("std/harness_only.kova", "package std.harness_only\n// harness edit\n")
        changed = self.keys(*options)
        self.assertEqual(baseline["stage1_objects_action_key"], changed["stage1_objects_action_key"])
        self.assertNotEqual(baseline["stage1_harness_action_key"], changed["stage1_harness_action_key"])

    def test_pinned_bootstrap_and_current_compiler_both_guard_relative_imports(self):
        options = ("--stage1-toolchain", "llvm-23")
        self.write(helper.STAGE1_ENTRY, "package compiler\nimport stage1.compiler\n")
        baseline = self.keys(*options)
        # The current loader resolves the qualified module from the source
        # root first. The pinned loader searches relative to the importer.
        shadow = self.write("compiler/stage1/compiler.kova", (self.root / "compiler/compiler.kova").read_bytes())
        shadowed = self.keys(*options)
        self.assertNotEqual(baseline["stage1_objects_action_key"], shadowed["stage1_objects_action_key"])
        shadow.unlink()
        self.assertEqual(baseline, self.keys(*options))

    def test_runtime_core_key_tracks_sources_producer_and_target(self):
        options = ("--stage1-toolchain", "llvm-23")
        self.write("runtime/c_abi_exports.kova", "package rt\n")
        baseline = self.keys(*options)
        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        self.assertEqual(baseline["runtime_core_action_key"], self.keys(*options)["runtime_core_action_key"])

        platform = self.write("runtime/mem/gc_pal.c", "int platform_memory;\n")
        with_platform = self.keys(*options)
        self.assertNotEqual(baseline["runtime_action_key"], with_platform["runtime_action_key"])
        self.assertEqual(baseline["runtime_core_action_key"], with_platform["runtime_core_action_key"])
        platform.unlink()

        added = self.write("runtime/sync/c_abi_exports.kova", "package rt.sync\n")
        with_source = self.keys(*options)
        self.assertNotEqual(baseline["runtime_core_action_key"], with_source["runtime_core_action_key"])
        self.assertEqual(baseline["stage1_objects_action_key"], with_source["stage1_objects_action_key"])
        self.write("runtime/sync/c_abi_exports.kova", "package rt.sync\n// edit\n")
        self.assertNotEqual(with_source["runtime_core_action_key"], self.keys(*options)["runtime_core_action_key"])
        added.unlink()
        self.assertEqual(baseline["runtime_core_action_key"], self.keys(*options)["runtime_core_action_key"])
        for arguments in (("--stage1-toolchain", "llvm-24"), (*options, "--build-type", "Debug"),
                          (*options, "--os", "linux", "--arch", "x86_64")):
            self.assertNotEqual(baseline["runtime_core_action_key"], self.keys(*arguments)["runtime_core_action_key"])
        self.write("compiler/compiler.kova", "package compiler\n// producer edit\n")
        self.assertNotEqual(baseline["runtime_core_action_key"], self.keys(*options)["runtime_core_action_key"])

    def test_json_keys_are_deterministic_and_scope_isolated(self):
        baseline = self.keys()
        self.assertEqual(baseline, self.keys())
        for key in (
            "compiler_cache_key",
            "runtime_cache_key",
            "native_bridge_key",
        ):
            self.assertRegex(baseline[key], r"^[0-9a-f]{64}$")

        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        changed = self.keys()
        self.assertNotEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])
        self.assertEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertEqual(baseline["native_bridge_key"], changed["native_bridge_key"])

        self.write("runtime/native/runtime.c", "int runtime = 1;\n")
        self.write("compiler/compiler.kova", "package compiler\n// changed\n")
        changed = self.keys()
        self.assertNotEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])
        self.assertEqual(baseline["native_bridge_key"], changed["native_bridge_key"])

        self.write("compiler/compiler.kova", "package compiler\n")
        self.write("bootstrap.lock", json.dumps(self.lock_document(native_abi_version=2)))
        changed = self.keys()
        self.assertNotEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertNotEqual(baseline["native_bridge_key"], changed["native_bridge_key"])
        self.assertEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])

        self.write("bootstrap.lock", json.dumps(self.lock_document()))
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "int bridge = 2;\n")
        changed = self.keys()
        self.assertNotEqual(baseline["native_bridge_key"], changed["native_bridge_key"])
        self.assertNotEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])

    def test_cmake_bridge_section_is_the_lock_fallback(self):
        (self.root / "bootstrap.lock").unlink()
        baseline = self.keys()
        self.write(
            "CMakeLists.txt",
            self.cmake_document().replace(
                "add_executable(kova_llvm_bridge_worker",
                "add_executable(kova_llvm_bridge_worker_v2",
            ),
        )
        changed = self.keys()
        self.assertNotEqual(baseline["native_bridge_key"], changed["native_bridge_key"])
        self.assertEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])

    def test_action_key_shapes_and_platform_suffix(self):
        keys = self.keys()
        self.assertEqual(
            keys["compiler_action_key"],
            "kova-compiler-v1-macos-aarch64-Release-"
            + keys["compiler_cache_key"][:24],
        )
        self.assertEqual(
            keys["runtime_action_key"],
            "kova-runtime-v2-macos-aarch64-Release-"
            + keys["runtime_cache_key"][:24],
        )
        self.assertEqual(
            keys["bridge_action_key"],
            "kova-bridge-v1-macos-aarch64-Release-"
            + keys["native_bridge_key"][:24],
        )
        self.assertEqual(
            keys["cas_action_key"],
            "kova-cas-v2-macos-aarch64-Release-"
            + keys["compiler_cache_key"][:16]
            + "-"
            + keys["runtime_cache_key"][:16]
            + "-"
            + keys["native_bridge_key"][:16],
        )
        self.assertEqual(keys["cas_restore_prefix"], "kova-cas-v2-macos-aarch64-Release-")

        linux = self.keys("--os", "linux", "--arch", "x86_64", "--build-type", "Debug")
        self.assertIn("kova-compiler-v1-linux-x86_64-Debug-", linux["compiler_action_key"])
        self.assertEqual(linux["cas_restore_prefix"], "kova-cas-v2-linux-x86_64-Debug-")

    def test_keys_linkage_changes_only_exact_native_keys(self):
        static = self.keys("--stage1-toolchain", "llvm-23", "--linkage", "static")
        default = self.keys("--stage1-toolchain", "llvm-23", "--linkage", "default")
        self.assertEqual(static["compiler_cache_key"], default["compiler_cache_key"])
        self.assertEqual(static["stage1_objects_action_key"], default["stage1_objects_action_key"])
        self.assertNotEqual(static["bridge_action_key"], default["bridge_action_key"])
        self.assertNotEqual(static["runtime_action_key"], default["runtime_action_key"])

    def test_github_output_appends_when_environment_is_set(self):
        destination = self.root / "github-output"
        destination.write_text("prior=value\n")
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(destination)}), \
                redirect_stdout(io.StringIO()) as output:
            code = helper.main([
                "--root", str(self.root),
                "keys", "--os", "macos", "--arch", "aarch64", "--github-output",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "")
        lines = destination.read_text().splitlines()
        self.assertEqual(lines[0], "prior=value")
        self.assertIn("compiler_action_key=" + self.keys()["compiler_action_key"], lines)

    def test_github_output_falls_back_to_stdout(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITHUB_OUTPUT", None)
            with redirect_stdout(io.StringIO()) as output:
                code = helper.main([
                    "--root", str(self.root),
                    "keys", "--os", "windows", "--arch", "x86_64", "--github-output",
                ])
        self.assertEqual(code, 0)
        self.assertIn("compiler_action_key=", output.getvalue())


class NativeKeysTests(RepositoryFixture):
    HOST_CLANG_SHA256 = "a" * 64

    def environment(self, **changes: str) -> dict[str, str]:
        environment = {
            "HOST_CLANG_SHA256": self.HOST_CLANG_SHA256,
            "HOST_CLANG_VERSION": "23.1.6",
            "MACOSX_SDK_VERSION": "14.0",
        }
        environment.update(changes)
        return environment

    def test_macos_native_keys_track_host_identity_for_all_cpp_cache_layers(self):
        sdk = self.make_sdk()
        arguments = ("--llvm-root", str(sdk), "--linkage", "shared-bridge")
        environment = self.environment(
            CXX="clang++", CMAKE_OSX_DEPLOYMENT_TARGET="14.0",
        )
        baseline = self.native_keys(*arguments, environment=environment)
        identity = helper.native_host_identity("macos", environment)
        for field in (
            "cxx_version", "host_clang_sha256", "host_clang_version",
            "macos_sdk_version", "macos_deployment_target",
        ):
            with self.subTest(field=field):
                self.assertTrue(identity[field], field)

        mutations = (
            {"HOST_CLANG_SHA256": "b" * 64},
            {"HOST_CLANG_VERSION": "23.1.7"},
            {"MACOSX_SDK_VERSION": "26.0"},
            {"CMAKE_OSX_DEPLOYMENT_TARGET": "15.0"},
            {"CXX": "/usr/bin/clang++"},
        )
        for changes in mutations:
            with self.subTest(changes=changes):
                changed = self.native_keys(
                    *arguments, environment={**environment, **changes},
                )
                for key in (
                    "object_action_key", "bridge_shared_action_key",
                    "stage1_exe_action_key",
                ):
                    self.assertNotEqual(baseline[key], changed[key], key)

    def test_stage1_executable_key_tracks_the_compiler_and_host_link_closure(self):
        sdk = self.make_sdk()
        self.write(helper.STAGE1_ENTRY, "import compiler\nimport std.bytes\nimport rt.mem.arena\n")
        self.write("std/bytes.kova", "package std.bytes\n")
        self.write("runtime/mem/arena.kova", "package rt.mem.arena\n")
        self.write("runtime/mem/island.kova", "package rt.mem.island\nimport rt.mem.foreign_borrows\n")
        self.write(
            "runtime/mem/arena_core.kova",
            "package rt.mem.arena_core\nimport rt.mem.arena_pool\nimport rt.mem.arena_observation\n",
        )
        for module in ("arena_pool", "arena_observation", "system_allocator", "perf_counters"):
            self.write(f"runtime/mem/{module}.kova", f"package rt.mem.{module}\n")
        self.write("runtime/fs/c_abi_exports.kova", "package rt.fs.c_abi_exports\nimport rt.fs.walk\n")
        self.write("runtime/fs/walk.kova", "package rt.fs.walk\n")
        self.write("runtime/debug/c_abi_exports.kova", "package rt.debug.c_abi_exports\nimport rt.debug.packet\n")
        self.write("runtime/debug/packet.kova", "package rt.debug.packet\n")

        def key(*args, **changes):
            return self.native_keys(
                "--llvm-root", str(sdk), "--linkage", "shared-bridge", *args,
                environment=self.environment(**changes),
            )["stage1_exe_action_key"]

        baseline = key()
        self.assertRegex(baseline, "^kova-stage1-v1-macos-aarch64-Release-[0-9a-f]{64}$")
        for path in (
            "tests/runtime/test.c", "compiler/tests/fixture.kova", "std/user_only.kova",
            "runtime/mem/user_only.kova", "docs/guide.md", "scripts/unrelated.py",
        ):
            with self.subTest(path=path):
                self.write(path, "// unrelated edit\n")
                self.assertEqual(key(), baseline)
        for path in (
            "compiler/compiler.kova", "compiler/asset.txt", "std/bytes.kova",
            "runtime/mem/arena.kova", "runtime/native/runtime.c", "runtime/mem/gc_pal.c",
            "runtime/mem/foreign_borrows.kova", "runtime/mem/arena_core.kova",
            "runtime/mem/arena_pool.kova", "runtime/mem/arena_observation.kova",
            "runtime/mem/system_allocator.kova", "runtime/mem/perf_counters.kova",
            "runtime/core/domain.kova", "bootstrap/seed_core_compat.c", "bootstrap/seed_sim_stubs.c",
            "bootstrap/seed_mem_stubs.c", "bootstrap/seed_io_stubs.c", "bootstrap/seed_fs_cache_stubs.c",
            "runtime/fs/walk.kova", "runtime/host/cache_c_abi_exports.kova",
            "bootstrap/seed_debug_os_stubs.c",
            "runtime/debug/packet.kova", "runtime/os/c_abi_exports.kova", "runtime/host/os_c_abi_exports.kova",
            "runtime/arch/native.S", "runtime/abi/include/kova/runtime/rt.h",
            "compiler/backend/llvm/bridge/llvm_bridge.cpp", "bootstrap/boot_from_bc.c",
            "scripts/gen_backend_rsp.py", "cmake/host.cmake",
        ):
            with self.subTest(path=path):
                source = self.root / path
                self.write(path, (source.read_text() if source.exists() else "") + "\n// closure edit\n")
                changed = key()
                self.assertNotEqual(changed, baseline)
                baseline = changed
        for args, changes in (
            (("--linkage", "static"), {}),
            (("--build-type", "Debug"), {}),
            ((), {"CMAKE_OSX_DEPLOYMENT_TARGET": "13.0"}),
            ((), {"CMAKE_MSVC_RUNTIME_LIBRARY": "MultiThreaded"}),
            ((), {"CFLAGS": "-g"}),
        ):
            with self.subTest(args=args, changes=changes):
                self.assertNotEqual(key(*args, **changes), baseline)
        self.make_sdk(marker="2" * 64)
        self.assertNotEqual(key(), baseline)

    def test_stage1_executable_key_uses_the_selected_bootstrap(self):
        sdk = self.make_sdk()
        self.write("bootstrap/stage1_seed.bc", b"seed")

        def key(bootstrap):
            return self.native_keys(
                "--llvm-root", str(sdk), "--stage1-bootstrap", bootstrap,
                environment=self.environment(),
            )["stage1_exe_action_key"]

        stage0 = key("stage0")
        seed = key("seed")
        self.assertNotEqual(stage0, seed)
        both = self.native_keys(
            "--llvm-root", str(sdk), "--stage1-seed-fallback", environment=self.environment(),
        )
        self.assertEqual(both["stage1_exe_action_key"], stage0)
        self.assertEqual(both["stage1_seed_exe_action_key"], seed)
        self.write("bootstrap/stage1_seed.bc", b"new seed")
        self.assertNotEqual(key("seed"), seed)
        self.assertEqual(key("stage0"), stage0)
        (self.root / "bootstrap/stage1_seed.bc").unlink()
        self.write("bootstrap/SEED_MANIFEST.txt", "bitcode_sha256=" + "a" * 64 + "\n")
        manifest_seed = key("seed")
        self.write("bootstrap/SEED_MANIFEST.txt", "bitcode_sha256=" + "b" * 64 + "\n")
        self.assertNotEqual(key("seed"), manifest_seed)
        lock = self.lock_document()
        lock["artifacts"]["macos-arm64"]["sha256"] = "f" * 64
        self.write("bootstrap.lock", json.dumps(lock))
        self.assertNotEqual(key("stage0"), stage0)

    def test_stage0_preparation_invalidates_stage1_objects_and_executable(self):
        sdk = self.make_sdk()
        args = ("--llvm-root", str(sdk), "--linkage", "static")
        environment = self.environment()
        baseline = self.native_keys(*args, environment=environment)
        for path in ("cmake/prepare_stage0_std.py", "cmake/stage0_std.zip", "bootstrap/stage0_atomic.kova"):
            with self.subTest(path=path):
                self.write(path, "stage0 source preparation changed\n")
                changed = self.native_keys(*args, environment=environment)
                for key in ("stage1_objects_action_key", "stage1_exe_action_key"):
                    self.assertNotEqual(changed[key], baseline[key])
                baseline = changed

    def test_shared_bridge_key_tracks_bridge_and_link_configuration(self):
        sdk = self.make_sdk()
        args = ("--llvm-root", str(sdk), "--linkage", "shared-bridge")
        environment = self.environment(CMAKE_OSX_DEPLOYMENT_TARGET="13.0")

        def key():
            return self.native_keys(*args, environment=environment)["bridge_shared_action_key"]

        baseline = key()
        self.assertRegex(baseline, "^kova-bridge-shared-v1-macos-aarch64-Release-[0-9a-f]{64}$")
        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        self.assertEqual(key(), baseline)
        for path in (
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            "compiler/backend/llvm/bridge/llvm_bridge.h",
            "runtime/native/hotpatch_reloc_core.h",
            "cmake/KovaSharedLlvmBridge.cmake",
            "cmake/kova_llvm_bridge.def",
            "cmake/kova_llvm_bridge.exports",
            "cmake/kova_llvm_bridge.map",
        ):
            with self.subTest(path=path):
                self.write(path, "new bridge input\n")
                changed = key()
                self.assertNotEqual(changed, baseline)
                baseline = changed
        environment["CMAKE_OSX_DEPLOYMENT_TARGET"] = "14.0"
        self.assertNotEqual(key(), baseline)
        baseline = key()
        environment["CMAKE_MSVC_RUNTIME_LIBRARY"] = "MultiThreaded"
        self.assertNotEqual(key(), baseline)

    def test_keel_edits_leave_both_object_keys_identical(self):
        sdk = self.make_sdk()
        arguments = ("--llvm-root", str(sdk), "--linkage", "static")
        environment = self.environment(KOVA_MUSL_SYSROOT="/sdk/sysroot")
        baseline = self.native_keys(*arguments, environment=environment)
        self.write("compiler/compiler.kova", "package compiler\n// changed\n")
        self.write("compiler/another_module.kova", "package another\n")
        changed = self.native_keys(*arguments, environment=environment)
        for key in (
            "object_restore_prefix",
            "object_action_key",
            "native_compat_digest",
            "native_source_digest",
            "native_inputs",
            "stage1_toolchain",
        ):
            self.assertEqual(baseline[key], changed[key], key)
        self.assertNotEqual(
            baseline["stage1_objects_action_key"],
            changed["stage1_objects_action_key"],
        )

    def test_native_edits_change_action_key_but_not_restore_prefix(self):
        sdk = self.make_sdk()
        arguments = ("--llvm-root", str(sdk), "--linkage", "static")
        environment = self.environment()
        baseline = self.native_keys(*arguments, environment=environment)
        previous = baseline
        for relative in (
            "runtime/native/rt_carrier.c",
            "runtime/abi/include/kova/runtime/cache_fixture.h",
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            "bootstrap/boot_from_bc.c",
            "tests/rt_c99/test_rt_carrier_sched.c",
            "tests/test_llvm_bridge_abi.c",
        ):
            with self.subTest(relative=relative):
                self.write(relative, f"/* {relative} changed */\n")
                changed = self.native_keys(*arguments, environment=environment)
                self.assertEqual(
                    baseline["object_restore_prefix"],
                    changed["object_restore_prefix"],
                )
                self.assertEqual(
                    baseline["native_compat_digest"],
                    changed["native_compat_digest"],
                )
                self.assertNotEqual(
                    previous["object_action_key"], changed["object_action_key"]
                )
                self.assertNotEqual(
                    previous["native_source_digest"], changed["native_source_digest"]
                )
                previous = changed

    def test_compatibility_inputs_change_restore_prefix(self):
        sdk = self.make_sdk()
        arguments = ("--llvm-root", str(sdk), "--linkage", "static")
        environment = self.environment(KOVA_MUSL_SYSROOT="/sdk/sysroot")
        baseline = self.native_keys(*arguments, environment=environment)

        default_linkage = self.native_keys(
            "--llvm-root", str(sdk), "--linkage", "default",
            environment=environment,
        )
        self.assertNotEqual(
            baseline["object_restore_prefix"],
            default_linkage["object_restore_prefix"],
        )

        compiler_changed = self.native_keys(
            *arguments, environment=self.environment(
                KOVA_MUSL_SYSROOT="/sdk/sysroot", HOST_CLANG_SHA256="b" * 64,
            ),
        )
        self.assertNotEqual(
            baseline["object_restore_prefix"],
            compiler_changed["object_restore_prefix"],
        )

        musl_changed = self.native_keys(
            *arguments, environment=self.environment(
                KOVA_MUSL_SYSROOT="/different/sysroot",
            ),
        )
        self.assertNotEqual(
            baseline["object_restore_prefix"],
            musl_changed["object_restore_prefix"],
        )
        no_musl = self.native_keys(*arguments, environment=self.environment())
        self.assertNotEqual(
            baseline["object_restore_prefix"],
            no_musl["object_restore_prefix"],
        )

        previous = no_musl
        self.make_sdk(metadata={"revision": "metadata-change"})
        metadata_changed = self.native_keys(*arguments, environment=self.environment())
        self.assertNotEqual(
            previous["object_restore_prefix"],
            metadata_changed["object_restore_prefix"],
        )
        previous = metadata_changed

        self.make_sdk(marker="2" * 64, metadata={"revision": "metadata-change"})
        marker_changed = self.native_keys(*arguments, environment=self.environment())
        self.assertNotEqual(
            previous["object_restore_prefix"],
            marker_changed["object_restore_prefix"],
        )
        previous = marker_changed

        self.write(
            "toolchain-sdk.lock.json",
            json.dumps({
                "schema_version": 1,
                "tag": "llvm-23.1.7-sdk-v2",
                "llvm_version": "23.1.7",
                "targets": {},
            }),
        )
        lock_changed = self.native_keys(*arguments, environment=self.environment())
        self.assertNotEqual(
            previous["object_restore_prefix"],
            lock_changed["object_restore_prefix"],
        )
        previous = lock_changed

        self.write("CMakeLists.txt", self.cmake_document() + "# cache config\n")
        config_changed = self.native_keys(*arguments, environment=self.environment())
        self.assertNotEqual(
            previous["object_restore_prefix"],
            config_changed["object_restore_prefix"],
        )
        self.assertNotEqual(
            previous["object_action_key"], config_changed["object_action_key"]
        )

    def test_exact_keys_include_native_inputs_and_linkage(self):
        sdk = self.make_sdk()
        environment = self.environment()
        static = self.native_keys(
            "--llvm-root", str(sdk), "--linkage", "static",
            environment=environment,
        )
        default = self.native_keys(
            "--llvm-root", str(sdk), "--linkage", "default",
            environment=environment,
        )
        for keys in (static, default):
            self.assertRegex(keys["native_inputs"], r"^[0-9a-f]{64}$")
            self.assertRegex(keys["stage1_toolchain"], r"^[0-9a-f]{64}$")
            self.assertEqual(keys["native_inputs"], keys["native_compat_digest"])
            self.assertEqual(keys["stage1_toolchain"], keys["native_compat_digest"])
            self.assertTrue(
                keys["bridge_action_key"].endswith("-" + keys["native_inputs"])
            )
            self.assertTrue(
                keys["runtime_action_key"].endswith("-" + keys["native_inputs"])
            )
        self.assertNotEqual(static["stage1_toolchain"], default["stage1_toolchain"])
        self.assertNotEqual(static["native_inputs"], default["native_inputs"])
        self.assertNotEqual(static["bridge_action_key"], default["bridge_action_key"])
        self.assertNotEqual(static["runtime_action_key"], default["runtime_action_key"])

        self.write("runtime/native/rt_carrier.c", "int carrier = 2;\n")
        after_native_edit = self.native_keys(
            "--llvm-root", str(sdk), "--linkage", "static",
            environment=environment,
        )
        self.assertEqual(static["stage1_toolchain"], after_native_edit["stage1_toolchain"])
        self.assertEqual(static["native_inputs"], after_native_edit["native_inputs"])
        self.assertEqual(
            static["bridge_action_key"], after_native_edit["bridge_action_key"]
        )
        self.assertNotEqual(
            static["runtime_action_key"], after_native_edit["runtime_action_key"]
        )

    def test_explain_is_deterministic_and_names_cache_fields(self):
        sdk = self.make_sdk()
        environment = {"PATH": os.environ.get("PATH", ""), **self.environment()}
        command = [
            "--root", str(self.root),
            "native-keys", "--os", "macos", "--arch", "aarch64",
            "--build-type", "Release", "--linkage", "static",
            "--llvm-root", str(sdk), "--explain",
        ]

        def run() -> str:
            with patch.dict(os.environ, environment, clear=True), \
                    redirect_stdout(io.StringIO()) as output, \
                    redirect_stderr(io.StringIO()) as error:
                code = helper.main(command)
            self.assertEqual(code, 0, error.getvalue())
            return output.getvalue()

        baseline = run()
        self.assertEqual(baseline, run())
        for field in (
            "mode=static",
            "object_restore_prefix=",
            "object_action_key=",
            "bridge=",
            "runtime=",
            "native_compat_digest=",
            "native_source_digest=",
            "stage1_toolchain=",
            "native_inputs=",
        ):
            self.assertIn(field, baseline)
        self.assertNotIn(str(self.root), baseline)

    def test_missing_sdk_metadata_fails_fast(self):
        sdk = self.make_sdk()
        (sdk / "sdk-metadata.json").unlink()
        environment = {"PATH": os.environ.get("PATH", ""), **self.environment()}
        with patch.dict(os.environ, environment, clear=True), \
                redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()) as error:
            code = helper.main([
                "--root", str(self.root),
                "native-keys", "--os", "macos", "--arch", "aarch64",
                "--llvm-root", str(sdk), "--linkage", "static",
            ])
        self.assertNotEqual(code, 0)
        self.assertIn("missing SDK metadata", error.getvalue())

    def test_missing_sdk_marker_or_lockfile_fails_fast(self):
        sdk = self.make_sdk()
        environment = {"PATH": os.environ.get("PATH", ""), **self.environment()}
        for relative in ("sdk/.kova-sdk-sha256", "toolchain-sdk.lock.json"):
            with self.subTest(relative=relative):
                path = self.root / relative
                original = path.read_bytes()
                path.unlink()
                with patch.dict(os.environ, environment, clear=True), \
                        redirect_stdout(io.StringIO()), \
                        redirect_stderr(io.StringIO()) as error:
                    code = helper.main([
                        "--root", str(self.root),
                        "native-keys", "--os", "macos", "--arch", "aarch64",
                        "--llvm-root", str(sdk), "--linkage", "static",
                    ])
                self.assertNotEqual(code, 0)
                self.assertIn("missing", error.getvalue())
                path.write_bytes(original)

    def test_missing_sdk_marker_uses_environment_digest(self):
        sdk = self.make_sdk()
        marker = sdk / ".kova-sdk-sha256"
        marker.unlink()
        digest = "2" * 64
        result = helper.native_sdk_identity(
            self.root, sdk, {"KOVA_SDK_SHA256": digest}, None
        )
        self.assertEqual(result["marker"], digest)

    def test_missing_sdk_marker_uses_matching_lockfile_digest(self):
        sdk = self.make_sdk()
        (sdk / ".kova-sdk-sha256").unlink()
        document = json.loads((self.root / "toolchain-sdk.lock.json").read_text())
        document["targets"] = {"macos-arm64": {"sha256": "3" * 64}}
        self.write("toolchain-sdk.lock.json", json.dumps(document))
        result = helper.native_sdk_identity(self.root, sdk, {}, None)
        self.assertEqual(result["marker"], "3" * 64)


class CacheStatsTests(unittest.TestCase):
    @staticmethod
    def archive_member(name: bytes, payload: bytes) -> bytes:
        header_name = name[:16].ljust(16, b" ")
        header = (header_name + b"0           " + b"0     " + b"0     " +
                  b"100644  " + f"{len(payload):<10}".encode() + b"`\n")
        return header + payload + (b"\n" if len(payload) & 1 else b"")

    @classmethod
    def archive(cls, members: list[tuple[bytes, bytes]]) -> bytes:
        return b"!<arch>\n" + b"".join(cls.archive_member(name, payload) for name, payload in members)

    @classmethod
    def bsd_member(cls, name: bytes, payload: bytes) -> bytes:
        return cls.archive_member(b"#1/" + str(len(name)).encode(), name + payload)

    def test_strip_nested_archives_handles_bsd_and_gnu_members(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = (
                (self.archive([
                    (b"__.SYMDEF", b"stale-symbols"),
                    (b"#1/5", b"first" + b"object-one"),
                    (b"#1/6", b"nested" + b"!<arch>\ninner"),
                ]), b"object-one"),
                (self.archive([
                    (b"/", b"stale-symbols"),
                    (b"//", b"long-name/\n"),
                    (b"/0", b"object-two"),
                    (b"/1", b"!<arch>\ninner"),
                ]), b"object-two"),
            )
            for archive, object_payload in cases:
                path = root / f"archive-{len(list(root.iterdir()))}.a"
                path.write_bytes(archive)
                self.assertTrue(helper._strip_nested_archives(path))
                rewritten = path.read_bytes()
                self.assertNotIn(b"!<arch>\ninner", rewritten)
                self.assertIn(object_payload, rewritten)
                self.assertNotIn(b"__.SYMDEF", rewritten)
                self.assertNotIn(b"/SYM64/", rewritten)
                self.assertNotIn(b"stale-symbols", rewritten)

            untouched = root / "untouched.a"
            original = self.archive([(b"/", b"index"), (b"/0", b"object")])
            untouched.write_bytes(original)
            self.assertFalse(helper._strip_nested_archives(untouched))
            self.assertEqual(untouched.read_bytes(), original)

    def test_prelink_hit_reports_link_time_and_leaves_the_command_unchanged(self):
        command = [
            sys.executable, str(ROOT / "scripts/ci_cache_helper.py"), "cache-stats",
            "--action", "link", "--artifact", "kova", "--prelink-hit", "--",
            sys.executable, "-c", "print('linked')",
        ]
        env = {**os.environ, "KOVA_CACHE_STATS": "1", "KEEL_CACHE_DIR": "",
               "KEEL_GLOBAL_CACHE_DIR": "isolated cache"}
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
        output, summary = result.stdout.splitlines()
        self.assertEqual(output, "linked")
        self.assertTrue(summary.startswith("KOVA_CACHE_STATS "))
        stats = json.loads(summary.partition(" ")[2])
        self.assertEqual(stats["cache_root"], "isolated cache")
        self.assertEqual(stats["producer"], sys.executable)
        self.assertTrue(stats["prelink_hit"])
        self.assertEqual(stats["cgu_reused"], 0)
        self.assertGreater(stats["link_ms"], 0)
        result = subprocess.run(command, env={**env, "KOVA_CACHE_STATS": "0"},
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "linked\n")


class ArtifactFixture(RepositoryFixture):
    def setUp(self) -> None:
        super().setUp()
        self.build = self.root / "build"
        self.cache = self.root / "cache"
        self.destination = self.root / "restored"
        self.key = "kova-test-key"

    def artifact(self, relative: str, contents: bytes, *, executable: bool = False) -> Path:
        path = self.build / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        os.chmod(path, 0o755 if executable else 0o644)
        return path

    def backend(self, *, windows: bool = False) -> Path:
        quote = '"' if windows else ""
        separator = "\\" if windows else "/"
        lines = [
            f"{quote}{self.build}{separator}libkova_rt.a{quote}",
            "-lm",
            f"{quote}{self.build}{separator}libkova_crypto_rt.a{quote}",
        ]
        return self.artifact("keel_backend_libs.rsp", "\n".join(lines).encode())

    def make_layer(self, layer: str, os_name: str) -> None:
        suffix = ".exe" if os_name == "windows" else ""
        windows = os_name == "windows"
        if layer == "compiler":
            self.artifact(f"stage1-bin/kova{suffix}", b"compiler", executable=True)
            self.artifact(f"kova-obsd{suffix}", b"obsd", executable=True)
            self.backend()
        elif layer == "bridge":
            library = "kova_llvm_bridge.lib" if windows else "libkova_llvm_bridge.a"
            self.artifact(library, b"bridge")
            self.backend()
        elif layer == "runtime":
            for base in helper.RUNTIME_BASES:
                name = f"{base}.lib" if windows else f"lib{base}.a"
                self.artifact(name, base.encode())
            self.artifact("libkova_rt_core_wasm32.a", b"wasm32")
            self.artifact("libkova_rt_wasip2.a", b"wasip2")
        else:
            self.fail(f"unknown layer {layer}")

    def stage_restore(self, layer: str, os_name: str) -> dict:
        manifest = helper.stage_layer(layer, self.build, self.cache, self.key, os_name)
        self.assertEqual(manifest["key"], self.key)
        return helper.restore_layer(
            layer, self.cache, self.destination, self.key, self.root / "new-build",
            windows=os_name == "windows",
        )


class RoundTripTests(ArtifactFixture):
    def test_shared_bridge_bundles_round_trip(self):
        platforms = (
            ("macos", "libkova_llvm_bridge.dylib", None),
            ("linux", "libkova_llvm_bridge.so", None),
            ("windows", "kova_llvm_bridge.dll", "kova_llvm_bridge.lib"),
        )
        for os_name, library, implib in platforms:
            with self.subTest(os_name=os_name):
                self.artifact(library, b"shared bridge")
                expected = {"bridge_lib": (self.destination / library).as_posix()}
                if implib:
                    self.artifact(implib, b"import library")
                    expected["bridge_implib"] = (self.destination / implib).as_posix()
                self.assertEqual(self.stage_restore("bridge-shared", os_name), expected)
                self.assertEqual((self.destination / library).read_bytes(), b"shared bridge")
                if implib:
                    self.assertEqual((self.destination / implib).read_bytes(), b"import library")

    def test_runtime_core_archive_and_inputs_round_trip(self):
        # CMake uses the .a name on Windows as well as on POSIX.
        archive, inputs = helper.RUNTIME_CORE_FILES
        self.artifact(archive, b"!<arch>\n")
        self.artifact(inputs, b"target/build\nproducer\n")
        outputs = self.stage_restore("runtime-core", "windows")
        self.assertEqual(outputs, {"runtime_core_dir": self.destination.as_posix()})
        for name in helper.RUNTIME_CORE_FILES:
            self.assertEqual((self.destination / name).read_bytes(), (self.build / name).read_bytes())
        with self.assertRaisesRegex(helper.CacheError, "key does not match"):
            helper.verify_cache(self.cache, "new-producer", "runtime-core")
        (self.cache / inputs).unlink()
        with self.assertRaisesRegex(helper.CacheError, "missing or not regular"):
            helper.verify_cache(self.cache, self.key, "runtime-core")

    def test_stage1_object_layers_restore_into_one_directory(self):
        for layer, paths in helper.STAGE1_OBJECTS.items():
            with self.subTest(layer=layer):
                self.cache = self.root / layer
                for relative in paths:
                    self.artifact(relative, relative.encode())
                result = self.stage_restore(layer, "windows")
                self.assertEqual(result, {"stage1_objects_dir": self.destination.as_posix()})
                for relative in paths:
                    self.assertEqual((self.destination / Path(relative).name).read_bytes(), relative.encode())
        self.assertCountEqual((path.name for path in self.destination.iterdir()),
                              ("kova.o", "kova-stage2.a", "stage1-tests.a"))

    def test_posix_layers_round_trip(self):
        for layer in ("bridge", "runtime", "compiler"):
            with self.subTest(layer=layer):
                shutil.rmtree(self.build, ignore_errors=True)
                shutil.rmtree(self.cache, ignore_errors=True)
                shutil.rmtree(self.destination, ignore_errors=True)
                (self.build / "stage1-bin").mkdir(parents=True)
                self.make_layer(layer, "linux")
                outputs = self.stage_restore(layer, "linux")
                if layer == "bridge":
                    self.assertEqual(
                        Path(outputs["bridge_lib"]), self.destination / "libkova_llvm_bridge.a"
                    )
                elif layer == "runtime":
                    self.assertEqual(Path(outputs["runtime_dir"]), self.destination)
                    self.assertEqual(os.stat(self.destination / "libkova_rt.a").st_mode & 0o111, 0)
                else:
                    self.assertEqual(
                        Path(outputs["stage1_compiler"]),
                        self.destination / "stage1-bin/kova",
                    )
                    self.assertEqual(
                        Path(outputs["obsd_bin"]), self.destination / "kova-obsd"
                    )
                    self.assertEqual(
                        os.stat(self.destination / "stage1-bin/kova").st_mode & 0o111,
                        0o111,
                    )

    def test_windows_layers_round_trip(self):
        for layer in ("bridge", "runtime", "compiler"):
            with self.subTest(layer=layer):
                shutil.rmtree(self.build, ignore_errors=True)
                shutil.rmtree(self.cache, ignore_errors=True)
                shutil.rmtree(self.destination, ignore_errors=True)
                (self.build / "stage1-bin").mkdir(parents=True)
                self.make_layer(layer, "windows")
                outputs = self.stage_restore(layer, "windows")
                if layer == "bridge":
                    self.assertEqual(
                        Path(outputs["bridge_lib"]),
                        self.destination / "kova_llvm_bridge.lib",
                    )
                elif layer == "compiler":
                    self.assertTrue(Path(outputs["stage1_compiler"]).name.endswith(".exe"))
                    self.assertTrue(Path(outputs["obsd_bin"]).name.endswith(".exe"))
                    manifest = json.loads(
                        (self.cache / "cache-manifest.json").read_text()
                    )
                    self.assertTrue(
                        all(item["executable"] for item in manifest["files"] if item["path"] != "keel_backend_libs.rsp")
                    )
                if layer == "runtime":
                    self.assertTrue(
                        (self.destination / "kova_rt_sys.lib").is_file()
                    )

    def test_stage_infers_windows_layout_without_os(self):
        (self.build / "stage1-bin").mkdir(parents=True)
        self.make_layer("compiler", "windows")
        manifest = helper.stage_layer(
            "compiler", self.build, self.cache, self.key, None
        )
        self.assertEqual(
            {item["path"] for item in manifest["files"]},
            {"stage1-bin/kova.exe", "kova-obsd.exe", "keel_backend_libs.rsp"},
        )

    def test_backend_rsp_is_relocatable_across_build_dirs(self):
        (self.build / "stage1-bin").mkdir(parents=True)
        self.make_layer("bridge", "linux")
        helper.stage_layer("bridge", self.build, self.cache, self.key, "linux")
        cached = (self.cache / "keel_backend_libs.rsp").read_text()
        self.assertNotIn(str(self.build), cached)
        self.assertIn(helper.BUILD_DIR_TOKEN, cached)

        helper.restore_layer(
            "bridge", self.cache, self.destination, self.key, self.root / "other build"
        )
        restored = (self.destination / "keel_backend_libs.rsp").read_text()
        self.assertIn(f"{self.root / 'other build'}/libkova_rt.a", restored)
        self.assertNotIn(helper.BUILD_DIR_TOKEN, restored)

    def test_windows_rsp_tokenization_preserves_quoting(self):
        self.make_layer("bridge", "windows")
        helper.stage_layer("bridge", self.build, self.cache, self.key, "windows")
        cached = (self.cache / "keel_backend_libs.rsp").read_text()
        self.assertNotIn(str(self.build), cached)
        self.assertIn(helper.BUILD_DIR_TOKEN, cached)
        helper.restore_layer(
            "bridge", self.cache, self.destination, self.key, Path(r"C:\work\build"),
            windows=True,
        )
        restored = (self.destination / "keel_backend_libs.rsp").read_text()
        self.assertIn(r"C:\work\build\libkova_rt.a", restored)

    def test_windows_unquoted_backslash_paths_are_preserved(self):
        rsp = self.build / "keel_backend_libs.rsp"
        rsp.parent.mkdir(parents=True, exist_ok=True)
        rsp.write_text(
            f"C:\\build\\libkova_rt.a\n"
            f'"{self.build}\\libkova_crypto_rt.a"\n',
            encoding="utf-8",
        )
        self.artifact("kova_llvm_bridge.lib", b"bridge")
        helper.stage_layer("bridge", self.build, self.cache, self.key, "windows")
        self.assertIn(
            helper.BUILD_DIR_TOKEN,
            (self.cache / "keel_backend_libs.rsp").read_text(),
        )


class Stage1ExecutableTests(ArtifactFixture):
    def setUp(self):
        super().setUp()
        probe = patch.object(helper.subprocess, "run")
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        self.probe.side_effect = lambda args, **kwargs: subprocess.CompletedProcess(
            args, 0 if args[1] == "--version" else 69, stdout=b"kova 0.4.5",
        )

    def stage(self, os_name, bridge_key):
        compiler, *sidecars = helper.stage1_exe_files(os_name, bridge_key)
        self.artifact(f"stage1-bin/{compiler}", b"compiler", executable=True)
        for sidecar in sidecars:
            self.artifact(sidecar, sidecar.encode())
        self.artifact("libkova_rt.a", b"runtime")
        self.artifact("libkova_rt_core.a", b"runtime core")
        self.artifact("std/io.kova", b"stdlib")
        return helper.stage_layer(
            "stage1-exe", self.build, self.cache, self.key, os_name, bridge_key=bridge_key,
        )

    def restore(self, os_name="macos", bridge_key="bridge-key"):
        return helper.restore_layer(
            "stage1-exe", self.cache, self.destination, self.key, None,
            os_name=os_name, bridge_key=bridge_key,
        )

    def test_bundle_inventory_digests_and_probes_in_each_mode(self):
        for os_name in helper.OS_VALUES:
            for bridge_key in ("", "bridge-key"):
                with self.subTest(os=os_name, bridge=bridge_key):
                    shutil.rmtree(self.destination, ignore_errors=True)
                    self.probe.reset_mock()
                    manifest = self.stage(os_name, bridge_key)
                    restored = self.restore(os_name, bridge_key)
                    compiler, *sidecars = helper.stage1_exe_files(os_name, bridge_key)
                    self.assertEqual(manifest["schema"], helper.MANIFEST_SCHEMA)
                    self.assertEqual(manifest["key"], self.key)
                    self.assertEqual(manifest["bridge_key"], bridge_key)
                    self.assertEqual({p.name for p in self.cache.iterdir()}, {
                        helper.MANIFEST_NAME, compiler, *sidecars,
                    })
                    self.assertEqual({p.name for p in self.destination.iterdir()}, {compiler, *sidecars})
                    self.assertEqual(Path(restored["stage1_compiler"]), self.destination / compiler)
                    if sidecars:
                        self.assertEqual(Path(restored["bridge_lib"]), self.destination / sidecars[0])
                        self.assertEqual(Path(restored["stage1_bridge_dir"]), self.destination)
                        if len(sidecars) == 2:
                            self.assertEqual(Path(restored["bridge_implib"]), self.destination / sidecars[1])
                    for record in manifest["files"]:
                        self.assertEqual(record["sha256"], helper.sha256_file(self.destination / record["path"]))
                    self.assertEqual(self.probe.call_count, 4)
                    for offset, directory in enumerate((self.cache, self.destination)):
                        version, worker = self.probe.call_args_list[offset * 2:offset * 2 + 2]
                        for call in (version, worker):
                            self.assertEqual(call.kwargs["cwd"], directory)
                            self.assertEqual(call.kwargs["timeout"], 15)
                        self.assertEqual(version.args[0][1:], ["--version"])
                        self.assertEqual(worker.args[0][1:], ["__internal_llvm_worker", "missing-worker-request"])

    def test_restore_fails_closed_on_mismatch_corruption_and_missing_sidecars(self):
        manifest = self.stage("macos", "bridge-key")
        manifest_path = self.cache / helper.MANIFEST_NAME
        for field in ("schema", "key", "bridge_key"):
            with self.subTest(field=field):
                helper.atomic_json(manifest_path, {**manifest, field: "wrong"})
                with self.assertRaises(helper.CacheError):
                    self.restore()
        helper.atomic_json(manifest_path, manifest)
        for name in ("kova", "libkova_llvm_bridge.dylib"):
            with self.subTest(file=name):
                path = self.cache / name
                contents = path.read_bytes()
                path.write_bytes(b"x" * len(contents))
                with self.assertRaisesRegex(helper.CacheError, "SHA-256"):
                    self.restore()
                path.write_bytes(contents)
        (self.cache / "libkova_rt.a").touch()
        with self.assertRaisesRegex(helper.CacheError, "inventory"):
            self.restore()
        (self.cache / "libkova_rt.a").unlink()
        (self.cache / "libkova_llvm_bridge.dylib").unlink()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(helper.main([
                "restore", "--layer", "stage1-exe", "--os", "macos",
                "--bridge-key", "bridge-key", "--key", self.key,
                "--cache-dir", str(self.cache), "--dest-dir", str(self.destination),
            ]), 0)
        self.assertIn("hit=false", output.getvalue())
        self.assertNotIn("stage1_compiler=", output.getvalue())
        self.assertFalse(self.destination.exists())

    def test_failed_probe_prevents_staging_and_restoring(self):
        self.probe.side_effect = subprocess.TimeoutExpired(["kova"], 15)
        with self.assertRaisesRegex(helper.CacheError, "TimeoutExpired"):
            self.stage("macos", "bridge-key")
        self.assertFalse((self.cache / helper.MANIFEST_NAME).exists())
        self.probe.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=b"kova 0.4.5"),
            subprocess.CompletedProcess([], 69),
            subprocess.CompletedProcess([], 0, stdout=b"kova 0.4.5"),
            subprocess.CompletedProcess([], 1),
        ]
        self.stage("macos", "bridge-key")
        with self.assertRaisesRegex(helper.CacheError, "exit 1, expected 69"):
            self.restore()


class VerificationTests(ArtifactFixture):
    def test_incomplete_windows_shared_bridge_bundle_is_rejected(self):
        self.artifact("kova_llvm_bridge.dll", b"shared bridge")
        with self.assertRaisesRegex(helper.CacheError, "kova_llvm_bridge.lib"):
            helper.stage_layer("bridge-shared", self.build, self.cache, self.key, "windows")
        self.artifact("kova_llvm_bridge.lib", b"import library")
        manifest = helper.stage_layer("bridge-shared", self.build, self.cache, self.key, "windows")
        manifest["files"].pop()
        helper.atomic_json(self.cache / helper.MANIFEST_NAME, manifest)
        with self.assertRaisesRegex(helper.CacheError, "complete shared bridge bundle"):
            helper.restore_layer("bridge-shared", self.cache, self.destination, self.key, None)
        self.assertFalse(self.destination.exists())

    def test_tampered_file_is_a_clean_miss(self):
        self.make_layer("bridge", "linux")
        helper.stage_layer("bridge", self.build, self.cache, self.key, "linux")
        (self.cache / "libkova_llvm_bridge.a").write_bytes(b"tampered")
        with redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()):
            code = helper.main([
                "--root", str(self.root),
                "restore", "--layer", "bridge",
                "--cache-dir", str(self.cache),
                "--dest-dir", str(self.destination),
                "--key", self.key,
                "--build-dir", str(self.build),
            ])
        self.assertEqual(code, 0)
        self.assertIn("hit=false", output.getvalue())
        self.assertFalse((self.destination / "libkova_llvm_bridge.a").exists())

    def test_missing_file_and_missing_manifest_are_clean_misses(self):
        self.make_layer("runtime", "linux")
        helper.stage_layer("runtime", self.build, self.cache, self.key, "linux")
        for action in ("missing-file", "missing-manifest"):
            with self.subTest(action=action):
                shutil.rmtree(self.destination, ignore_errors=True)
                if action == "missing-file":
                    (self.cache / "libkova_rt_compact.a").unlink()
                else:
                    (self.cache / "cache-manifest.json").unlink()
                result = subprocess.run(
                    [
                        sys.executable, "-B", str(ROOT / "scripts/ci_cache_helper.py"),
                        "--root", str(self.root),
                        "restore", "--layer", "runtime",
                        "--cache-dir", str(self.cache),
                        "--dest-dir", str(self.destination),
                        "--key", self.key,
                    ],
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("hit=false", result.stdout)
                self.assertIn("::notice::CI cache miss", result.stdout)

    def test_key_mismatch_and_layer_mismatch_are_clean_misses(self):
        self.make_layer("compiler", "linux")
        helper.stage_layer("compiler", self.build, self.cache, self.key, "linux")
        with self.assertRaisesRegex(helper.CacheError, "key does not match"):
            helper.restore_layer(
                "compiler", self.cache, self.destination, "other-key", self.build
            )
        with self.assertRaisesRegex(helper.CacheError, "layer"):
            helper.restore_layer(
                "bridge", self.cache, self.destination, self.key, self.build
            )

    def test_manifest_rejects_path_traversal(self):
        manifest = {
            "schema": helper.MANIFEST_SCHEMA,
            "layer": "bridge",
            "key": self.key,
            "files": [{
                "path": "../escape",
                "size": 1,
                "executable": False,
                "sha256": hashlib.sha256(b"x").hexdigest(),
            }],
        }
        self.cache.mkdir()
        (self.cache / "cache-manifest.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(helper.CacheError, "unsafe cache manifest path"):
            helper.restore_layer("bridge", self.cache, self.destination, self.key, None)


class PruneTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cas = self.root / "cas"
        self.cas.mkdir()

    def add(self, name: str, size: int, mtime: int) -> Path:
        path = self.cas / name
        path.write_bytes(b"x" * size)
        os.utime(path, ns=(mtime, mtime))
        return path

    def test_lru_eviction_down_to_budget(self):
        oldest = self.add("oldest", 1024 * 1024, 1)
        middle = self.add("middle", 2 * 1024 * 1024, 2)
        newest = self.add("newest", 1024 * 1024, 3)
        result = helper.prune_cas(self.cas, 2)
        self.assertEqual(result["removed_files"], 2)
        self.assertEqual(result["removed_bytes"], 3 * 1024 * 1024)
        self.assertEqual(result["remaining_bytes"], 1024 * 1024)
        self.assertFalse(oldest.exists())
        self.assertFalse(middle.exists())
        self.assertTrue(newest.exists())

        result = helper.prune_cas(self.cas, 1)
        self.assertEqual(result["removed_files"], 0)
        self.assertFalse(middle.exists())
        self.assertTrue(newest.exists())
        self.assertLessEqual(result["remaining_bytes"], 1024 * 1024)

    def test_under_budget_and_missing_directory_are_noops(self):
        path = self.add("small", 100, 1)
        self.assertEqual(helper.prune_cas(self.cas, 1)["removed_files"], 0)
        self.assertTrue(path.exists())
        missing = self.root / "missing"
        result = helper.prune_cas(missing, 1)
        self.assertEqual(result, {"removed_files": 0, "removed_bytes": 0, "remaining_bytes": 0})

    def test_access_time_wins_when_it_is_newer(self):
        read = self.add("read", 1024 * 1024, 1)
        untouched = self.add("untouched", 1024 * 1024, 2)
        os.utime(read, ns=(10_000_000_000, 1))
        helper.prune_cas(self.cas, 1)
        self.assertTrue(read.exists())
        self.assertFalse(untouched.exists())

    def test_cli_prune_with_max_mb(self):
        self.add("one", 1024 * 1024, 1)
        self.add("two", 1024 * 1024, 2)
        with redirect_stdout(io.StringIO()) as output:
            code = helper.main([
                "prune-cas", "--cas-dir", str(self.cas), "--max-mb", "1",
            ])
        self.assertEqual(code, 0)
        self.assertIn("removed_files", output.getvalue())
        self.assertEqual(sum(path.stat().st_size for path in self.cas.iterdir()), 1024 * 1024)


class GhcrCacheTests(unittest.TestCase):
    def test_oci_tag_is_safe_and_bounded(self):
        tag = helper.sanitize_oci_tag("Key With/Unsafe:Characters" + "x" * 200)
        self.assertLessEqual(len(tag), 128)
        self.assertRegex(tag, r"^[a-z0-9._-]+$")
        self.assertEqual(tag, helper.sanitize_oci_tag("Key With/Unsafe:Characters" + "x" * 200))

    def test_restore_without_oras_is_a_clean_miss(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(helper.shutil, "which", return_value=None):
            output = Path(temp) / "github-output"
            code = helper.main([
                "ghcr-restore", "--tag", "key", "--target-dir", str(Path(temp) / "dest"),
                "--github-output", str(output),
            ])
            self.assertEqual(code, 0)
            self.assertEqual(output.read_text(), "hit=false\nhit_kind=miss\n")

    def test_save_without_oras_is_strict_only_when_requested(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(helper.shutil, "which", return_value=None):
            arguments = [
                "ghcr-save", "--tag", "key", "--source-dir", temp,
            ]
            self.assertEqual(helper.main(arguments), 0)
            with self.assertRaises(helper.CacheError):
                helper.main([*arguments, "--strict"])

    def test_save_pushes_archive_from_its_parent_with_a_relative_name(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "nested" / "cache.tar.zst"
            archive.parent.mkdir()
            archive.write_bytes(b"archive")
            calls = []

            def run_oras(arguments, *, cwd=None):
                calls.append((arguments, cwd))
                return subprocess.CompletedProcess(
                    ["oras", *arguments], 0, "Digest: sha256:" + "a" * 64, "",
                )

            with patch.object(helper.shutil, "which", return_value="oras"), \
                    patch.object(helper, "_run_oras", side_effect=run_oras), \
                    patch.dict(os.environ, {"GITHUB_REPOSITORY": "example/project"}), \
                    redirect_stdout(io.StringIO()) as output:
                code = helper.main([
                    "ghcr-save", "--tag", "key", "--source-dir", temp,
                    "--archive", str(archive),
                ])

            self.assertEqual(code, 0)
            self.assertEqual(len(calls), 1)
            arguments, cwd = calls[0]
            self.assertEqual(cwd, archive.parent)
            self.assertEqual(arguments[0], "push")
            self.assertIn(
                "org.opencontainers.image.source=https://github.com/example/project",
                arguments,
            )
            self.assertIn(
                "org.opencontainers.image.description=Kova CI build cache", arguments,
            )
            self.assertEqual(arguments[-2], "ghcr.io/kova-pl/kova-ci-cache:key")
            self.assertEqual(arguments[-1], f"cache.tar.zst:{helper.GHCR_MEDIA_TYPE}")
            self.assertFalse(Path(arguments[-1].split(":", 1)[0]).is_absolute())
            self.assertIn(
                "ghcr_push reference=ghcr.io/kova-pl/kova-ci-cache:key "
                "digest=sha256:" + "a" * 64,
                output.getvalue(),
            )

    def test_save_tags_a_rolling_alias_without_uploading_twice(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "cache.tar.zst"
            archive.write_bytes(b"archive")
            calls = []

            def run_oras(arguments, *, cwd=None):
                calls.append(arguments)
                if arguments[0] == "push":
                    return subprocess.CompletedProcess(["oras", *arguments], 0, "Digest: sha256:" + "b" * 64, "")
                return subprocess.CompletedProcess(["oras", *arguments], 0, "", "")

            with patch.object(helper.shutil, "which", return_value="oras"), \
                    patch.object(helper, "_run_oras", side_effect=run_oras):
                code = helper.main([
                    "ghcr-save", "--tag", "exact", "--alias-tag", "rolling",
                    "--source-dir", temp, "--archive", str(archive),
                ])

            self.assertEqual(code, 0)
            self.assertEqual([call[0] for call in calls], ["push", "tag"])
            self.assertEqual(calls[1][-2:], [
                "ghcr.io/kova-pl/kova-ci-cache:exact",
                "ghcr.io/kova-pl/kova-ci-cache:rolling",
            ])

    def test_restore_reports_fallback_hit_kind(self):
        with tempfile.TemporaryDirectory() as temp:
            download_dir = Path(temp) / "download"
            download_dir.mkdir()
            archive = download_dir / "cache.tar.zst"
            archive.write_bytes(b"archive")
            output = Path(temp) / "github-output"
            pulls = []

            class TemporaryDownload:
                def __enter__(self):
                    return str(download_dir)

                def __exit__(self, exc_type, exc_value, traceback):
                    return False

            def run_oras(arguments, *, cwd=None):
                pulls.append(arguments)
                if len(pulls) == 1:
                    return subprocess.CompletedProcess(["oras", *arguments], 1, "", "missing")
                return subprocess.CompletedProcess(["oras", *arguments], 0, "", "")

            with patch.object(helper.shutil, "which", return_value="oras"), \
                    patch.object(helper.tempfile, "TemporaryDirectory", return_value=TemporaryDownload()), \
                    patch.object(helper, "_run_oras", side_effect=run_oras), \
                    patch.object(helper, "_extract_tar_zst"):
                code = helper.main([
                    "ghcr-restore", "--tag", "exact", "--fallback-tag", "rolling",
                    "--target-dir", str(Path(temp) / "dest"), "--github-output", str(output),
                ])

            self.assertEqual(code, 0)
            self.assertEqual([call[1] for call in pulls], [
                "ghcr.io/kova-pl/kova-ci-cache:exact", "ghcr.io/kova-pl/kova-ci-cache:rolling",
            ])
            self.assertEqual(output.read_text(), "hit=true\nhit_kind=fallback\n")

    def test_restore_pulls_archive_into_temporary_directory_before_extracting(self):
        with tempfile.TemporaryDirectory() as temp:
            download_dir = Path(temp) / "download"
            download_dir.mkdir()
            archive = download_dir / "cache.tar.zst"
            archive.write_bytes(b"archive")
            destination = Path(temp) / "dest"
            pulls = []

            class TemporaryDownload:
                def __enter__(self):
                    return str(download_dir)

                def __exit__(self, exc_type, exc_value, traceback):
                    return False

            def run_oras(arguments, *, cwd=None):
                pulls.append((arguments, cwd))
                return subprocess.CompletedProcess(["oras", *arguments], 0, "", "")

            with patch.object(helper.shutil, "which", return_value="oras"), \
                    patch.object(helper.tempfile, "TemporaryDirectory", return_value=TemporaryDownload()), \
                    patch.object(helper, "_run_oras", side_effect=run_oras), \
                    patch.object(helper, "_extract_tar_zst") as extract:
                code = helper.main([
                    "ghcr-restore", "--tag", "key", "--target-dir", str(destination),
                ])

            self.assertEqual(code, 0)
            self.assertEqual(pulls, [([
                "pull", "ghcr.io/kova-pl/kova-ci-cache:key", "-o", str(download_dir),
            ], None)])
            extract.assert_called_once_with(archive, destination, restore_prefix=None)

    def test_restore_preserve_existing_merges_only_missing_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            download_dir = root / "download"
            download_dir.mkdir()
            archive = download_dir / "cache.tar.zst"
            archive.write_bytes(b"archive")
            destination = root / "dest"
            (destination / "nested").mkdir(parents=True)
            (destination / "nested" / "existing.txt").write_text("newer", encoding="utf-8")

            class TemporaryDownload:
                def __init__(self, path):
                    self.path = path

                def __enter__(self):
                    self.path.mkdir(parents=True, exist_ok=True)
                    return str(self.path)

                def __exit__(self, exc_type, exc_value, traceback):
                    return False

            def run_oras(arguments, *, cwd=None):
                return subprocess.CompletedProcess(["oras", *arguments], 0, "", "")

            def extract(_archive, restored, *, restore_prefix):
                (restored / "nested").mkdir()
                (restored / "nested" / "existing.txt").write_text("older", encoding="utf-8")
                (restored / "nested" / "new.txt").write_text("seed", encoding="utf-8")

            with patch.object(helper.shutil, "which", return_value="oras"), \
                    patch.object(
                        helper.tempfile, "TemporaryDirectory",
                        side_effect=[TemporaryDownload(download_dir), TemporaryDownload(root / "merge")],
                    ), \
                    patch.object(helper, "_run_oras", side_effect=run_oras), \
                    patch.object(helper, "_extract_tar_zst", side_effect=extract):
                code = helper.main([
                    "ghcr-restore", "--tag", "key", "--target-dir", str(destination),
                    "--preserve-existing",
                ])

            self.assertEqual(code, 0)
            self.assertEqual((destination / "nested" / "existing.txt").read_text(), "newer")
            self.assertEqual((destination / "nested" / "new.txt").read_text(), "seed")

    def test_merge_missing_removes_partial_destination_after_copy_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            (source / "payload.bin").write_bytes(b"complete")

            def partially_copy(_source, target):
                target.write_bytes(b"partial")
                raise OSError("copy failed")

            with patch.object(helper.shutil, "copy2", side_effect=partially_copy):
                with self.assertRaisesRegex(OSError, "copy failed"):
                    helper._merge_missing(source, destination)

            self.assertFalse((destination / "payload.bin").exists())
            self.assertEqual(list(destination.glob("payload.bin.tmp.*")), [])

    def test_archive_directory_round_trips_with_tar_zstd(self):
        if shutil.which("tar") is None or shutil.which("zstd") is None:
            self.skipTest("tar and zstd are required for archive interoperability")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            (source / "nested").mkdir(parents=True)
            (source / "nested" / "payload.txt").write_text("payload\n", encoding="utf-8")
            archive = root / "cache.tar.zst"
            destination = root / "destination"

            helper._archive_directory(source, archive)
            helper._extract_tar_zst(archive, destination, restore_prefix=None)

            self.assertEqual(
                (destination / "nested" / "payload.txt").read_text(encoding="utf-8"),
                "payload\n",
            )


if __name__ == "__main__":
    unittest.main()
