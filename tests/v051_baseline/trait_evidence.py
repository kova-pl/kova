"""Exercise conditional implementation evidence before method specialization."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cases import CONDITIONAL


COMPILER = Path(sys.argv.pop(1)).resolve()
WRAPPED = "Wrapper[Reading] { item: Reading { n: 42 } }"


class Evidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def check(self, program, error=None):
        source = self.root / "consumer.kova"
        source.write_text(program)
        binary = self.root / "consumer"
        args = ["check", source] if error else ["build", source, "-o", binary]
        result = subprocess.run([COMPILER, *args], capture_output=True, text=True, timeout=45)
        if error:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(subprocess.run([binary], timeout=10).returncode, 42)

    def pair(self, declarations, value=WRAPPED, error="E0210"):
        program = CONDITIONAL + declarations + "\nfn main() -> i64 { return accept(" + value + ") }\n"
        self.check(program)
        self.check(program.replace(value, value.replace("Reading", "Opaque")), error)

    def test_nested_without_method_demand(self):
        self.pair("fn accept[T: Read](x: T) -> i64 { return 42 }",
                  "Wrapper[Wrapper[Reading]] { item: " + WRAPPED + " }")

    def test_dyn(self):
        self.pair("fn accept(x: dyn Read) -> i64 { return x.read() }", error="E0881")

    def test_associated_constraint(self):
        self.pair("""
trait Source { type Item: Read }
impl[T] Source for Wrapper[T] { type Item = T }
fn accept[T: Source](x: T) -> i64 { return 42 }
""")

    def test_capability_evidence(self):
        for contract in [
            "trait Marker {}\nimpl[T: Copy] Marker for Wrapper[T] {}",
            "trait Marker { type Item: Copy }\nimpl[T] Marker for Wrapper[T] { type Item = T }",
        ]:
            source = "struct Wrapper[T] { item: T }\n" + contract + """
fn accept[T: Marker](x: T) -> i64 { return 42 }
fn main() -> i64 { return accept(Wrapper[i64] { item: 42 }) }
"""
            self.check(source)
            self.check(source.replace("Wrapper[i64] { item: 42 }", 'Wrapper[String] { item: "x" }'), "E0210")

    def test_cycle_not_evidence(self):
        self.check(CONDITIONAL + """
trait Cycle { type Item: Cycle }
impl[T] Cycle for Wrapper[T] { type Item = Wrapper[T] }
fn accept[T: Cycle](x: T) -> i64 { return 42 }
fn main() -> i64 { return accept(""" + WRAPPED + ") }\n", "E0210")


if __name__ == "__main__":
    unittest.main()
