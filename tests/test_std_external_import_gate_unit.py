"""Unit regressions for the external std import gate."""

from pathlib import Path
import tempfile
import unittest

from test_std_external_import_gate import discover_packages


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
        self.write("sample/sample.keel", """
    // Package documentation.
    /* Outer comment.
package std.decoy
       /* Nested comment. */
    */
    package std.shared
pub fn example() -> i64 { return 0 }
""")
        self.write("flat.kova", "  package std.flat\npub type Value = i64\n")
        self.write("internal/private.keel", "no public package declaration needed")
        self.assertEqual(discover_packages(self.root), {
            "std.sample": {"example"},
            "std.shared": {"example"},
            "std.flat": {"Value"},
        })

    def test_unrecognized_public_source_fails_discovery(self):
        self.write("good/good.keel", "package std.good\npub type Value = i64\n")
        for relative in ("bad.kova", "nested/bad/bad.keel"):
            with self.subTest(relative=relative):
                self.write(relative, "/*\npackage std.decoy\n*/\npub type Value = i64\n")
                with self.assertRaisesRegex(ValueError, f"std/{relative} has no recognized"):
                    discover_packages(self.root)
                (self.root / "std" / relative).unlink()

    def test_reference_requires_discovered_implementation(self):
        reference = "sync/rwlock/rwlock.kova"
        self.write(reference, "// Keel public API reference for a lock.\n")
        with self.assertRaisesRegex(ValueError, "has no discovered implementation"):
            discover_packages(self.root)
        self.write("sync/rwlock/rwlock.keel", "package std.sync.rwlock\npub type Lock = i64\n")
        self.assertEqual(discover_packages(self.root), {"std.sync.rwlock": {"Lock"}})


if __name__ == "__main__":
    unittest.main()
