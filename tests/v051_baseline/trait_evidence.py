"""Exercise conditional implementation evidence before method specialization."""

import json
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

    def emit_provider(self, contract):
        source = self.root / "upstream.kova"
        source.write_text("""package upstream
pub trait Read {}
pub trait Write {}
pub struct Wrapper[T] { pub item: T }
pub struct Reading { pub n: i64 }
pub struct Opaque { pub n: i64 }
impl Read for Reading {}
""" + contract + "\n")
        result = subprocess.run([COMPILER, "check", source, "--emit-bmeta"],
                                text=True, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        source.unlink()
        (self.root / "upstream.bmeta").write_text(result.stdout)
        return json.loads(result.stdout)["summary"]

    def test_imported_evidence(self):
        for contract in [
            "pub trait Source {}\nimpl[T: Read] Source for Wrapper[T] {}",
            "pub trait Source { type Item: Read }\nimpl[T] Source for Wrapper[T] { type Item = T }",
            "pub trait Source { type Item: Read }\nimpl[T: Read] Read for Wrapper[T] {}\n"
            "impl[T] Source for Wrapper[T] { type Item = Wrapper[T] }",
        ]:
            summary = self.emit_provider(contract)
            self.assertIn("impl_evidence_v1", summary["required_extensions"])
            program = """package downstream
import upstream.{Read, Source, Reading, Opaque, Wrapper}
fn accept[T: Source](x: T) -> i64 { return 42 }
fn main() -> i64 { return accept(""" + WRAPPED + ") }\n"
            self.check(program)
            self.check(program.replace(WRAPPED, WRAPPED.replace("Reading", "Opaque")), "E0210")

    def test_damaged_imported_evidence(self):
        self.emit_provider("impl[T: Read] Read for Wrapper[T] {}")
        path = self.root / "upstream.bmeta"
        doc = json.loads(path.read_text())
        record = next(row for row in doc["summary"]["impls"] if "impl_evidence" in row)
        record["impl_evidence"][0][0].clear()
        path.write_text(json.dumps(doc))
        self.check("""package downstream
import upstream.{Read, Opaque, Wrapper}
fn accept[T: Read](x: T) -> i64 { return 42 }
fn main() -> i64 { return accept(Wrapper[Opaque] { item: Opaque { n: 42 } }) }
""", "E0891")

    def test_evidence_fingerprint(self):
        def summary(bound, param):
            return self.emit_provider(
                f"impl[{param}: {bound}] Read for Wrapper[{param}] {{}}")
        first = summary("Read", "T")
        renamed = summary("Read", "U")
        changed = summary("Write", "T")
        self.assertEqual(first["impls"], renamed["impls"])
        self.assertNotEqual(first["bmeta_layers"]["l1_public_contract"],
                            changed["bmeta_layers"]["l1_public_contract"])
        self.assertEqual([item["canonical_key"] for item in first["impls"]],
                         [item["canonical_key"] for item in changed["impls"]])

    def test_associated_equality(self):
        prelude = """
trait Source { type Item }
struct Slot[T] { item: T }
impl[T] Source for Slot[T] { type Item = T }
fn accept[T: Source[Item = i64]](x: T) -> i64 { return 42 }
"""
        program = prelude + "fn main() -> i64 { return accept(Slot[i64] { item: 42 }) }\n"
        self.check(program)
        self.check(program.replace("Slot[i64] { item: 42 }", "Slot[bool] { item: true }"), "E0210")
        self.check(program.replace("Item = i64", "Missing = i64"), "E0883")

    def test_imported_equality(self):
        self.emit_provider("""
pub trait Source { type Item }
impl[T] Source for Wrapper[T] { type Item = T }
pub struct Outer[T] { pub value: T }
impl[T: Source[Item = i64]] Read for Outer[T] {}
""")
        for bound, value in [
            ("Source[Item = i64]", "Wrapper[i64] { item: 42 }"),
            ("Read", "Outer[Wrapper[i64]] { value: Wrapper[i64] { item: 42 } }"),
        ]:
            program = """package downstream
import upstream.{Read, Source, Wrapper, Outer}
fn accept[T: REQUIRED](x: T) -> i64 { return 42 }
fn main() -> i64 { return accept(VALUE) }
""".replace("REQUIRED", bound)
            self.check(program.replace("VALUE", value))
            self.check(program.replace("VALUE", value.replace("i64", "bool").replace("42", "true")), "E0210")

    def test_unused_unknown_bound(self):
        for declaration in (
            "impl[T: Missing] Read for Wrapper[T] {}",
            "fn unused[T: Read + Missing](x: T) -> i64 { return 42 }",
        ):
            self.check("trait Read {}\nstruct Wrapper[T] { x: T }\n" + declaration +
                       "\nfn main() -> i64 { return 42 }\n", "E0210")

    def test_cycle_not_evidence(self):
        self.check(CONDITIONAL + """
trait Cycle { type Item: Cycle }
impl[T] Cycle for Wrapper[T] { type Item = Wrapper[T] }
fn accept[T: Cycle](x: T) -> i64 { return 42 }
fn main() -> i64 { return accept(""" + WRAPPED + ") }\n", "E0210")


if __name__ == "__main__":
    unittest.main()
