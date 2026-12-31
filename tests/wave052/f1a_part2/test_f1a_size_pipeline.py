#!/usr/bin/env python3
"""Unit and contract tests for Dogfood F1A Part 2 (binary size optimization pipeline)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DRIVER_CLI = REPO_ROOT / "compiler" / "driver_cli.kova"
DRIVER_LINK_ARGS = REPO_ROOT / "compiler" / "driver_link_args.kova"
DRIVER_MAIN = REPO_ROOT / "compiler" / "driver_main.kova"
LLVM_IR_LOWER = REPO_ROOT / "compiler" / "llvm_ir_lower.kova"
LLVM_LOWER_CGU = REPO_ROOT / "compiler" / "llvm_lower_cgu.kova"
LLVM_LOWER_LINK = REPO_ROOT / "compiler" / "llvm_lower_link.kova"
QBUILD = REPO_ROOT / "compiler" / "kova_query_build.kova"
QBUILD_CAS = REPO_ROOT / "compiler" / "kova_query_build_cas.kova"
LLVM_BRIDGE_CPP = REPO_ROOT / "compiler" / "backend" / "llvm" / "bridge" / "llvm_bridge.cpp"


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


class DogfoodF1APart2ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.driver_cli = DRIVER_CLI.read_text(encoding="utf-8")
        cls.driver_link_args = DRIVER_LINK_ARGS.read_text(encoding="utf-8")
        cls.driver_main = DRIVER_MAIN.read_text(encoding="utf-8")
        cls.llvm_ir_lower = LLVM_IR_LOWER.read_text(encoding="utf-8")
        cls.llvm_lower_cgu = LLVM_LOWER_CGU.read_text(encoding="utf-8")
        cls.llvm_lower_link = LLVM_LOWER_LINK.read_text(encoding="utf-8")
        cls.qbuild = QBUILD.read_text(encoding="utf-8")
        cls.qbuild_cas = QBUILD_CAS.read_text(encoding="utf-8")
        cls.bridge_cpp = LLVM_BRIDGE_CPP.read_text(encoding="utf-8")

    def test_cli_schema_and_validation(self) -> None:
        schema = _fn_body(self.driver_cli, "pub fn driver_option_schema()")
        for flag in ('"--size"', '"--strip-diagnostics"', '"--compact-rt"', '"--crt"'):
            self.assertIn(flag, schema)

        allowed = _fn_body(self.driver_cli, "fn driver_option_allowed(")
        for flag in ('"--size"', '"--strip-diagnostics"', '"--compact-rt"', '"--crt"'):
            self.assertIn(flag, allowed)

        cmd_mask = _fn_body(self.driver_cli, "fn driver_option_schema_cmd_mask(")
        for flag in ('"--size"', '"--strip-diagnostics"', '"--compact-rt"', '"--crt"'):
            self.assertIn(flag, cmd_mask)

        valid_val = _fn_body(self.driver_cli, "fn driver_valid_value(")
        self.assertIn('if name == "--crt" { return value == "static" || value == "system-ucrt" }', valid_val)

        parse_cli = _fn_body(self.driver_cli, "pub fn driver_parse_cli(")
        self.assertIn('if name == "--size" { size_opt = true }', parse_cli)
        self.assertIn("if size_opt { 4 } else if release { 3 } else { 0 }", parse_cli)
        self.assertIn("invalid value for --crt (expected static or system-ucrt)", parse_cli)

        validate = _fn_body(self.driver_cli, "fn driver_validate_plan(")
        self.assertIn("--strip-diagnostics cannot be combined with --obs=train", validate)
        self.assertIn("--strip-diagnostics cannot be combined with --release-symbols=line-tables", validate)
        self.assertIn("--compact-rt cannot be combined with --shared", validate)
        self.assertIn("--compact-rt cannot be combined with --release-symbols=line-tables", validate)
        self.assertIn("--compact-rt cannot be combined with --sanitize=", validate)
        self.assertIn("--crt=system-ucrt is only supported on Windows targets", validate)

    def test_print_link_args_cli_and_forwarding(self) -> None:
        parse_tool = _fn_body(self.driver_cli, "fn driver_parse_tool(")
        for flag in ('"--crt"', '"--size"', '"--strip-diagnostics"', '"--compact-rt"'):
            self.assertIn(flag, parse_tool)
        self.assertIn("--crt=system-ucrt is only supported on Windows targets", parse_tool)

        self.assertIn("lil_external_link_args_with_options", self.driver_link_args)
        for field in ("size_opt:", "strip_diagnostics:", "compact_rt:", "crt_mode:"):
            self.assertIn(field, self.driver_link_args)
        for flag in ("--size", "--strip-diagnostics", "--compact-rt", "--crt=static|system-ucrt"):
            self.assertIn(flag, self.driver_link_args)
            self.assertIn(flag, self.driver_main)

    def test_llvm_lower_link_gc_icf_strip_and_crt(self) -> None:
        win_libs = _fn_body(self.llvm_lower_link, "pub fn lil_append_windows_libraries_for(")
        self.assertIn('crt_mode == "system-ucrt"', win_libs)
        self.assertIn('crt_mode == "static"', win_libs)
        self.assertIn('"msvcrt"', win_libs)
        self.assertIn('"libcmt"', win_libs)
        self.assertIn('"vcruntime"', win_libs)
        self.assertIn('"ucrt"', win_libs)

        win_crt_flags = _fn_body(self.llvm_lower_link, "pub fn lil_append_windows_crt_link_flags(")
        self.assertIn("/NODEFAULTLIB:libcmt.lib", win_crt_flags)
        self.assertIn("/NODEFAULTLIB:libvcruntime.lib", win_crt_flags)
        self.assertIn("/NODEFAULTLIB:libucrt.lib", win_crt_flags)

        native = _fn_body(self.llvm_lower_link, "pub fn lil_native_inputs(")
        self.assertIn('args.push("-dead_strip")', native)
        self.assertIn('args.push("--icf=safe")', native)
        self.assertIn('args.push("-S")', native)
        self.assertIn('args.push("-x")', native)
        self.assertIn('args.push("/OPT:ICF")', native)
        self.assertIn("lil_append_windows_link_flags_for(args, sess, options.crt_mode, bundled_win)", native)
        self.assertIn("lil_append_windows_crt_link_flags(args, options.crt_mode)", native)
        self.assertIn("lil_check_windows_crt_mode(options.crt_mode, bundled_win, sess)?", native)
        self.assertIn('if bundled_win != "" && options.crt_mode != "static" { args.push("/libpath:" + bundled_win) }', native)
        self.assertIn('args.push("--gc-sections")', native)
        self.assertIn('args.push(if options.obs_mode == "off" { "--strip-all" } else { "--strip-debug" })', native)
        self.assertIn("lil_append_windows_libraries_for(args, options.crt_mode)", native)
        self.assertIn("lil_resolve_native_runtime_libs(roots, options, shared, sess)?", native)
        self.assertIn("--crt=system-ucrt is only supported on Windows targets", native)

        resolver = _fn_body(self.llvm_lower_link, "pub fn lil_resolve_native_runtime_libs(")
        self.assertIn("lil_compact_rt_compatible(options, shared, sess)", resolver)
        self.assertIn("--compact-rt cannot be combined with KOVA_CRASH_OUT", resolver)
        self.assertIn("--compact-rt cannot be combined with KOVA_BENCH_BUILD", resolver)
        self.assertIn("--compact-rt cannot be combined with --shared", resolver)
        self.assertIn("prefer_compact && options.size_opt", resolver)

        win_check = _fn_body(self.llvm_lower_link, "pub fn lil_check_windows_crt_mode(")
        self.assertIn('if crt_mode != "static" { return Ok(void) }', win_check)
        self.assertIn("sess.force_bundled_sysroot", win_check)
        self.assertIn("import-library stubs for ucrtbase.dll", win_check)
        self.assertIn("lil_has_windows_static_crt_in_lib_env(bundled_win)", win_check)

        win_flags = _fn_body(self.llvm_lower_link, "pub fn lil_append_windows_link_flags_for(")
        self.assertIn('args.push("/OPT:REF")', win_flags)
        self.assertIn('let exclude_bundled = crt_mode == "static" && bundled_win != ""', win_flags)
        self.assertIn("if exclude_bundled && lil_is_same_dir(dir, norm_bundled, canon_bundled) { continue }", win_flags)

        ext = _fn_body(self.llvm_lower_link, "pub fn lil_external_link_args_with_options(")
        self.assertIn("-Wl,-dead_strip", ext)
        self.assertIn("-Wl,-S", ext)
        self.assertIn("-Wl,--gc-sections", ext)
        self.assertIn("-Wl,--strip-debug", ext)
        self.assertIn('"/OPT:REF"', ext)
        self.assertIn('"/OPT:ICF"', ext)
        self.assertIn("lil_resolve_native_runtime_libs(roots, rt_opts, false, sess)?", ext)
        self.assertIn("lil_check_windows_crt_mode(opts.crt_mode, bundled_win, sess)?", ext)
        self.assertIn("lil_append_windows_crt_link_flags(args, opts.crt_mode)", ext)
        self.assertIn("lil_append_windows_libraries_for(args, opts.crt_mode)", ext)
        self.assertIn('if libs.compact != "" { args.push(libs.compact) }', ext)

        wasm = _fn_body(self.llvm_lower_link, "fn lil_wasm_inputs(")
        self.assertIn("options.size_opt || options.strip_diagnostics", wasm)
        self.assertIn('args.push("--strip-all")', wasm)

    def test_strip_diagnostics_disables_split_dwarf(self) -> None:
        want_split = _fn_body(self.qbuild_cas, "fn qbuild_want_split_dwarf(")
        self.assertIn("if cfg.strip_diagnostics { return false }", want_split)

        ir_build = _fn_body(self.llvm_ir_lower, "pub fn lil_backend_build_cbpir(")
        self.assertIn("let dwarf = !options.strip_diagnostics &&", ir_build)

    def test_runtime_identity_resolved_before_cache_validation(self) -> None:
        rt_id = _fn_body(self.qbuild, "fn qbuild_resolve_runtime_identity(")
        self.assertIn("lil_resolve_native_runtime_libs(", rt_id)
        self.assertIn("lil_check_windows_crt_mode(", rt_id)
        self.assertIn('qbuild_archive_identity("compact", libs.compact)', rt_id)
        self.assertIn('qbuild_archive_identity("full", libs.full)', rt_id)

        rt_pos = self.qbuild.index("fn qbuild_resolve_runtime_identity(")
        dispatch_pos = self.qbuild.index("fn qbuild_dispatch_inner(")
        rt_call_pos = self.qbuild.index("let (rt_compact_path, rt_cache_id) = if need_native_rt", dispatch_pos)
        noop_call_pos = self.qbuild.index("qbuild_try_noop_fastpath_locked(", dispatch_pos)
        self.assertLess(rt_pos, rt_call_pos)
        self.assertLess(rt_call_pos, noop_call_pos)

        rt_plan = _fn_body(self.qbuild, "fn qbuild_link_runtime_plan(")
        self.assertIn("lil_resolve_native_runtime_libs(roots, backend_opts, link_kind == 2, cfg.session)", rt_plan)
        self.assertIn("if compact { pre.push(libs.compact) }", rt_plan)

        resolve_all = _fn_body(self.qbuild, "fn qbuild_resolve_all_link_archives(")
        for field in ("size_opt: cfg.size_opt,", "strip_diagnostics: cfg.strip_diagnostics,", "compact_rt: cfg.compact_rt,", "crt_mode: cfg.crt_mode,"):
            self.assertIn(field, resolve_all)

        link_fp = _fn_body(self.qbuild, "fn qbuild_link_fingerprint(")
        self.assertIn('";rt=" + cfg.rt_cache_id', link_fp)
        self.assertIn("qbuild_link_runtime_plan(cfg, backend_opts, link_kind, roots)", link_fp)
        self.assertIn("if uncacheable { return Ok(\"\") }", link_fp)

        noop_key = _fn_body(self.qbuild, "fn qbuild_noop_manifest_key(")
        self.assertIn(r'"\nrt=" + cfg.rt_cache_id', noop_key)

        write_noop = _fn_body(self.qbuild, "fn qbuild_write_noop_manifest(")
        self.assertIn("qbuild_resolve_all_link_archives(cfg, link_kind, libraries_str, rt_lib)", write_noop)
        self.assertIn("if arch_uncacheable { return }", write_noop)

    def test_llvm_cgu_strip_diagnostics_disables_line_tables(self) -> None:
        lower_opts = _fn_body(self.llvm_lower_cgu, "pub fn lil_lower_options(")
        self.assertIn("strip_diagnostics: options.strip_diagnostics", lower_opts)
        self.assertIn("line_tables: !options.strip_diagnostics &&", lower_opts)

    def test_llvm_bridge_sections_merge_and_size_opts(self) -> None:
        self.assertIn("machine_options.FunctionSections = separate_sections;", self.bridge_cpp)
        self.assertIn("machine_options.DataSections = separate_sections;", self.bridge_cpp)
        self.assertIn("llvm::MergeFunctionsPass()", self.bridge_cpp)
        self.assertIn("llvm::Attribute::OptimizeForSize", self.bridge_cpp)
        self.assertIn("llvm::Attribute::MinSize", self.bridge_cpp)
        self.assertIn("cgu.thin_lto &= (opt >= 2) && !sanitizer;", self.bridge_cpp)
        self.assertIn("(cfg.opt_level >= 2) && !options->sanitizer", self.bridge_cpp)

    def test_cache_keys_include_all_size_flags(self) -> None:
        shard_key = _fn_body(self.qbuild_cas, "fn qbuild_shard_cache_key_ext(")
        for token in (r"\nsize=1", r"\nstrip_diag=1", r"\ncompact_rt=1", r"\ncrt="):
            self.assertIn(token, shard_key)

        link_fp = _fn_body(self.qbuild, "fn qbuild_link_fingerprint(")
        for token in (";size=", ";strip_diag=", ";compact_rt=", ";crt="):
            self.assertIn(token, link_fp)

        noop_key = _fn_body(self.qbuild, "fn qbuild_noop_manifest_key(")
        for token in (r"\nsize=", r"\nstrip_diag=", r"\ncompact_rt=", r"\ncrt="):
            self.assertIn(token, noop_key)

        codegen_match = re.search(r"let codegen_mode = .*?(?=let is_test_cmd)", self.qbuild, re.S)
        self.assertIsNotNone(codegen_match)
        codegen_block = codegen_match.group(0)
        for token in (r"\nsize=1", r"\nstrip_diag=1", r"\ncompact_rt=1", r"\ncrt="):
            self.assertIn(token, codegen_block)

        self.assertIn(
            'let obs_mode = driver_option(plan, "--obs") ?? { if strip_diagnostics { "off" } else { "lite" } }',
            self.qbuild,
        )
        self.assertIn("!size_opt && !strip_diagnostics && !compact_rt && crt_mode == \"\"", self.qbuild)

        ir_build = _fn_body(self.llvm_ir_lower, "pub fn lil_backend_build_cbpir(")
        for token in (r"\nsize=1", r"\nstrip-diag=1", r"\ncompact-rt=1", r"\ncrt="):
            self.assertIn(token, ir_build)

    def test_cpp_loc_guard_and_boundary_audit(self) -> None:
        cpp_res = subprocess.run(
            ["python3", "-B", "scripts/check_cpp_loc_guard.py", "--enforce", "--limit", "15466"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(cpp_res.stdout)
        self.assertTrue(payload["passed"])
        self.assertLessEqual(payload["cpp_loc"], 15466)

        audit_res = subprocess.run(
            ["python3", "-B", "scripts/audit_stage1_boundaries.py"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Stage-1 boundary audit: PASS", audit_res.stdout)

    def test_query_fingerprints_unmodified(self) -> None:
        diff_res = subprocess.run(
            ["git", "diff", "--name-only", "compiler/query_fingerprints.kova"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(diff_res.stdout.strip(), "")

    def test_live_cli_when_f1a_part2_binary_available(self) -> None:
        kova_bin = os.environ.get("KOVA_F1A_PART2_BIN", "")
        if not kova_bin or not Path(kova_bin).is_file():
            self.skipTest("Set KOVA_F1A_PART2_BIN to a rebuilt compiler binary to run live CLI checks")

        help_res = subprocess.run([kova_bin, "--help"], capture_output=True, text=True, check=True)
        for flag in ("--size", "--strip-diagnostics", "--compact-rt", "--crt=static|system-ucrt"):
            self.assertIn(flag, help_res.stdout)

        bad_crt = subprocess.run(
            [kova_bin, "print-link-args", "--crt=bogus"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_crt.returncode, 2)
        self.assertIn("invalid value for --crt", bad_crt.stderr)

        nonwin_crt = subprocess.run(
            [kova_bin, "print-link-args", "--target=x86_64-unknown-linux-gnu", "--crt=system-ucrt"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(nonwin_crt.returncode, 0)
        self.assertIn("Windows", nonwin_crt.stderr)

        size_args = json.loads(
            subprocess.check_output([kova_bin, "print-link-args", "--size", "--json"], text=True)
        )["args"]
        if sys.platform == "darwin":
            self.assertIn("-Wl,-dead_strip", size_args)
        elif sys.platform.startswith("linux"):
            self.assertIn("-Wl,--gc-sections", size_args)

        strip_args = json.loads(
            subprocess.check_output([kova_bin, "print-link-args", "--strip-diagnostics", "--json"], text=True)
        )["args"]
        if sys.platform == "darwin":
            self.assertIn("-Wl,-S", strip_args)
        elif sys.platform.startswith("linux"):
            self.assertIn("-Wl,--strip-debug", strip_args)

        with tempfile.TemporaryDirectory(prefix="kova-f1a-part2-") as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "main.kova"
            src.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
            rel_bin = tmp_path / "app_rel"
            sz_bin = tmp_path / "app_size"
            subprocess.run([kova_bin, "build", str(src), "--release", "-o", str(rel_bin)], check=True)
            subprocess.run(
                [kova_bin, "build", str(src), "--size", "--strip-diagnostics", "-o", str(sz_bin)],
                check=True,
            )
            self.assertTrue(rel_bin.is_file() and sz_bin.is_file())
            self.assertLessEqual(sz_bin.stat().st_size, rel_bin.stat().st_size)


if __name__ == "__main__":
    unittest.main()
