import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
class ContractEdges(unittest.TestCase):
    def verify(self, body, expected):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "edges.kova"
            src.write_text("package edges\n@invariant(lo <= hi)\n"
                           "pub struct Span { pub lo: i32, pub hi: i32 }\n" + body + "\n")
            p = subprocess.run([os.environ["KOVA_BIN"], "verify", "--json", "--fn", "probe", str(src)],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, expected, p.stderr + p.stdout)
            return json.loads(p.stdout)["results"]

    def test_construction_before_repair(self):
        rows = self.verify("pub fn probe(a: i32, b: i32) -> i32 {\n"
                           "    let mut s = Span { lo: a, hi: b }\n"
                           "    s.lo = b\n    return s.lo\n}", 10)
        self.assertTrue(any(r["goal"].startswith("ctor_invariant") and r["line"] == 5
                            and r["goal_verdict"] == "failed" for r in rows))

    def test_return_edges_and_removed_predicate(self):
        body = ("pub fn probe(a: i32, b: i32) -> Span {\n"
                "    if a <= b { return Span { lo: a, hi: b } }\n"
                "    return Span { lo: b, hi: a }\n}")
        rows = self.verify(body, 0)
        self.assertEqual({r["line"] for r in rows if r["goal"].startswith("return_edge_invariant")}, {5, 6})
        self.verify(body.replace("a <= b", "a >= b"), 10)

    def test_update(self):
        rows = self.verify("pub fn probe(mut s: Span, n: i32) { s.lo = n }", 10)
        self.assertTrue(any(r["goal"].startswith("mut_s_invariant") for r in rows))
        self.verify("pub fn probe(mut s: Span, n: i32) { s.lo = n; s.hi = n }", 0)
        local = self.verify("pub fn probe(n: i32) -> i32 {\n"
                            "    let mut s = Span { lo: 0, hi: 1 }\n"
                            "    s.lo = n\n    return s.lo\n}", 10)
        self.assertTrue(any(r["goal"].startswith("update_edge_invariant") for r in local))

    def test_contradictory_precondition(self):
        rows = self.verify("@requires(x > 0 && x < 0)\n@ensures(result > 0)\n"
                           "pub fn probe(x: i32) -> i32 { return x }", 10)
        self.assertTrue(any(r["kind"] == "premise_consistency" and
                            r["goal_verdict"] == "failed" for r in rows))


if __name__ == "__main__":
    unittest.main()
