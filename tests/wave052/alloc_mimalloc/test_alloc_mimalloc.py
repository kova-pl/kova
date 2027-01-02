#!/usr/bin/env python3
"""Contract and CLI tests for Kova 0.5.2 pluggable mimalloc allocator + static-musl stack size."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DRIVER_CLI = REPO_ROOT / "compiler" / "driver_cli.kova"
DRIVER_LINK_ARGS = REPO_ROOT / "compiler" / "driver_link_args.kova"
DRIVER_MAIN = REPO_ROOT / "compiler" / "driver_main.kova"
LLVM_IR_LOWER = REPO_ROOT / "compiler" / "llvm_ir_lower.kova"
LLVM_LOWER_LINK = REPO_ROOT / "compiler" / "llvm_lower_link.kova"
QBUILD = REPO_ROOT / "compiler" / "kova_query_build.kova"
QBUILD_CAS = REPO_ROOT / "compiler" / "kova_query_build_cas.kova"
CMAKE_RT = REPO_ROOT / "cmake" / "KovaRuntimeTargets.cmake"
CMAKE_DAEMON = REPO_ROOT / "cmake" / "KovaDaemonTargets.cmake"
RT_STORAGE = REPO_ROOT / "runtime" / "native" / "rt_mem_storage.c"
RT_SYS = REPO_ROOT / "runtime" / "native" / "rt_mem_alloc_system.c"
RT_MI = REPO_ROOT / "runtime" / "native" / "rt_mem_alloc_mimalloc.c"
MIMALLOC_DIR = REPO_ROOT / "third_party" / "mimalloc"


def _fn_body(text: str, signature_fragment: str) -> str:
    idx = text.index(signature_fragment)
    brace = text.index("{", idx)
    depth = 0
    for pos in range(brace, len(text)):
        ch = text[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[idx : pos + 1]
    raise AssertionError(f"Unclosed block for {signature_fragment}")


class AllocatorMimallocContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.driver_cli = DRIVER_CLI.read_text(encoding="utf-8")
        cls.driver_link_args = DRIVER_LINK_ARGS.read_text(encoding="utf-8")
        cls.driver_main = DRIVER_MAIN.read_text(encoding="utf-8")
        cls.llvm_ir_lower = LLVM_IR_LOWER.read_text(encoding="utf-8")
        cls.llvm_lower_link = LLVM_LOWER_LINK.read_text(encoding="utf-8")
        cls.qbuild = QBUILD.read_text(encoding="utf-8")
        cls.qbuild_cas = QBUILD_CAS.read_text(encoding="utf-8")
        cls.cmake_rt = CMAKE_RT.read_text(encoding="utf-8")
        cls.cmake_daemon = CMAKE_DAEMON.read_text(encoding="utf-8")
        cls.rt_storage = RT_STORAGE.read_text(encoding="utf-8")
        cls.rt_sys = RT_SYS.read_text(encoding="utf-8")
        cls.rt_mi = RT_MI.read_text(encoding="utf-8")

    def test_third_party_mimalloc_hygiene(self) -> None:
        self.assertTrue((MIMALLOC_DIR / "LICENSE").is_file())
        self.assertTrue((MIMALLOC_DIR / "UPSTREAM.md").is_file())
        self.assertTrue((MIMALLOC_DIR / "src" / "static.c").is_file())
        self.assertIn("MIT License", (MIMALLOC_DIR / "LICENSE").read_text(encoding="utf-8"))
        for forbidden in ("test", "doc", "docs", "bench", "ide", "CMakeLists.txt"):
            self.assertFalse((MIMALLOC_DIR / forbidden).exists(), f"unexpected bloat: {forbidden}")
        # Never pass -DMI_MALLOC_OVERRIDE=0 because src/alloc-override.c checks #if defined().
        self.assertNotIn("DMI_MALLOC_OVERRIDE", self.cmake_rt)
        self.assertIn("-UMI_MALLOC_OVERRIDE", self.cmake_rt)
        self.assertIn("MI_OVERRIDE=0", self.cmake_rt)
        self.assertIn("MI_OSX_ZONE=0", self.cmake_rt)
        self.assertIn("MI_SECURE=0", self.cmake_rt)
        self.assertIn("MI_DEBUG=0", self.cmake_rt)
        self.assertIn("MI_PADDING=0", self.cmake_rt)
        self.assertIn("kova_rt_alloc_mimalloc", self.cmake_daemon)
        self.assertIn("mimalloc-LICENSE.txt", self.cmake_daemon)
        # Finding #5: _keel_rt_atomic_flags must be defined before kova_rt_alloc_mimalloc.
        self.assertLess(
            self.cmake_rt.index("set(_keel_rt_atomic_flags -mno-outline-atomics)"),
            self.cmake_rt.index("add_library(kova_rt_alloc_mimalloc STATIC"),
        )
        # Finding #7: MSVC Debug builds must not receive /O2 (collides with /RTC1 D8016).
        self.assertIn('"$<$<NOT:$<CONFIG:Debug>>:/O2>"', self.cmake_rt)
        # Finding #1: Release packaging scripts include archive + MIT license.
        pkg_sh = (REPO_ROOT / "scripts" / "package_release.sh").read_text(encoding="utf-8")
        pkg_ps1 = (REPO_ROOT / "scripts" / "package_release.ps1").read_text(encoding="utf-8")
        self.assertIn("alloc_mimalloc", pkg_sh)
        self.assertIn("kova_rt_alloc_mimalloc.lib", pkg_sh)
        self.assertIn("mimalloc-LICENSE.txt", pkg_sh)
        self.assertIn("kova_rt_alloc_mimalloc", pkg_ps1)
        self.assertIn("mimalloc-LICENSE.txt", pkg_ps1)
        # Finding #4: Android runtime includes rt_mem_alloc_system.c.
        android_py = (REPO_ROOT / "scripts" / "build_android_runtime.py").read_text(encoding="utf-8")
        self.assertIn('"runtime/native/rt_mem_alloc_system.c"', android_py)

    def test_pal_atomic_separation(self) -> None:
        # Storage TU must no longer define the PAL functions directly.
        self.assertNotIn("void* keel_mem_sys_pal_alloc(", self.rt_storage)
        self.assertNotIn("void keel_mem_sys_pal_free(", self.rt_storage)
        self.assertNotIn("void* keel_mem_sys_pal_realloc(", self.rt_storage)
        for sym in ("keel_mem_sys_pal_name", "keel_mem_sys_pal_alloc", "keel_mem_sys_pal_realloc", "keel_mem_sys_pal_free"):
            self.assertIn(sym, self.rt_sys)
            self.assertIn(sym, self.rt_mi)
        self.assertIn('return "system";', self.rt_sys)
        self.assertIn('return "mimalloc";', self.rt_mi)
        self.assertIn("mi_malloc_aligned", self.rt_mi)
        self.assertIn("mi_realloc_aligned", self.rt_mi)
        self.assertIn("mi_free", self.rt_mi)
        self.assertIn("runtime/native/rt_mem_alloc_system.c", self.cmake_rt)
        self.assertIn("runtime/native/rt_mem_alloc_mimalloc.c", self.cmake_rt)
        self.assertIn("third_party/mimalloc/src/static.c", self.cmake_rt)

    def test_cli_schema_validation_and_help(self) -> None:
        schema = _fn_body(self.driver_cli, "pub fn driver_option_schema()")
        self.assertIn('"--allocator"', schema)
        allowed = _fn_body(self.driver_cli, "fn driver_option_allowed(")
        self.assertIn('"--allocator"', allowed)
        mask = _fn_body(self.driver_cli, "fn driver_option_schema_cmd_mask(")
        self.assertIn('"--allocator"', mask)
        valid = _fn_body(self.driver_cli, "fn driver_valid_value(")
        self.assertIn('if name == "--allocator" { return value == "auto" || value == "system" || value == "mimalloc" }', valid)
        validate = _fn_body(self.driver_cli, "fn driver_validate_plan(")
        self.assertIn("--allocator=mimalloc cannot be combined with --sanitize=", validate)
        self.assertIn("--allocator=mimalloc is not yet supported on Android targets", validate)
        parse_tool = _fn_body(self.driver_cli, "fn driver_parse_tool(")
        self.assertIn('name == "--allocator"', parse_tool)
        self.assertIn("invalid value for --allocator (expected auto, system, or mimalloc)", parse_tool)
        parse_cli = _fn_body(self.driver_cli, "pub fn driver_parse_cli(")
        self.assertIn("invalid value for --allocator (expected auto, system, or mimalloc)", parse_cli)
        self.assertIn("--allocator=auto|system|mimalloc", self.driver_main)
        self.assertIn("--allocator=auto|system|mimalloc", self.driver_link_args)
        self.assertIn('json.field_str("allocator", allocator)', self.driver_link_args)
        self.assertIn("allocator_mode: driver_option(plan, \"--allocator\")", self.driver_link_args)

    def test_auto_resolution_fallback_and_sanitize_rejection(self) -> None:
        self.assertIn("pub allocator_mode: String", self.llvm_ir_lower)
        resolve = _fn_body(self.llvm_lower_link, "pub fn lil_resolve_allocator(")
        self.assertIn('if mode == "mimalloc"', resolve)
        self.assertIn('contains(options.target, "-linux-android")', resolve)
        self.assertIn("--allocator=mimalloc cannot be combined with --sanitize", resolve)
        self.assertIn('if mode == "system" { return Ok(("system", "")) }', resolve)
        self.assertIn("is_static_musl && !options.size_opt && !options.compact_rt", resolve)
        self.assertIn("options.sanitizer == 0 && !options.sanitize_mem", resolve)
        self.assertIn('if archive != "" { return Ok(("mimalloc", archive)) }', resolve)
        self.assertIn('return Ok(("system", ""))', resolve)
        # Finding #2: Windows searches both installed .a and build-tree .lib names.
        finder = _fn_body(self.llvm_lower_link, "pub fn lil_find_alloc_mimalloc_archive(")
        self.assertIn('let installed = "libkova_rt_alloc_mimalloc.a"', finder)
        self.assertIn('let built = if windows { "kova_rt_alloc_mimalloc.lib" } else { installed }', finder)
        self.assertIn("lil_add_dir(paths, host_path_dirname(full_rt), installed, built)", finder)
        # Finding #4: Android shared link also rejects explicit mimalloc.
        android_link = _fn_body(self.qbuild, "fn qbuild_link_android_shared(")
        self.assertIn('backend_opts.allocator_mode == "mimalloc"', android_link)

    def test_link_order_and_static_musl_stack_size(self) -> None:
        inputs = _fn_body(self.llvm_lower_link, "pub fn lil_native_inputs(")
        # On macOS debug-dylib must be disabled when mimalloc is selected.
        self.assertIn('libs.alloc == ""', inputs)
        # Finding #3: Anchor undefined keel_mem_sys_pal_alloc before libkova_rt_alloc_mimalloc.a
        # so single-pass GNU ld / merged SDK archives never shadow mimalloc.
        self.assertIn("_keel_mem_sys_pal_alloc", inputs)
        self.assertIn("/include:keel_mem_sys_pal_alloc", inputs)
        self.assertIn("if libs.alloc != \"\" { lil_append_runtime_archive(args, libs.alloc, format, shared, is_macos) }", inputs.replace("\n            lil_append_runtime_archive", " { lil_append_runtime_archive"))
        # Existing 8 MiB Static-Musl stack (>= 2 MiB) preserved and guarded against user override.
        self.assertIn("if !lil_has_stack_size_flag(options.libraries)", inputs)
        self.assertIn('"stack-size=8388608"', inputs)
        ext = _fn_body(self.llvm_lower_link, "pub fn lil_external_link_args_with_options(")
        self.assertIn('"-Wl,-z,stack-size=8388608"', ext)
        self.assertIn("!lil_has_stack_size_flag(rt_opts.libraries)", ext)
        self.assertIn('"-Wl,-u,keel_mem_sys_pal_alloc"', ext)
        self.assertIn('"-Wl,-u,_keel_mem_sys_pal_alloc"', ext)
        self.assertIn('"/INCLUDE:keel_mem_sys_pal_alloc"', ext)
        self.assertIn("if libs.alloc != \"\" {", ext)
        # Finding #6: strict stack-size flag parsing & normalization of all single-token forms.
        has_ss = _fn_body(self.llvm_lower_link, "fn lil_has_stack_size_flag(")
        self.assertIn("lil_extract_stack_size_value(arg)", has_ss)
        self.assertIn("lil_is_valid_stack_size_num(", has_ss)
        extract_ss = _fn_body(self.llvm_lower_link, "fn lil_extract_stack_size_value(")
        for prefix in ('"-Wl,-z,stack-size="', '"-Wl,-zstack-size="', '"-zstack-size="', '"-z,stack-size="'):
            self.assertIn(prefix, extract_ss)
        append_in = _fn_body(self.llvm_lower_link, "pub fn lil_append_inputs(")
        self.assertIn("else if lil_extract_stack_size_value(arg) != \"\"", append_in)
        self.assertNotIn('str_starts_with(arg, "-Wl,-z,stack-size=")', append_in)
        self.assertIn('args.push("-z")', append_in)
        self.assertIn('args.push("stack-size=" + lil_extract_stack_size_value(arg))', append_in)
        # R2: print-link-args forwards --link-lib into rt_opts.libraries so stack-size overrides suppress default.
        parse_tool = _fn_body(self.driver_cli, "fn driver_parse_tool(")
        self.assertIn('name == "--link-lib"', parse_tool)
        self.assertIn("let allow_dash = link_args && name == \"--link-lib\"", parse_tool)
        self.assertIn('if opt.name == "--link-lib" && opt.value != ""', self.driver_link_args)
        self.assertIn("libraries: libraries.into_string()", self.driver_link_args)
        self.assertIn("pub libraries: String", self.llvm_lower_link)
        self.assertIn("libraries: opts.libraries,", ext)

    def test_cache_keys_and_query_fingerprints_untouched(self) -> None:
        shard_key = _fn_body(self.qbuild_cas, "fn qbuild_shard_cache_key_ext(")
        self.assertIn(r'"\nalloc=" + cfg.allocator_mode', shard_key)
        rt_id = _fn_body(self.qbuild, "fn qbuild_resolve_runtime_identity(")
        self.assertIn('qbuild_archive_identity("alloc", libs.alloc)', rt_id)
        self.assertIn('";allocator=" + libs.allocator', rt_id)
        link_fp = _fn_body(self.qbuild, "fn qbuild_link_fingerprint(")
        self.assertIn('";alloc=" + backend_opts.allocator_mode', link_fp)
        noop = _fn_body(self.qbuild, "fn qbuild_noop_manifest_key(")
        self.assertIn('\\nalloc=" + cfg.allocator_mode', noop)
        plan = _fn_body(self.qbuild, "fn qbuild_link_runtime_plan(")
        self.assertIn('if !str_eq(libs.alloc, "") { post.push(libs.alloc) }', plan)
        # Finding #8: QbuildBackendConfig preserves libc_mode for no-op manifest archive resolution.
        all_arch = _fn_body(self.qbuild, "fn qbuild_resolve_all_link_archives(")
        self.assertIn("libc_mode: cfg.libc_mode,", all_arch)
        self.assertIn("libc_mode: String", self.qbuild)
        self.assertIn("libc_mode: libc_mode,", self.qbuild)
        diff = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", "--name-only", "HEAD", "--", "compiler/query_fingerprints.kova"],
            text=True,
        ).strip()
        self.assertEqual(diff, "", "compiler/query_fingerprints.kova must not be modified")


if __name__ == "__main__":
    unittest.main()
