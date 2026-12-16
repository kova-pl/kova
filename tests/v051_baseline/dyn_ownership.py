"""Native and rejection cases for borrowed versus consuming dyn calls."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


COMPILER = Path(sys.argv.pop(1)).resolve()
READER = """trait Reader { fn read(self) -> i64 }
@unique
struct Resource { n: i64 }
impl Reader for Resource { fn read(self) -> i64 { return self.n } }
impl Drop for Resource { fn drop(move self) { println(f"drop {self.n}") } }
@io
fn make() -> dyn Reader { return Resource { n: 42 } }
fn inspect(x: dyn Reader) -> i64 { return x.read() }
fn consume(move x: dyn Reader) -> i64 { return x.read() }
"""


class DynOwnership(unittest.TestCase):
    def compile_case(self, body, error=None, extra=""):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "main.kova"
            program.write_text(READER + extra + "\nfn main() -> i64 {\n" + body + "\n}\n")
            binary = program.with_suffix("")
            args = ["check", program] if error else ["build", program, "-o", binary]
            result = subprocess.run([COMPILER, *args], capture_output=True, text=True, timeout=45)
            if error:
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(error, result.stderr)
                return
            self.assertEqual(result.returncode, 0, result.stderr)
            output = subprocess.run([binary], capture_output=True, text=True, timeout=10)
            self.assertEqual(output.returncode, 42, output.stderr)
            self.assertEqual(output.stdout.splitlines(), ["drop 42"])

    def test_one_owner(self):
        for body in [
            "let x = make()\nassert_eq(inspect(x), 42)\nreturn inspect(x)",
            "let x = make()\nassert_eq(inspect(x), 42)\nreturn consume(move x)",
            "let x = Resource { n: 42 }\nlet y: dyn Reader = move x\nreturn inspect(y)",
            "return consume(make())",
            "return consume(Resource { n: 42 })",
            "make()\nreturn 42",
            "let _ = make()\nreturn 42",
        ]:
            with self.subTest(body=body):
                self.compile_case(body)

    def test_borrow_requires_owner(self):
        for body in [
            "return make().read()",
            "return inspect(make())",
            "return inspect(Resource { n: 42 })",
            "let x = make()\nreturn inspect(move x)",
            "let x = make()\nlet y = x\nreturn inspect(y)",
        ]:
            with self.subTest(body=body):
                self.compile_case(body, "E0713")

    def test_borrow_cannot_escape(self):
        self.compile_case("let x = make()\nlet y = steal(x)\nreturn inspect(y)", "E0713",
                          "fn steal(x: dyn Reader) -> dyn Reader { return move x }")

    def test_consumption_ends_access(self):
        self.compile_case("let x = make()\nlet n = consume(move x)\nreturn inspect(x)", "E0208")


if __name__ == "__main__":
    unittest.main()
