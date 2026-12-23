# verify_cmd: KOVA=./build/kova python3 -B tests/cli/test_vec_inference.py
"""Release-mode generic method resolution and diagnostics."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get("KOVA", ROOT / "build/kova")


class VecInferenceTests(unittest.TestCase):
    def build(self, source, output):
        return subprocess.run(
            [COMPILER, "build", source, "--release", "--obs=off", "-o", output],
            cwd=ROOT, timeout=280, capture_output=True, text=True,
            env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT),
                     KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std")),
        )

    def test_inferred_element_types(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "inferred"
            result = self.build(ROOT / "tests/fixtures/vec_inferred.kova", binary)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            subprocess.run([binary], check=True, timeout=30)

    def test_missing_or_conflicting_constraints(self):
        for body, message in (("v.len()", "cannot infer type arguments"),
                              ('v.push(1)\n    v.push("text")', "argument 1 of method `push`")):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "invalid.kova"
                source.write_text("import std.collections\nfn main() {\n"
                                  "    let mut v = Vec.new()\n    " + body + "\n}\n")
                result = self.build(source, Path(directory) / "invalid")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stdout + result.stderr)

    def test_deferred_trait_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "bounds.kova"
            source.write_text("""trait Step { fn step(self) -> i64 }
struct Missing {}
struct Holder[T] { count: i64 }
impl[T: Step] Holder[T] {
    fn new() -> Holder[T] { return Holder[T] { count: 0 } }
    fn size(self) -> i64 { return self.count }
}
fn consume(value: Holder[Missing]) {}
fn main() {
    let value = Holder.new()
    let count = value.size()
    consume(value)
}
""")
            result = self.build(source, Path(directory) / "bounds")
            self.assertNotEqual(result.returncode, 0)
            diagnostics = result.stdout + result.stderr
            for name in ("new", "size"):
                self.assertRegex(diagnostics, rf"E0210.*Missing.*Step.*`{name}`")

    def test_missing_method_diagnosed_before_lowering(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "missing.kova"
            source.write_text("""import std.collections
fn main() {
    let head = Vec[u32].new()
    let links = Vec[i64].new()
    head.destroy()
    links.destroy()
}
""")
            result = self.build(source, Path(directory) / "missing")
            self.assertNotEqual(result.returncode, 0)
            diagnostics = result.stdout + result.stderr
            self.assertIn("no method `destroy`", diagnostics)
            self.assertNotIn("$unresolved_call", diagnostics)


if __name__ == "__main__":
    unittest.main()
