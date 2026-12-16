"""Production CFG behavior for ordinary and closure bodies."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

PAIR = """import std.collections.{Vec}
struct Pair[T] { first: T, second: T }
fn swap[T](move p: Pair[T]) -> Pair[T] {
    return Pair[T]{ first: move p.second, second: move p.first }
}
fn main() {
    let mut a = Vec[i64].new()
    let mut b = Vec[i64].new()
    a.push(17)
    b.push(42)
    let pair = Pair[Vec[i64]]{ first: move a, second: move b }
    let values = swap(move pair)
    let used = move values.second
    assert_eq(used[0], 17)
    used.drop()
    let kept = move values.first
    assert_eq(kept[0], 42)
    kept.drop()
}
"""


class MoveLivenessTests(unittest.TestCase):
    def invoke(self, command, text, error=None):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "main.kova"
            path.write_text(text)
            result = subprocess.run(
                [COMPILER, command, path], cwd=work, capture_output=True, text=True, timeout=180,
                env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"),
                         KOVA_STD_DIR=str(ROOT / "std"), KEEL_FRONTEND_CACHE="0"),
            )
            output = result.stdout + result.stderr
            if error is None:
                self.assertEqual(result.returncode, 0, output)
            else:
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn(error, output)

    def test_sibling_fields_survive_a_partial_move(self):
        self.invoke("run", PAIR)

    def test_partial_move_rejects_overlapping_access(self):
        for old, new in (
            ("move values.first", "move values.second"),
            ("move values.first", "swap(move values).first"),
            ("move p.first", "move p.second"),
        ):
            with self.subTest(replacement=new):
                self.invoke("check", PAIR.replace(old, new), "E0208")

    def test_partial_move_at_branch_join(self):
        body = PAIR.replace("fn main()", "fn consume(flag: bool)").replace(
            "let used = move values.second", "if flag { let used = move values.second"
        ).replace("used.drop()", "used.drop() }")
        body += "fn main() { consume(true); consume(false) }\n"
        self.invoke("run", body)
        self.invoke("check", body.replace("move values.first", "move values.second"), "E0208")

    def test_reborrow_freezes_parent_until_reachable_use(self):
        for closure in (False, True):
            with self.subTest(closure=closure):
                head = "import std.collections.{Vec}\nfn main() {\n"
                tail = "}\n"
                if closure:
                    head += "let work: fn(i64) -> i64 = |seed: i64| {\n"
                    tail = "return seed\n}\nassert_eq(work(7), 7)\n}\n"
                start = head + """
    let mut owner = Vec[i64].new()
    owner.push(42)
    let mut parent = owner.as_mut_slice()
    let child = parent
"""
                use = "assert_eq(child[0], 42)\n"
                write = "parent[0] = 7\n"
                self.invoke("run", start + use + write + tail)
                self.invoke("check", start + write + use + tail, "E0712")
                self.invoke("check", start + "let nested = child\n" + write +
                            "assert_eq(nested[0], 42)\n" + tail, "E0712")
                self.invoke("check", start + "defer { " + use + " }\n" + write + tail, "E0712")

    def test_reborrow_branch_and_loop(self):
        source = """import std.collections.{Vec}
fn change(flag: bool) {
    let mut owner = Vec[i64].new()
    owner.push(42)
    let mut parent = owner.as_mut_slice()
    let child = parent
    if flag { parent[0] = 7 } else { assert_eq(child[0], 42) }
}
fn main() { change(true); change(false) }
"""
        self.invoke("run", source)
        self.invoke("check", source.replace("else {", "\n    {"), "E0712")
        self.invoke("check", source.replace(
            "if flag { parent[0] = 7 } else { assert_eq(child[0], 42) }",
            "for i in 0..2 { assert_eq(child[0], 42); parent[0] = i }"
        ), "E0712")

    def test_overwriting_holder_kills_only_the_old_definition(self):
        source = """fn change(parent: []mut i64, other: []mut i64) {
    let mut child = parent
    assert_eq(child[0], 42)
    child = other
    parent[0] = 7
    assert_eq(child[0], 17)
}
fn main() {
    let a: []mut i64 = [42]
    let b: []mut i64 = [17]
    change(a, b)
}
"""
        self.invoke("run", source)
        self.invoke("run", source.replace("child = other", "parent[0] = 9\n    child = other"))
        self.invoke("check", source.replace("parent[0] = 7", "other[0] = 7"), "E0712")
