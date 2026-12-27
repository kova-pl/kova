"""KOV-2142 assignment reservations and observable cleanup order."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
HEADER = """
@unique
struct Tracked { id: i64 }
impl Drop for Tracked {
    fn drop(move self) { println(f"drop {self.id}") }
}
struct Inner { value: Tracked }
struct Outer { inner: Inner, sibling: Tracked }
struct Pair { first: Tracked, second: Tracked }
fn replacement(id: i64) -> Tracked {
    println(f"rhs {id}")
    return Tracked { id: id }
}
fn transform(move x: Tracked) -> Tracked { return move x }
fn inspect(x: Tracked) -> Tracked { return replacement(x.id + 1) }
fn consume(move x: Tracked) { println(f"consume {x.id}") }
fn from_pair(move p: Pair) -> Tracked { return replacement(p.first.id) }
fn mutate(mut p: Pair) -> Tracked { p.second.id = 4; return replacement(3) }
fn index() -> i64 { println("index"); return 0 }
fn change(mut a: [1]i64) -> i64 { a[0] = 5; return 0 }
"""
X = "let mut x = Tracked { id: 1 }\n"
PAIR = "let mut p = Pair { first: Tracked { id: 1 }, second: Tracked { id: 9 } }\n"


def main(body):
    return HEADER + "\nfn main() -> i64 {\n" + body + "\nreturn 0\n}\n"


class Replacement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.source = self.tmp / "replace.kova"
        self.env = dict(os.environ, KOVA_NO_CACHE="1", KEEL_NO_CACHE="1")
        for prefix in ("KOVA", "KEEL"):
            self.env[prefix + "_SOURCE_ROOT"] = str(ROOT)
            self.env[prefix + "_STD_DIR"] = str(ROOT / "std")

    def invoke(self, *args, success=True):
        result = subprocess.run(args, env=self.env, cwd=ROOT, timeout=240,
                                capture_output=True, text=True)
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_conflicts(self):
        cases = [
            (X + "x = transform(move x)", "E0944"),
            (PAIR + "p.first = transform(move p.first)", "E0944"),
            (PAIR + "p.first = from_pair(move p)", "E0944"),
            (PAIR + "p.first = mutate(mut p)", "E0944"),
            (X + "let mut cb = || { x = replacement(2); return replacement(3) }\nx = cb()", "E0944"),
            (X + "x = { x = replacement(2); replacement(3) }", "E0944"),
            ("let mut a = [1]\na[change(mut a)] = 2", "E0944"),
            ("let mut a = [Tracked { id: 1 }]\nlet y = move a[0]", "E0713"),
            ("let mut a = [Tracked { id: 1 }]\na[0] = move a[0]", "E0713"),
            (X + "let y = Tracked { id: 9 }\nx = transform(move y)\nconsume(move y)", "E0208"),
            (PAIR + "let y = move p\np.first = replacement(2)", "E0208"),
            ("let x = Tracked { id: 1 }\nx.id = 2", "E0203"),
        ]
        for body, code in cases:
            self.source.write_text(main(body))
            for opt in ("--opt=0", "--opt=2"):
                with self.subTest(body=body, opt=opt):
                    result = self.invoke(KOVA, "check", self.source, opt, success=False)
                    output = result.stderr + result.stdout
                    self.assertNotEqual(result.returncode, 0, output)
                    codes = set(re.findall(r"E\d{4}", output))
                    self.assertIn(code, codes, output)
                    if code == "E0713":
                        self.assertEqual(codes, {code}, output)
                    if code == "E0944":
                        self.assertIn("separate statement", output)

    def test_scalar_index(self):
        self.source.write_text(main("""
            let mut a = [1]
            a[index()] = { println("rhs"); 42 }
            println(f"stored {a[0]}")
            a[index()] += 1
            println(f"updated {a[0]}")
        """))
        result = self.invoke(KOVA, "run", self.source, "--verify-llvm")
        self.assertEqual(result.stdout.splitlines(), ["index", "rhs", "stored 42", "index", "updated 43"])

    def test_bounds(self):
        self.source.write_text(main("""
            let mut a = [1]
            a[index() + 2] = { println("unexpected rhs"); 42 }
        """))
        exe = self.tmp / "bounds"
        self.invoke(KOVA, "build", self.source, "--opt=0", "--verify-llvm", "-o", exe)
        result = self.invoke(exe, success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unexpected rhs", result.stdout)

    def test_observations(self):
        self.source.write_text(main(X + """
            x = inspect(x)
            let read = || { return replacement(x.id) }
            x = read()
            let mut y: i64 = 4
            let mut cb = || { y += 1; return replacement(y) }
            x = cb()
        """))
        self.invoke(KOVA, "check", self.source)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        KOVA = Path(sys.argv.pop(1)).resolve()
    unittest.main()
