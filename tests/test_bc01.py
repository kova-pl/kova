"""Stage-1 package import and artifact conformance."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


KOVA = Path(sys.argv.pop(1)).resolve()
ENV = dict(os.environ, KEEL_NO_CACHE="1", KEEL_FRONTEND_CACHE="0")


class PackageConformance(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="kova-bc01-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def source(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def kova(self, *args, error=None):
        result = subprocess.run(
            [KOVA, *args], cwd=self.root, env=ENV,
            text=True, capture_output=True, timeout=120,
        )
        if error is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
        return result

    def test_file_local_import_and_same_package_visibility(self):
        self.source("dep.keel", "@qualified_imports\npackage dep\npub fn parse() -> i64 { return 41 }\n")
        self.source("main.keel", """\
@qualified_imports
package app
import dep as input
fn main() { print_i64(input.parse() + one()) }
""")
        sibling = self.source("helper.keel", "package app\nfn one() -> i64 { return 1 }\n")
        self.assertEqual(self.kova("run", "main.keel").stdout.strip(), "42")
        sibling.write_text("package app\nfn one() -> i64 { return input.parse() }\n")
        self.kova("check", "main.keel", error="undefined")
        sibling.write_text("package app\nfn one() -> i64 { return parse() }\n")
        self.kova("check", "main.keel", error="undefined function")

    def test_duplicate_import_bindings_require_alias_at_import(self):
        self.source("a/dep.keel", "package a.dep\npub fn first() -> i64 { return 1 }\n")
        self.source("b/dep.keel", "package b.dep\npub fn second() -> i64 { return 2 }\n")
        text = """\
@qualified_imports
package app
import a.dep
import b.dep
fn main() { print_i64(dep.first() + other.second()) }
"""
        self.source("main.keel", text)
        error = self.kova("check", "main.keel", error="use `as`").stderr
        self.assertIn("main.keel:4:1:", error)
        self.source("main.keel", text.replace("import b.dep", "import b.dep as other"))
        self.assertEqual(self.kova("run", "main.keel").stdout.strip(), "3")
        self.source("helper.keel", "package app\nfn dep() -> i64 { return 3 }\n")
        self.kova("check", "main.keel", error="conflicts with a same-package declaration")

    def test_selective_types_traits_and_enum_constructors(self):
        self.source("dep.keel", """\
@qualified_imports
package dep
pub trait Measure { fn measure(self) -> i64 }
pub enum Choice { Number(i64) }
pub struct Value { pub number: i64 }
impl Measure for Value { fn measure(self) -> i64 { return self.number } }
""")
        source = """\
@qualified_imports
package app
import dep.{Value as V, Measure as M, Choice.Number as Num}
fn main() {
    let value = V { number: 7 }
    let choice = Num(value.measure())
}
"""
        self.source("main.keel", source)
        self.kova("check", "main.keel")
        self.source("main.keel", source.replace("dep.{Value as V, Measure as M, Choice.Number as Num}", "dep.*"))
        self.kova("check", "main.keel", error="wildcard imports")


if __name__ == "__main__":
    unittest.main()
