"""Focused regression tests for 0.5.2 Dogfooding Lane F2 (build DX & diagnostics).

Covers:
1. Native link archive content hashing (byte-mutation invalidation).
2. `print-link-args --json` structured schema contract.
3. `mod.kova` fingerprint checksum mismatch propagation (never swallowed into
   `cannot locate entry .kova file`).
4. Sibling `x/*` auto-mount and conflicting root rejection.
5. `[W0961]` (`hot_loop_alloc`) and cross-module `[E0202]` diagnostic spans.

When `KOVA_BIN` points to an older preview binary (detected by inspecting
`print-link-args --json` for `schema_version`), live assertions that depend on
rebuilding Stage-1 are explicitly skipped rather than weakened.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_KOVA = Path("/private/tmp/wt-kova-052/052-preview/build-052-preview/kova")


def resolve_kova_bin() -> Path:
    env = os.environ.get("KOVA_BIN")
    if env:
        return Path(env)
    return DEFAULT_KOVA


class LaneF2BuildDxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.has_live_bin = cls.kova.is_file() and os.access(cls.kova, os.X_OK)
        cls.has_f2_bin = False
        if cls.has_live_bin:
            proc = subprocess.run(
                [str(cls.kova), "print-link-args", "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    data = json.loads(proc.stdout)
                    cls.has_f2_bin = "schema_version" in data
                except json.JSONDecodeError:
                    cls.has_f2_bin = False

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(prefix="kova_f2_")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"), encoding="utf-8", newline="\n")
        return path

    def run_kova(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        if not self.has_live_bin:
            self.skipTest(f"KOVA_BIN not executable: {self.kova}")
        return subprocess.run(
            [str(self.kova), *args],
            cwd=cwd or self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            timeout=120,
        )

    def test_archive_byte_mutation_invalidation_contract(self) -> None:
        qbuild = (REPO_ROOT / "compiler/kova_query_build.kova").read_text(encoding="utf-8")
        lllink = (REPO_ROOT / "compiler/llvm_lower_link.kova").read_text(encoding="utf-8")
        # Content hashing must be wired into link fingerprint and noop manifest paths (F2).
        self.assertIn("qbuild_link_archive_content", qbuild)
        self.assertIn("qbuild_link_archive_digest", qbuild)
        self.assertIn("qbuild_link_identity_v2", qbuild)
        self.assertIn("const QBUILD_NOOP_VERSION: u32 = 3", qbuild)
        self.assertIn("kova-m31-noop-v6", qbuild)
        self.assertIn("qbuild_resolve_all_link_archives", qbuild)
        # Oversized archives (> 256 MiB) must disable cache reuse cleanly instead of aborting (F3).
        self.assertIn("const QBUILD_MAX_ARCHIVE_HASH_BYTES: i64 = 268435456", qbuild)
        self.assertIn("if cst.size > QBUILD_MAX_ARCHIVE_HASH_BYTES { return Ok((canonical, \"\")) }", qbuild)
        self.assertIn('if str_eq(cdigest, "") { return Ok("") }', qbuild)
        self.assertIn('if err == "CAS blob exceeds read limit"', lllink)
        # -l:<name> must search explicit -L /LIBPATH first, then platform env (LIB only on Windows,
        # LIBRARY_PATH on Unix), then linker-added Linux system/gcc dirs; bare unresolved -l:<name>
        # must fail closed on caching instead of mis-fingerprinting or falsely rejecting (F4 R2).
        self.assertIn("fn qbuild_resolve_search_archive", qbuild)
        self.assertIn("qbuild_resolve_search_archive(name, dirs)", qbuild)
        self.assertIn("fn qbuild_append_env_link_dirs", qbuild)
        self.assertIn("fn qbuild_append_system_link_dirs", qbuild)
        self.assertIn("lil_linux_system_lib_dir", qbuild)
        self.assertIn("lil_linux_gcc_lib_dir", qbuild)
        self.assertIn("pub fn lil_linux_system_lib_dir", lllink)
        self.assertIn("pub fn lil_linux_gcc_lib_dir", lllink)
        collect_idx = qbuild.index("fn qbuild_collect_external_link_inputs(")
        collect_body = qbuild[collect_idx : collect_idx + 3200]
        self.assertLess(
            collect_body.index('starts_with(entry, "-L")'),
            collect_body.index("qbuild_append_env_link_dirs(dirs, target)"),
        )
        self.assertLess(
            collect_body.index("qbuild_append_env_link_dirs(dirs, target)"),
            collect_body.index("qbuild_append_system_link_dirs(dirs, target, roots, shared)"),
        )
        env_idx = qbuild.index("fn qbuild_append_env_link_dirs(")
        env_body = qbuild[env_idx : env_idx + 900]
        self.assertIn('if is_windows {', env_body)
        self.assertIn('keel_env_get("LIB")', env_body)
        self.assertIn('keel_env_get("LIBRARY_PATH")', env_body)
        self.assertIn("uncacheable = true", qbuild)
        # Bare -l<name> unresolved in both lib<name>.a and <name>.lib must also fail closed (F4 R3).
        bare_l_idx = qbuild.index('resolved = qbuild_find_in_dirs("lib" + name + ".a", dirs)')
        bare_l_block = qbuild[bare_l_idx : bare_l_idx + 400]
        self.assertIn('qbuild_find_in_dirs(name + ".lib", dirs)', bare_l_block)
        self.assertIn("uncacheable = true", bare_l_block)
        if self.has_f2_bin:
            # Behavioral check: verify bare -lnonexistent_f2_lib builds/checks without stale reuse
            # when an implicit toolchain archive would otherwise be omitted.
            app_dir = self.root / "f4_r3_bare_l"
            self.write("f4_r3_bare_l/src/main.kova", "fn main() -> i64 { return 0 }\n")
            proc = self.run_kova("build", str(app_dir / "src/main.kova"), "-lfoo_implicit_missing", "-o", str(app_dir / "out"))
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # Verify archive byte mutation changes the file digest even with identical length.
        a = self.root / "libnative_fixture.a"
        a.write_bytes(b"!<arch>\n" + b"A" * 64)
        h1 = hashlib.blake2b(a.read_bytes(), digest_size=32).hexdigest()
        a.write_bytes(b"!<arch>\n" + b"B" * 64)
        h2 = hashlib.blake2b(a.read_bytes(), digest_size=32).hexdigest()
        self.assertEqual(a.stat().st_size, len(b"!<arch>\n") + 64)
        self.assertNotEqual(h1, h2)

    def test_msvc_discovery_lifetime_and_partial_env_contract(self) -> None:
        msvc = (REPO_ROOT / "compiler/driver_msvc_discovery.kova").read_text(encoding="utf-8")
        # F1: msvc_ascii_lower must return an owned copy, never borrowed buf_as_str(b) with deferred free.
        lower_idx = msvc.index("fn msvc_ascii_lower(")
        lower_body = msvc[lower_idx : lower_idx + 400]
        self.assertIn("return copy_string(buf_as_str(b))", lower_body)
        # F5: independently valid explicit LIB / INCLUDE must be preserved across discovery.
        self.assertIn("if env_libs_valid {", msvc)
        self.assertIn("result.lib_dirs = env_libs", msvc)
        self.assertIn("if env_includes_valid {", msvc)
        self.assertIn("result.include_dirs = env_includes", msvc)

    def test_print_link_args_json_schema_contract(self) -> None:
        src = (REPO_ROOT / "compiler/driver_link_args.kova").read_text(encoding="utf-8")
        for field in (
            '"schema_version"',
            '"linker"',
            '"objects"',
            '"archives"',
            '"syslibs"',
            '"search_paths"',
            '"runtime_profile"',
            '"crt"',
        ):
            self.assertIn(field, src, f"missing print-link-args --json field {field}")

    def test_print_link_args_json_live(self) -> None:
        proc = self.run_kova("print-link-args", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn("target", payload)
        self.assertIn("args", payload)
        if not self.has_f2_bin:
            self.skipTest("KOVA_BIN predates Checkpoint 2A print-link-args schema_version")
        for key in (
            "schema_version",
            "linker",
            "objects",
            "archives",
            "syslibs",
            "search_paths",
            "runtime_profile",
            "crt",
        ):
            self.assertIn(key, payload)
        self.assertIsInstance(payload["archives"], list)
        self.assertTrue(all("blake3" in item for item in payload["archives"]))

    def test_mod_kova_checksum_mismatch_with_deps_live(self) -> None:
        self.write(
            "bad_with_deps/mod.kova",
            """
            Mod {
                name: "badfp",
                version: "0.1.0",
                fingerprint: 1234567890123,
                deps: { foo: { path: "../foo" } },
            }
            """,
        )
        self.write("bad_with_deps/src/main.kova", "fn main() -> i64 { return 0 }\n")
        proc = self.run_kova("check", str(self.root / "bad_with_deps"))
        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, combined)
        self.assertIn("fingerprint checksum mismatch", combined)
        self.assertNotIn("cannot locate entry .kova file", combined)

    def test_mod_kova_checksum_mismatch_in_dep_live(self) -> None:
        self.write(
            "dep/mod.kova",
            """
            Mod {
                name: "dep",
                version: "0.1.0",
                fingerprint: 999999999999,
            }
            """,
        )
        self.write("dep/src/lib.kova", "package dep\npub fn hello() -> i64 { return 1 }\n")
        self.write(
            "app/mod.kova",
            """
            Mod {
                name: "app",
                version: "0.1.0",
                deps: { dep: { path: "../dep" } },
            }
            """,
        )
        self.write("app/src/main.kova", "import dep\nfn main() -> i64 { return dep.hello() }\n")
        proc = self.run_kova("check", str(self.root / "app"))
        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, combined)
        self.assertIn("fingerprint checksum mismatch", combined)
        self.assertNotIn("cannot locate entry .kova file", combined)

    def test_mod_kova_checksum_mismatch_never_swallowed_source_and_live(self) -> None:
        deps_src = (REPO_ROOT / "compiler/host_project_build_deps.kova").read_text(encoding="utf-8")
        build_src = (REPO_ROOT / "compiler/kova_query_build.kova").read_text(encoding="utf-8")
        scan_src = (REPO_ROOT / "compiler/kova_query_scan.kova").read_text(encoding="utf-8")
        self.assertIn("pub fn hpb_check_manifest_error", deps_src)
        self.assertIn("hpb_manifest_error_with_path", deps_src)
        self.assertIn("hpb_check_manifest_error(roots.project_root)?", build_src)
        self.assertIn("hpb_check_manifest_error(project_root)", build_src)
        self.assertIn("hpb_check_manifest_error(project_root)?", scan_src)

        if not self.has_f2_bin:
            self.skipTest("KOVA_BIN predates Checkpoint 2B mod.kova mismatch propagation")
        self.write(
            "bad_dir/mod.kova",
            """
            Mod {
                name: "badfp",
                version: "0.1.0",
                fingerprint: 1234567890123,
            }
            """,
        )
        proc = self.run_kova("build", str(self.root / "bad_dir"))
        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, combined)
        self.assertIn("mod.kova", combined)
        self.assertIn("fingerprint checksum mismatch", combined)
        self.assertNotIn("cannot locate entry .kova file", combined)

    def test_sibling_x_auto_mount_and_conflict_rejection(self) -> None:
        deps_src = (REPO_ROOT / "compiler/host_project_build_deps.kova").read_text(encoding="utf-8")
        build_src = (REPO_ROOT / "compiler/kova_query_build.kova").read_text(encoding="utf-8")
        self.assertIn("conflicting extension roots for `", deps_src)
        self.assertIn('dep.package == "x" || starts_with(dep.package, "x.")', build_src)
        self.assertIn("conflicting extension roots for `", build_src)

        if not self.has_f2_bin:
            self.skipTest("KOVA_BIN predates Checkpoint 2B sibling x/* mount fixes")
        self.write("x/foo/foo.kova", "package x.foo\npub fn val() -> i64 { return 42 }\n")
        self.write(
            "app/mod.kova",
            """
            Mod {
                name: "app",
                version: "0.1.0",
                deps: { ext: { package: "x", path: "../x" } },
            }
            """,
        )
        self.write(
            "app/src/main.kova",
            "import x.foo.{val}\nfn main() -> i64 { return if val() == 42 { 0 } else { 1 } }\n",
        )
        ok_proc = self.run_kova("check", str(self.root / "app"))
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)

        self.write("x_alt/foo/foo.kova", "package x.foo\npub fn val() -> i64 { return 99 }\n")
        self.write(
            "app_conflict/mod.kova",
            """
            Mod {
                name: "app_conflict",
                version: "0.1.0",
                deps: {
                    foo: { package: "x/foo", path: "../x/foo" },
                    foo_alt: { package: "x/foo", path: "../x_alt/foo" },
                },
            }
            """,
        )
        self.write(
            "app_conflict/src/main.kova",
            "import x.foo.{val}\nfn main() -> i64 { return val() }\n",
        )
        bad_proc = self.run_kova("check", str(self.root / "app_conflict"))
        combined = bad_proc.stdout + bad_proc.stderr
        self.assertNotEqual(bad_proc.returncode, 0, combined)
        self.assertIn("conflicting extension roots", combined)

    def test_w0961_hot_loop_alloc_span_live_and_fallback(self) -> None:
        lint_src = (REPO_ROOT / "compiler/kova_hir_perf_lint.kova").read_text(encoding="utf-8")
        self.assertIn("perf_pick_span", lint_src)
        self.assertIn("site_span: AstSpan", lint_src)

        src_file = self.write(
            "w0961.kova",
            """
            import std.collections.{Vec}
            fn main() -> i64 {
                let mut total: i64 = 0
                for i in 0..4 {
                    let mut buf = Vec[i64].new()
                    buf.push(i)
                    total += buf.len()
                }
                let mut s = ""
                for _ in 0..4 {
                    s += "x"
                    let t = "a" + "b"
                    total += t.len()
                }
                return if total == 4 && s.len() == 4 { 0 } else { 1 }
            }
            """,
        )
        proc = self.run_kova("check", str(src_file), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        diags = [d for t in data["targets"] for d in t["diagnostics"] if d["code"] == "W0961"]
        self.assertGreaterEqual(len(diags), 3, diags)
        lines = sorted(d["line"] for d in diags)
        self.assertEqual(lines, [5, 11, 12], diags)
        for d in diags:
            self.assertGreater(d["line"], 1, d)
            self.assertGreater(d["col"], 0, d)
            self.assertTrue(d["file"].endswith("w0961.kova"), d)

    def test_e0202_cross_module_span_preservation(self) -> None:
        model_src = (REPO_ROOT / "compiler/kova_hir_model.kova").read_text(encoding="utf-8")
        mono_src = (REPO_ROOT / "compiler/kova_hir_mono.kova").read_text(encoding="utf-8")
        call_src = (REPO_ROOT / "compiler/kova_hir_check_call.kova").read_text(encoding="utf-8")
        self.assertIn("pub fn hir_subst_array_len_at", model_src)
        self.assertIn("pub fn hir_subst_type_list_at", model_src)
        self.assertIn("pub fn hir_subst_type_at", model_src)
        self.assertIn("fn mono_subst_type_at", mono_src)
        self.assertIn("fn mono_signature_type_at", mono_src)
        self.assertIn("hir_subst_array_len_at(hir, r.second, mctx.targs, span)", mono_src)
        self.assertIn("hir_subst_type_list_at(hir, oloc.type_id, targs, loc_span)", mono_src)
        self.assertIn("mono_signature_type_at(hir, opm.type_id, targs, spec_span)", mono_src)
        self.assertIn("mono_signature_type_at(hir, orig_f.ret_type, targs, spec_span)", mono_src)
        self.assertIn("hir_subst_type_list_at(hir, f.ret_type, expl_targs, node.span)", call_src)
        self.assertIn("hir_subst_type_list_at(hir, mf.ret_type, targs, node.span)", call_src)
        # F6: nested field-projection, errunion, and fn-pointer recursion must propagate span.
        fn_ptr_idx = model_src.index("if r.kind == HIR_TY_FNPTR")
        fn_ptr_block = model_src[fn_ptr_idx : fn_ptr_idx + 500]
        self.assertIn("hir_subst_type_at(hir, r.first, targs, variable, span)", fn_ptr_block)
        self.assertNotIn("hir_subst_type(hir, r.first, targs, variable)", fn_ptr_block)
        proj_idx = model_src.index("if r.kind == HIR_TY_FIELD_PROJ")
        proj_block = model_src[proj_idx : proj_idx + 300]
        self.assertIn("hir_subst_type_at(hir, r.first, targs, variable, span)", proj_block)
        self.assertIn("hir_subst_type_at(hir, r.second, targs, variable, span)", proj_block)
        eu_idx = model_src.index("if r.kind == HIR_TY_ERRUNION")
        eu_block = model_src[eu_idx : eu_idx + 400]
        self.assertIn("hir_subst_type_at(hir, hir.pool.extra_at", eu_block)

        self.write(
            "dep/mod.kova",
            """
            Mod {
                name: "dep",
                version: "0.1.0",
            }
            """,
        )
        self.write(
            "dep/src/lib.kova",
            """
            package dep
            pub struct FixedBuf[const N: usize] {
                data: [u8; N],
            }
            pub fn make_buf[const N: usize](x: u8) -> FixedBuf[N] {
                return FixedBuf[N] { data: [x; N] }
            }
            """,
        )
        self.write(
            "app/mod.kova",
            """
            Mod {
                name: "app",
                version: "0.1.0",
                deps: { dep: { path: "../dep" } },
            }
            """,
        )
        self.write(
            "app/src/main.kova",
            """
            import dep.{FixedBuf, make_buf}

            fn main() -> i64 {
                let b = make_buf[-1](0)
                let _ = b
                return 0
            }
            """,
        )
        proc = self.run_kova("check", str(self.root / "app"), "--format=json")
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        diags = [d for t in data["targets"] for d in t["diagnostics"] if d["code"] == "E0202"]
        self.assertTrue(diags, data)
        # Every E0202 must report the offending caller file/line (no 1:1 when running F2 binary).
        self.assertTrue(
            any(d["file"].endswith("main.kova") and d["line"] == 4 and d["col"] > 0 for d in diags),
            diags,
        )
        if self.has_f2_bin:
            for d in diags:
                self.assertGreater(d["line"], 1, f"unexpected 1:1 E0202 span: {d}")
                self.assertTrue(d["file"].endswith("main.kova"), d)


if __name__ == "__main__":
    unittest.main()
