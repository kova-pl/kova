"""Unit regressions for the external std import gate."""

from pathlib import Path
import tempfile
import unittest

from test_std_external_import_gate import discover_packages, verify_dependencies


class PackageDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, relative, source):
        path = self.root / "std" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    def test_indented_package_after_comments_is_discovered(self):
        self.write("sample/sample.kova", """
    // Package documentation.
    /* Outer comment.
package std.decoy
       /* Nested comment. */
    */
    package std.shared
pub fn example() -> i64 { return 0 }
""")
        self.write("flat.kova", "  package std.flat\npub type Value = i64\n")
        self.write("internal/private.kova", "no public package declaration needed")
        self.assertEqual(discover_packages(self.root), {
            "std.sample": {"example"},
            "std.shared": {"example"},
            "std.flat": {"Value"},
        })

    def test_recipe_examples_and_internal_declarations_are_not_public_exports(self):
        self.write("recipes/example.kova", "package main\npub fn snippet() {}\n")
        self.write("mem/buffer.kova", "package std.mem.buffer\n"
                   "pub const PUBLIC: i64 = 1\n@internal\n@no_suspend\npub fn hidden() {}\n")
        self.assertEqual(discover_packages(self.root), {"std.mem.buffer": {"PUBLIC"}})

    def test_unrecognized_public_source_fails_discovery(self):
        self.write("good/good.kova", "package std.good\npub type Value = i64\n")
        for relative in ("bad.kova", "nested/bad/bad.kova"):
            with self.subTest(relative=relative):
                self.write(relative, "/*\npackage std.decoy\n*/\npub type Value = i64\n")
                with self.assertRaisesRegex(ValueError, f"std/{relative} has no recognized"):
                    discover_packages(self.root)
                (self.root / "std" / relative).unlink()

    def test_reference_requires_discovered_implementation(self):
        reference = "sync/rwlock/rwlock_reference.kova"
        self.write(reference, "// Keel public API reference for a lock.\n")
        with self.assertRaisesRegex(ValueError, "has no discovered implementation"):
            discover_packages(self.root)
        self.write("sync/rwlock/rwlock.kova", "package std.sync.rwlock\npub type Lock = i64\n")
        self.assertEqual(discover_packages(self.root), {"std.sync.rwlock": {"Lock"}})


class DependencyContainmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.checkout = Path(temp.name).resolve()
        self.distribution = self.checkout / "staged #$ distribution"
        self.entry = self.write(self.distribution / "consumer" / "main.kova")
        self.standard = self.write(self.distribution / "std" / "sample.kova")
        self.depfile = self.distribution / "build.d"

    def write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def write_trace(self, *paths):
        escaped = [
            path.as_posix().replace("$", "$$").replace(" ", r"\ ").replace("#", r"\#")
            for path in paths
        ]
        self.depfile.write_text("main.o: " + " ".join(escaped) + "\n", encoding="utf-8")

    def test_rejects_ambient_checkout_dependency(self):
        ambient = self.write(self.checkout / "x" / "ambient.kova")
        self.write_trace(self.entry, self.standard)
        verify_dependencies(self.depfile, self.distribution, self.entry)
        self.write_trace(self.entry, self.standard, ambient)
        with self.assertRaisesRegex(ValueError, "dependency outside staged distribution.*ambient"):
            verify_dependencies(self.depfile, self.distribution, self.entry)

    def test_rejects_missing_or_incomplete_trace(self):
        with self.assertRaises(FileNotFoundError):
            verify_dependencies(self.depfile, self.distribution, self.entry)
        self.write_trace(self.entry)
        with self.assertRaisesRegex(ValueError, "missing the consumer or staged std sources"):
            verify_dependencies(self.depfile, self.distribution, self.entry)


if __name__ == "__main__":
    unittest.main()
