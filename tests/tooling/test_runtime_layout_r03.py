"""Regression checks for the KOV-1050 runtime layout consolidation."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
LOADER = ROOT / "compiler" / "loader.kova"


class RuntimeLayoutTests(unittest.TestCase):
    def test_legacy_trees_are_gone(self):
        for relative in (
            "rt",
            "src/runtime",
            "native/llvm_bridge",
            "include/keel/runtime",
        ):
            self.assertFalse((ROOT / relative).exists(), relative)

    def test_consolidated_trees_exist(self):
        for relative in (
            "runtime/arch.kova",
            "runtime/native/rt_mem_arena.c",
            "runtime/native/keel_rt.c",
            "runtime/native/obs_windows/transport.inc",
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            "compiler/backend/llvm/bridge/llvm_bridge.h",
            "runtime/abi/include/keel/runtime/rt_types.h",
        ):
            self.assertTrue((ROOT / relative).is_file(), relative)

        self.assertTrue((ROOT / "tests/models/rt_mem.kova").is_file())

    def test_loader_prefers_runtime_and_falls_back_to_rt(self):
        source = LOADER.read_text(encoding="utf-8")
        helper = source.split("fn resolve_logical_runtime_import", 1)[1].split(
            "\n}\n", 1
        )[0]
        runtime = helper.index('host_path_join(host_path_join(source, "runtime"), logical')
        legacy = helper.index('host_path_join(host_path_join(source, "rt"), logical')
        self.assertLess(runtime, legacy)
        resolution = source.split("fn resolve_module_import", 1)[1]
        self.assertIn('let extensions = [".kova", ".bmeta"]', resolution)
        self.assertIn("resolve_logical_runtime_import(st, relative, extension)", resolution)
        bundled = source.split("fn resolve_bundled_path", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("resolve_logical_runtime_import(st, suffix", bundled)

    def test_native_build_resolves_installed_and_source_runtime_headers(self):
        source = (ROOT / "compiler/host_project_build_link.kova").read_text(
            encoding="utf-8"
        )
        lookup = source.split("fn hpb_runtime_include()", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('let header = "keel/runtime/rt_types.h"', lookup)
        installed, checkout = lookup.split("let source = host_source_root()", 1)
        self.assertIn("let installed = host_installed_root()", installed)
        self.assertIn('let include = host_path_join(installed, "include")', installed)
        self.assertIn("if hpb_is_file(host_path_join(include, header)) { return include }", installed)
        self.assertIn('let include = host_path_join(source, "runtime/abi/include")', checkout)
        source_check = checkout.index("if hpb_is_file(host_path_join(include, header)) { return include }")
        legacy_path = checkout.index('let legacy = host_path_join(source, "include")')
        self.assertLess(source_check, legacy_path)
        self.assertIn('if hpb_is_file(host_path_join(legacy, header)) { legacy } else { "" }', checkout)

    def test_build_ci_and_loc_guard_reference_new_paths(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        guard = (ROOT / "scripts" / "check_cpp_loc_guard.py").read_text(
            encoding="utf-8"
        )
        depfile = (ROOT / "cmake" / "rewrite_kova_depfile.py").read_text(
            encoding="utf-8"
        )
        harness = (ROOT / "tests" / "stage_stage1_test_harness.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("runtime/native/", cmake)
        self.assertIn("runtime/abi/include", cmake)
        self.assertIn("compiler/backend/llvm/bridge", cmake)
        self.assertIn("compiler/backend/llvm/bridge", guard)
        self.assertIn('Path("compiler")', depfile)
        self.assertIn('("std", "runtime", "x", "core")', harness)
        for stale in (
            "src/runtime/",
            "native/llvm_bridge/",
            "include/keel/runtime/rt_",
            "DESTINATION include/keel/runtime",
            "-I${CMAKE_CURRENT_SOURCE_DIR}/include\"",
        ):
            self.assertNotIn(stale, cmake)
            self.assertNotIn(stale, guard)
        for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            text = workflow.read_text(encoding="utf-8")
            for stale in (
                "src/runtime/",
                "native/llvm_bridge/",
                "include/keel/runtime/rt_",
            ):
                self.assertNotIn(stale, text, workflow.name)

    def test_active_build_helpers_and_tests_reference_new_paths(self):
        for relative in (
            "scripts/check_c_runtime_loc.py",
            "scripts/check_rt_abi_parity.py",
            "scripts/bootstrap_lock.py",
            "scripts/native_sdk_pack.py",
            "scripts/kova_dev.py",
            "tests/tooling/test_bootstrap_lock.py",
            "tests/tooling/test_ci_cache_helper.py",
            "tests/tooling/test_kova_dev.py",
            "tests/tooling/test_native_sdk_pack.py",
            "tests/test_static_toolchain_contract.py",
        ):
            text = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn("src/runtime/", text, relative)
            self.assertNotIn("native/llvm_bridge/", text, relative)
            self.assertNotIn("include/keel/runtime/rt_", text, relative)


if __name__ == "__main__":
    unittest.main()
