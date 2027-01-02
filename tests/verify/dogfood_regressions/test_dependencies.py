"""File-based builds must honor the declaring manifest, with or without a lock."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class Dependencies(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8", newline="\n")

    def package(self, name, fields="", source=""):
        self.write(f"{name}/mod.kova", f'Mod {{ name: "{name}", version: "0.1.0", {fields} }}')
        if source:
            self.write(f"{name}/src/lib.kova", f"package {name}\n{source}")

    def kova(self, *args, error=None):
        result = subprocess.run(
            [os.environ["KOVA_BIN"], *args], cwd=self.root / "app", timeout=300,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
        )
        if error is None:
            self.assertEqual(result.returncode, 0, result.stdout)
        else:
            self.assertGreater(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stdout)

    def test_importer_aliases(self):
        self.package("leaf", source="pub fn leaf_value() -> i64 { return 7 }")
        self.package("middle", 'deps: { local: { package: "leaf", path: "../leaf" } }',
                     "import local.{leaf_value}\npub fn via_middle() -> i64 { return leaf_value() }")
        self.package("app", 'deps: { local: { package: "middle", path: "../middle" } }')
        self.write("app/ok.kova", "import local.{via_middle}\n@test\n"
                   "fn test_alias() -> void { assert(via_middle() == 7) }")
        self.write("app/leak.kova", "import local.{via_middle}\nimport leaf.{leaf_value}\n@test\n"
                   "fn test_leak() -> void { assert(via_middle() == leaf_value()) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            self.kova("test", "ok.kova")
            self.kova("test", "leak.kova", error="cannot resolve imported module `leaf`")

    def test_alias_collisions(self):
        self.package("alpha", source="pub fn answer() -> i64 { return 11 }")
        self.package("beta", source="pub fn answer() -> i64 { return 22 }")
        self.package("app", 'deps: { left: { package: "alpha", path: "../alpha" }, '
                     'right: { package: "beta", path: "../beta" } }')
        self.write("app/selective.kova", "import left.{answer}\nimport right.{answer as other}\n"
                   "@test\nfn test_selective() -> void { assert(answer() == 11); assert(other() == 22); "
                   "let f = other; assert(f() == 22); assert((answer)() == 11) }")
        self.write("app/qualified.kova", "import left\nimport right\n"
                   "@test\nfn test_qualified() -> void { assert(left.answer() == 11); assert(right.answer() == 22) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            for source in ("selective.kova", "qualified.kova"):
                with self.subTest(locked=locked, source=source):
                    self.kova("test", source)

    def test_missing_alias_export(self):
        self.package("alpha", source="pub fn value() -> i64 { return 11 }")
        self.package("beta", source="pub fn answer() -> i64 { return 22 }")
        self.package("app", 'deps: { left: { package: "alpha", path: "../alpha" }, '
                     'right: { package: "beta", path: "../beta" } }')
        self.write("app/missing.kova", "import left.{answer}\nimport right\n"
                   "@test\nfn test_missing() -> void { assert(answer() == 22) }")
        self.kova("test", "missing.kova", error="unresolved identifier `alpha.answer`")

    def test_short_package_collision(self):
        self.package("alpha", source="pub fn value() -> i64 { return 11 }")
        self.package("beta")
        self.write("beta/src/lib.kova", "package other.alpha\npub fn answer() -> i64 { return 22 }")
        self.package("app", 'deps: { alpha: { path: "../alpha" }, beta: { path: "../beta" } }')
        for selection, body in ((".{answer}", "assert(answer() == 22)"),
                                ("", "assert(alpha.answer() == 22)"),
                                (".{answer}", "assert((answer)() == 22)"),
                                (".{answer}", "let f = answer; assert(f() == 22)")):
            with self.subTest(body=body):
                self.write("app/missing.kova", f"import alpha{selection}\nimport beta\n@test\n"
                           f"fn test_missing() -> void {{ {body} }}")
                self.kova("test", "missing.kova", error="unresolved identifier `alpha.answer`")
        self.package("alpha", source="pub fn answer() -> i64 { return 11 }")
        self.write("app/both.kova", "import alpha.{answer}\nimport beta\n@test\n"
                   "fn test_both() -> void { assert(answer() == 11); assert(beta.answer() == 22) }")
        self.kova("test", "both.kova")

    def test_distinct_roots_same_source_package(self):
        self.package("alpha")
        self.package("beta")
        self.write("alpha/src/lib.kova", "package common\npub fn value() -> i64 { return 11 }")
        self.write("beta/src/lib.kova", "package common\npub fn answer() -> i64 { return 22 }")
        self.package("app", 'deps: { alpha: { path: "../alpha" }, beta: { path: "../beta" } }')
        self.write("app/check.kova", "import alpha.{answer}\nimport beta\n@test\n"
                   "fn test_missing() -> void { assert(answer() == 22) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            with self.subTest(locked=locked):
                self.kova("test", "check.kova", error="conflicting owners for source package `common`")

    def test_dependency_suffix_cannot_cross_nested_root(self):
        self.package("app", 'deps: { middle: { path: "../middle" } }')
        self.package("middle", 'deps: { leaf: { path: "src/leaf" } }',
                     "import leaf.{answer}\npub fn via_middle() -> i64 { return answer() }")
        self.write("middle/src/leaf/mod.kova", 'Mod { name: "leaf", version: "0.1.0" }')
        self.write("middle/src/leaf/leaf.kova", "package leaf\npub fn answer() -> i64 { return 7 }")
        self.write("middle/src/helper.kova", "package helper\npub fn value() -> i64 { return 7 }")
        self.write("app/ok.kova", "import middle.{via_middle}\nimport middle.helper.{value}\n"
                   "@test\nfn test_allowed() -> void { assert(via_middle() == value()) }")
        self.write("app/leak.kova", "import middle.leaf.{answer}\n@test\n"
                   "fn test_leak() -> void { assert(answer() == 7) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            self.kova("test", "ok.kova")
            self.kova("test", "leak.kova", error="cannot resolve imported module `middle.leaf`")

    def test_transitive_source_package_fallback(self):
        self.package("leaf")
        self.write("leaf/src/lib.kova", "package utilities\npub fn answer() -> i64 { return 7 }")
        self.package("middle", 'deps: { leaf: { path: "../leaf" } }',
                     "import leaf.{answer}\npub fn via_middle() -> i64 { return answer() }")
        self.package("app", 'deps: { middle: { path: "../middle" } }')
        self.write("app/ok.kova", "import middle.{via_middle}\n@test\n"
                   "fn test_allowed() -> void { assert(via_middle() == 7) }")
        self.write("app/leak.kova", "import middle.{via_middle}\nimport utilities.{answer}\n"
                   "@test\nfn test_leak() -> void { assert(via_middle() == answer()) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            self.kova("test", "ok.kova")
            self.kova("test", "leak.kova", error="cannot resolve imported module `utilities`")

    def test_nested_consumer_local_module(self):
        self.package("app", source="pub fn answer() -> i64 { return 7 }")
        self.write("app/tests/unit/mod.kova", 'Mod { name: "unit", version: "0.1.0", '
                   'deps: { app: { path: "../.." } } }')
        self.write("app/tests/unit/helper.kova", "package helper\npub fn expected() -> i64 { return 7 }")
        self.write("app/tests/unit/check.kova", "import app.{answer}\nimport helper.{expected}\n"
                   "@test\nfn test_local() -> void { assert(answer() == expected()) }")
        self.kova("test", "tests/unit/check.kova")

    def test_nested_transitive_dependency(self):
        self.package("app", 'deps: { middle: { path: "../middle" } }')
        self.package("middle", 'deps: { leaf: { path: "../app/leaf" } }',
                     "import leaf.{answer}\npub fn via_middle() -> i64 { return answer() }")
        self.write("app/leaf/mod.kova", 'Mod { name: "leaf", version: "0.1.0" }')
        self.write("app/leaf/leaf.kova", "package leaf\npub fn answer() -> i64 { return 7 }")
        self.write("app/ok.kova", "import middle.{via_middle}\n@test\n"
                   "fn test_allowed() -> void { assert(via_middle() == 7) }")
        self.write("app/leak.kova", "import middle.{via_middle}\nimport leaf.{answer}\n@test\n"
                   "fn test_leak() -> void { assert(via_middle() == answer()) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            self.kova("test", "ok.kova")
            self.kova("test", "leak.kova", error="cannot resolve imported module `leaf`")

    def check_local(self, fields):
        self.package("helper", source="pub fn answer() -> i64 { return 42 }")
        self.package("app", fields)
        self.write("app/check.kova", "import helper.{answer}\n@test\n"
                   "fn test_local() -> void { assert(answer() == 42) }")
        self.kova("test", "check.kova")

    def test_unlocked_groups(self):
        for group in ("build_deps", "dev_deps"):
            with self.subTest(group=group):
                self.check_local(group + ': { helper: { path: "../helper" } }')

    def test_workspace_inheritance(self):
        self.write("kova.work", 'Workspace { members: ["app"], deps: { helper: { path: "helper" } } }')
        self.check_local("deps: { helper: { workspace: true } }")

    def test_workspace_override(self):
        self.write("kova.work", 'Workspace { members: ["app"], overrides: { helper: "helper" } }')
        self.check_local('deps: { helper: { version: "0.1.0" } }')

    def test_invalid_declaration(self):
        self.package("app", 'deps: { helper: { typo: "../helper" } }')
        self.write("app/helper.kova", "package helper\npub fn answer() -> i64 { return 42 }")
        self.write("app/check.kova", "import helper.{answer}\n@test\n"
                   "fn test_local() -> void { assert(answer() == 42) }")
        self.kova("test", "check.kova", error="unknown dependency field `typo`")
        self.package("app", 'invalid_key: "oops"')
        self.kova("test", "check.kova", error="unknown field `invalid_key`")

    def test_source_named_mod(self):
        self.write("app/mod.kova", "// Mod { }\n\n/* Workspace { } */\npackage app\n"
                   "struct Model { value: i64 }\nstruct WorkspaceState { model: Model }\n"
                   'pub fn label() -> String { return "Mod and Workspace" }\n@test\n'
                   'fn test_source() -> void { assert(label() == "Mod and Workspace") }')
        self.kova("test", "mod.kova")

    def test_dependency_source_mod_imports_sibling(self):
        self.package("app", 'deps: { provider: { path: "../provider" } }')
        self.package("provider", 'entry: "src/mod.kova"')
        self.write("provider/src/mod.kova", "package provider\nimport helper.{value}\n"
                   "pub fn answer() -> i64 { return value() }")
        self.write("provider/src/helper.kova", "package helper\npub fn value() -> i64 { return 42 }")
        self.write("app/check.kova", "import provider.{answer}\n@test\n"
                   "fn test_sibling() -> void { assert(answer() == 42) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            with self.subTest(locked=locked):
                self.kova("test", "check.kova")

    def test_source_leading_declarations(self):
        self.write("app/helper.kova", "package helper\npub fn value() -> i64 { return 42 }")
        for declaration in ("@no_suspend\nfn helper() -> void {}",
                            "let value: i64 = 42",
                            'extern "C" fn keel_rt_audit_live_bytes() -> i64',
                            "comptime fn value() -> i64 { return 42 }",
                            "lazy import helper.{value}",
                            'test "leading test" { assert(true) }',
                            'bench "leading bench" {}'):
            with self.subTest(declaration=declaration):
                self.write("app/mod.kova", "/* Mod {} */\n" + declaration +
                           "\n@test\nfn test_source() -> void { assert(true) }")
                self.kova("test", "mod.kova")

    def test_standalone_fingerprint(self):
        legacy = "fingerprint: 0x0123456789abcdef, "
        self.package("app", legacy + "deps: .{}")
        self.write("app/check.kova", "@test\nfn test_local() -> void { assert(true) }")
        self.kova("test", "check.kova")
        self.package("app", legacy + 'dev_deps: { helper: { path: "../helper" } }')
        self.kova("test", "check.kova", error="fingerprint checksum mismatch")

    def test_warm_build_dependency_entry_change(self):
        self.package("app", 'deps: { provider: { path: "../provider" } }')
        self.write("app/main.kova", "import provider.{value}\nfn main() -> void { println(value()) }")
        for name in ("first", "other"):
            self.write(f"provider/{name}/lib.kova", "package provider\n"
                       f'pub fn value() -> String {{ return "{name}" }}')
        self.package("provider", 'entry: "first/lib.kova"')
        self.kova("build", "main.kova", "-o", "demo")

        def rebuild_and_run():
            self.kova("build", "main.kova", "-o", "demo")
            return subprocess.check_output([self.root / "app/demo"], timeout=300, encoding="utf-8").strip()

        self.assertEqual(rebuild_and_run(), "first")
        self.package("provider", 'entry: "other/lib.kova"')
        self.assertEqual(rebuild_and_run(), "other")

    def test_missing_entry_is_terminal(self):
        self.package("app", 'deps: { local: { package: "provider", path: "../provider" } }')
        self.package("provider")
        fallback = "package local\npub fn answer() -> i64 { return 1 }"
        self.write("app/local.kova", fallback)
        self.write("app/.kova-cache/other/local.kova", fallback)
        self.write("app/check.kova", "import local.{answer}\n@test\n"
                   "fn test_entry() -> void { assert(answer() == 1) }")
        diagnostic = "cannot resolve imported module `local` from dependency `provider`"
        self.kova("test", "check.kova", error=diagnostic)
        self.package("provider", 'entry: "code/start.kova"', "pub fn answer() -> i64 { return 0 }")
        self.kova("test", "check.kova", error=diagnostic)
        self.write("provider/code/start.kova", "package provider\npub fn answer() -> i64 { return 1 }")
        self.kova("test", "check.kova")
        self.package("provider", 'entry: "../app/local.kova"')
        self.kova("test", "check.kova", error=diagnostic)


if __name__ == "__main__":
    unittest.main()
