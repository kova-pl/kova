"""Exercise SIV and native ownership through the public build and fetch commands."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class SivPrelinkTests(unittest.TestCase):
    compiler: Path

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kova-siv-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.app = self.root / "app"
        self.program = self.root / ("program.exe" if os.name == "nt" else "program")
        self.env = {
            **os.environ,
            "KOVA_GLOBAL_CACHE_DIR": str(self.root / "cache"),
            "KEEL_GLOBAL_CACHE_DIR": str(self.root / "cache"),
        }

    def command(self, *args, code=0, cwd=None):
        result = subprocess.run(
            args, cwd=cwd or self.root, env=self.env, text=True,
            capture_output=True, timeout=180,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def kova(self, *args, code=0):
        return self.command(self.compiler, *args, cwd=self.app, code=code)

    def project(self, *, second="pkg/v2", modern=False, first_links="", second_links=""):
        manifest = "mod.kova" if modern else "keel.mod"
        prefix = "Mod " if modern else ""
        for alias, name, version, links, value in (
            ("v1", "pkg", "1.0.0", first_links, 10),
            ("v2", second, "2.0.0", second_links, 32),
        ):
            package = self.root / alias
            metadata = f'name: "{name}", version: "{version}"'
            if links:
                metadata += f', links_native: Some("{links}")'
            write(package / manifest, prefix + "{" + metadata + "}")
            write(package / "src/lib.keel",
                  f"package {alias}\npub fn value_{alias}() -> i64 {{ return {value} }}\n")
        write(self.app / manifest, prefix + f'''{{
            name: "app", version: "1.0.0",
            deps: {{
                v1: {{package: "pkg", version: "1.0.0", path: "../v1"}},
                v2: {{package: "{second}", version: "2.0.0", path: "../v2"}}
            }}
        }}''')
        self.main()

    def main(self, native=False):
        declarations = ""
        condition = "value_v1() + value_v2() == 42"
        if native:
            declarations = 'extern "C" fn native_sum() -> i32\n'
            condition += " && unsafe { native_sum() } == 42"
        write(self.app / "src/main.keel", (
            "package app\nimport v1.{value_v1}\nimport v2.{value_v2}\n"
            + declarations
            + f"fn main() -> i64 {{ return if {condition} {{ 0 }} else {{ 1 }} }}\n"
        ))

    def expect_prelink(self, kind, name):
        expected = f"native pre-link conflict: {kind} `{name}` claimed by packages `pkg` and `pkg/v2`"
        first = self.kova("build", "-o", self.program, code=1)
        second = self.kova("build", "-o", self.program, code=1)
        self.assertIn(expected, first.stderr)
        self.assertEqual(first.stderr, second.stderr)
        self.assertFalse(self.program.exists())

    def archive(self, alias, source):
        package = self.root / alias
        native = package / "native"
        native.mkdir()
        c_source = package / "fixture.c"
        write(c_source, source)
        object_path = package / ("fixture.obj" if os.name == "nt" else "fixture.o")
        archive_path = native / ("fixture.lib" if os.name == "nt" else "libfixture.a")
        clang = shutil.which("clang")
        archiver = shutil.which("llvm-ar") or shutil.which("ar")
        self.assertTrue(clang and archiver, "native fixtures require clang and an archiver")
        self.command(clang, "-c", c_source, "-o", object_path)
        self.command(archiver, "rcs", archive_path, object_path)

    def thin_archive(self):
        thin = self.root / "v1/native/thin.a"
        thin.parent.mkdir()
        thin.write_bytes(b"!<thin>\n")

    def test_major_version_conflict(self):
        self.project(second="pkg")
        result = self.kova("fetch", code=1)
        expected = ("conflicting dependency selections for pkg: "
                    "1.0.0 requested by app@1.0.0 (v1@1.0.0) and "
                    "2.0.0 requested by app@1.0.0 (v2@2.0.0)")
        self.assertIn(expected, result.stderr)
        self.assertFalse((self.app / "keel.lock").exists())

    def test_modern_build_also_checks_version_conflict(self):
        self.project(second="pkg", modern=True)
        result = self.kova("build", "-o", self.program, code=1)
        self.assertIn("conflicting dependency selections for pkg: 1.0.0 requested by", result.stderr)
        self.assertIn("and 2.0.0 requested by", result.stderr)
        self.assertFalse(self.program.exists())

    def test_distinct_paths_compile_link_and_run(self):
        self.project()
        self.kova("fetch")
        self.kova("fetch", "--offline")
        lock = json.loads((self.app / "keel.lock").read_text(encoding="utf-8"))
        self.assertEqual([item["name"] for item in lock["packages"]], ["pkg", "pkg/v2"])
        self.kova("build", "-o", self.program)
        self.command(self.program)

    def test_modern_distinct_paths_compile_link_and_run(self):
        self.project(modern=True)
        self.kova("fetch")
        self.kova("fetch", "--offline")
        self.kova("build", "-o", self.program)
        self.command(self.program)

    def test_modern_rejects_invalid_package_paths(self):
        for path in ("", "/pkg", "pkg/", "pkg//v2", "pkg/../v2", "pkg/./v2"):
            with self.subTest(path=path):
                self.project(modern=True, second=path)
                result = self.kova("build", "-o", self.program, code=1)
                self.assertIn("invalid dependency identity for `v2`", result.stderr)

    def transitive_aliases(self, modern):
        self.project(modern=modern)
        manifest = "mod.kova" if modern else "keel.mod"
        prefix = "Mod " if modern else ""
        for parent, alias, package, version, import_path in (
            ("left", "v1", "pkg", "1.0.0", "pkg"),
            ("right", "v2", "pkg/v2", "2.0.0", "pkg.lib"),
        ):
            write(self.root / parent / manifest, prefix + f'''{{
                name: "{parent}", version: "1.0.0",
                deps: {{pkg: {{package: "{package}", version: "{version}", path: "../{alias}"}}}}
            }}''')
            write(self.root / parent / "src/lib.keel", f"package {parent}\nimport sub.reader\n")
            write(self.root / parent / "src/sub/reader.keel",
                  f"package {parent}.reader\nimport {import_path}.{{value_{alias}}}\n"
                  f"pub fn from_{parent}() -> i64 {{ return value_{alias}() }}\n")
        root_alias = ', pkg: {package: "pkg/v2", path: "../v2"}' if modern else ""
        if modern:
            (self.root / "v2/src/lib.keel").rename(self.root / "v2/src/lib.kova")
        write(self.app / manifest, prefix + '''{
            name: "app", version: "1.0.0",
            deps: {left: {path: "../left"}, right: {path: "../right"}''' + root_alias + "}}")
        write(self.app / "src/main.keel", """package app
import left.sub.reader.{from_left}
import right.{from_right}
fn main() -> i64 { return if from_left() + from_right() == 42 { 0 } else { 1 } }
""")
        self.kova("fetch")
        self.kova("build", "-o", self.program)
        self.command(self.program)

    def test_transitive_aliases_are_scoped_in_legacy_builds(self):
        self.transitive_aliases(modern=False)

    def test_transitive_aliases_are_scoped_in_modern_builds(self):
        self.transitive_aliases(modern=True)

    def undeclared_sibling_alias(self, modern):
        manifest = "mod.kova" if modern else "keel.mod"
        prefix = "Mod " if modern else ""
        for package in ("a", "b"):
            write(self.root / package / manifest, prefix + f'{{name: "{package}", version: "1.0.0"}}')
        write(self.root / "a/src/lib.keel", """package a
import sib.{value_b}
pub fn value_a() -> i64 { return value_b() }
""")
        write(self.root / "b/src/lib.keel", "package b\npub fn value_b() -> i64 { return 42 }\n")
        write(self.app / manifest, prefix + '''{
            name: "app", version: "1.0.0",
            deps: {a: {path: "../a"}, sib: {package: "b", path: "../b"}}
        }''')
        write(self.app / "src/main.keel", """package app
import a.{value_a}
fn main() -> i64 { return value_a() - 42 }
""")
        self.kova("fetch")
        first = self.kova("build", "-o", self.program, code=1)
        second = self.kova("build", "-o", self.program, code=1)
        self.assertIn("cannot resolve imported module `sib`", first.stderr)
        self.assertEqual(first.stderr, second.stderr)
        self.assertFalse(self.program.exists())

    def test_legacy_dependency_cannot_import_undeclared_sibling_alias(self):
        self.undeclared_sibling_alias(modern=False)

    def test_modern_dependency_cannot_import_undeclared_sibling_alias(self):
        self.undeclared_sibling_alias(modern=True)

    def test_duplicate_strong_symbol_in_compiled_objects(self):
        self.project()
        for alias in ("v1", "v2"):
            write(self.root / alias / "native" / "fixture.c", "int siv_collision(void) { return 1; }")
        self.kova("fetch")
        self.expect_prelink("strong symbol", "siv_collision")

    def test_duplicate_strong_symbol_in_archives(self):
        self.project()
        for alias in ("v1", "v2"):
            self.archive(alias, "int siv_archive_collision(void) { return 1; }")
        self.kova("fetch")
        self.expect_prelink("strong symbol", "siv_archive_collision")

    def test_duplicate_keel_prefixed_symbol_in_compiled_objects(self):
        self.project()
        for alias in ("v1", "v2"):
            write(self.root / alias / "native/fixture.c", "int keel_custom_collision(void) { return 1; }")
        self.kova("fetch")
        self.expect_prelink("strong symbol", "keel_custom_collision")

    def test_duplicate_kova_rt_prefixed_symbol_in_archives(self):
        self.project()
        for alias in ("v1", "v2"):
            self.archive(alias, "int kova_rt_custom_collision(void) { return 1; }")
        self.kova("fetch")
        self.expect_prelink("strong symbol", "kova_rt_custom_collision")

    def test_fetch_rejects_thin_archive(self):
        self.project()
        self.thin_archive()
        result = self.kova("fetch", code=1)
        self.assertIn("thin archives are not supported as native inputs: native/thin.a", result.stderr)
        self.assertFalse((self.app / "keel.lock").exists())

    def test_build_rejects_thin_archive_at_native_admission(self):
        self.project(modern=True)
        self.thin_archive()
        result = self.kova("build", "-o", self.program, code=1)
        self.assertIn("thin archives are not supported as native inputs:", result.stderr)
        self.assertIn("thin.a", result.stderr)
        self.assertFalse(self.program.exists())

    def test_weak_local_and_undefined_archive_symbols_are_ignored(self):
        self.project()
        self.main(native=True)
        self.archive("v1", """
            static int local(void) { return 10; }
            __attribute__((weak)) int shared_weak(void) { return 0; }
            extern int native_second(void);
            int native_sum(void) { return local() + native_second(); }
        """)
        self.archive("v2", """
            static int local(void) { return 32; }
            __attribute__((weak)) int shared_weak(void) { return 0; }
            int native_second(void) { return local(); }
        """)
        self.kova("fetch")
        self.kova("build", "-o", self.program)
        self.command(self.program)

    def test_duplicate_singleton_from_manifests(self):
        self.project(second_links="siv_runtime")
        write(self.root / "v1/native/singletons", "# Domains supplied by this package\nsiv_runtime\n")
        self.kova("fetch")
        self.expect_prelink("singleton or ABI domain", "siv_runtime")

    def test_duplicate_links_native_reports_both_owners(self):
        self.project(first_links="siv_runtime", second_links="siv_runtime")
        result = self.kova("fetch", code=1)
        self.assertIn(
            "native pre-link conflict: links_native singleton `siv_runtime` claimed by packages `pkg` and `pkg/v2`",
            result.stderr,
        )

    def test_equivalent_links_native_spellings_share_one_owner(self):
        if os.name == "nt":
            spellings = [("siv_runtime", "SIV_RUNTIME.LIB", "siv_runtime")]
        else:
            spellings = [("siv_runtime", "-lsiv_runtime", "siv_runtime")]
            if sys.platform == "darwin":
                spellings.append(("framework:SivRuntime", "SivRuntime.framework", "framework:SivRuntime"))
        for left, right, key in spellings:
            with self.subTest(left=left, right=right):
                self.project(modern=True, first_links=left, second_links=right)
                expected = (f"native pre-link conflict: links_native singleton `{key}` "
                            "claimed by packages `pkg` and `pkg/v2`")
                self.assertIn(expected, self.kova("fetch", code=1).stderr)
                self.assertIn(expected, self.kova("build", "-o", self.program, code=1).stderr)
                self.assertFalse(self.program.exists())

    def test_elf_prelink_call_follows_symbol_ownership_check(self):
        source = Path(__file__).resolve().parents[2] / "compiler/host_project_build_deps.keel"
        code = source.read_text(encoding="utf-8")
        prelink = code.split("fn hpb_prelink_c_objects(", 1)[1].split("\nfn ", 1)[0]
        self.assertEqual(code.count("host_prelink_elf("), 1)
        self.assertIn("host_prelink_elf(", prelink)
        self.assertEqual(code.count("hpb_prelink_c_objects("), 2)
        prepare = code.split("fn hpb_native_dependencies(", 1)[1].split("\nfn ", 1)[0]
        self.assertLess(prepare.index("try hpb_check_native_symbols(artifacts)"),
                        prepare.index("hpb_prelink_c_objects("))

    @unittest.skipUnless(sys.platform == "linux", "fast ELF prelink requires Linux")
    def test_release_checks_original_objects_before_fast_prelink(self):
        self.project(modern=True)
        self.env["KOVA_COMPILER_DEV"] = "fast"
        for alias in ("v1", "v2"):
            write(self.root / alias / "native/a.c", "int siv_early_collision(void) { return 1; }")
            write(self.root / alias / "native/b.c", f"int extra_{alias}(void) {{ return 0; }}")
        result = self.kova("build", "--opt=2", "-o", self.program, code=1)
        self.assertIn("strong symbol `siv_early_collision` claimed by packages `pkg` and `pkg/v2`", result.stderr)
        self.assertFalse(self.program.exists())
        self.assertFalse(list(self.root.rglob("*.ro")), "a partial link ran before ownership validation")


if __name__ == "__main__":
    SivPrelinkTests.compiler = Path(sys.argv.pop(1)).resolve(strict=True)
    unittest.main()
