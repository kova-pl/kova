import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/migrate_v05_drop.py"


class DropMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "owner.kova"

    def invoke(self, mode, *paths, expected=0):
        run = subprocess.run([sys.executable, SCRIPT, mode, *paths],
                             capture_output=True, text=True, timeout=240)
        self.assertEqual(run.returncode, expected, run.stderr)
        return run.stdout

    def test_check_apply_and_repeat(self):
        source = '''@unique
struct Ticket { id: i64 }
impl Ticket {
    /// Release it.
    @no_alloc
    pub fn destroy(move self) {
        // }
        if self.id > 0 { println("}") }
    }

    fn read(self) -> i64 { return self.id }
}
fn release(move t: Ticket) { t.destroy() }
'''
        self.file.write_text(source)
        report = self.invoke("--check", self.file, expected=1)
        self.assertIn("review .destroy()", report)
        self.assertEqual(self.file.read_text(), source)
        self.invoke("--apply", self.file)
        migrated = self.file.read_text()
        self.assertIn("impl Drop for Ticket {\n    /// Release it.\n    @no_alloc\n"
                      "    fn drop(move self) -> void {", migrated)
        self.assertIn('if self.id > 0 { println("}") }', migrated)
        self.assertIn("impl Ticket {\n    fn read", migrated)
        self.assertNotIn("fn destroy", migrated)
        self.invoke("--check", self.root)
        self.invoke("--apply", self.root)
        self.assertEqual(self.file.read_text(), migrated)

    def test_generic_sibling_and_cfg(self):
        self.file.write_text("package example\n@unique\nstruct Box[T] { value: T }\n")
        methods = self.root / "methods.kova"
        methods.write_text('''package example
@cfg(target_family: "native")
impl[T] Box[T] {
    fn get(self) -> T { return self.value }
    fn destroy(move self) -> void { cleanup(self.value) }
}
''')
        self.invoke("--apply", self.root, methods)
        self.assertIn('@cfg(target_family: "native")\nimpl[T] Drop for Box[T] {',
                      methods.read_text())
        self.assertEqual(methods.read_text().count("cleanup(self.value)"), 1)

    def test_skip_manual_linear_and_existing(self):
        source = '''struct Arena {}
impl Arena { pub fn destroy(self) {} }
struct Manual {}
impl Manual { fn destroy(move self) {} }
@unique @must_use("consume") struct Permit {}
impl Permit { fn destroy(move self) {} }
@unique struct Owner {}
impl Drop for Owner { fn drop(move self) {} }
impl Owner { fn destroy(move self) {} }
// @unique struct Other {}
impl Other { fn destroy(move self) {} }
fn text() { println("a.destroy()") }
'''
        self.file.write_text(source)
        self.assertEqual(self.invoke("--check", self.file), "")
        self.invoke("--apply", self.file)
        self.assertEqual(self.file.read_text(), source)
