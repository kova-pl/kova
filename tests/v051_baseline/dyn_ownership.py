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
    def compile_case(self, body, error=None, extra="", program_text=READER, drops=1):
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "main.kova"
            program.write_text(program_text + extra + "\nfn main() -> i64 {\n" + body + "\n}\n")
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
            self.assertEqual(output.stdout.splitlines(), ["drop 42"] * drops)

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
            "let x = make()\nreturn (move x).read()",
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

    def test_print_is_synchronous_but_impure(self):
        output = 'fn echo() { println("drop 42") }'
        self.compile_case("echo()\nreturn 42", program_text="@no_suspend\n" + output)
        self.compile_case("echo()\nreturn 42", "E0209", program_text="@pure\n" + output)

    def test_synchronous_cleanup(self):
        for primitive in ["keel_coro_yield", "unknown_foreign"]:
            with self.subTest(primitive=primitive):
                source = f'extern "C" fn {primitive}()\nfn pause() {{ unsafe {{ {primitive}() }} }}\n'
                source += READER.replace('println(f"drop {self.n}")', "pause()")
                self.compile_case("let x = make()\nreturn inspect(x)", "E0220", program_text=source)

    def test_vec_cleanup_and_pattern_loan(self):
        source = "import std.collections.{Vec}\n" + READER
        body = """let mut v = Vec[dyn Reader].new()
defer v.drop()
let x = make()
v.push(move x)
v.push(make())
"""
        match = "return match item { Some(y) => inspect(y), None => 1 }"
        self.compile_case(body + "let item = v.remove(0)\n" + match,
                          program_text=source, drops=2)
        for tail, code in [
            (match.replace("item", "v.remove(0)"), "E0713"),
            ("let item = v.remove(0)\n" + match.replace("item", "move item"), "E0713"),
            ("let y = v.index_get(0)\nreturn inspect(y)", "E0713"),
            ("return inspect(x)", "E0208"),
        ]:
            with self.subTest(tail=tail):
                self.compile_case(body + tail, code, program_text=source)

    def test_consumption_ends_access(self):
        self.compile_case("let x = make()\nlet n = consume(move x)\nreturn inspect(x)", "E0208")


if __name__ == "__main__":
    unittest.main()
