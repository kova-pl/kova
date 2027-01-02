"""External-package capability checks and runtime regressions for KOV-2140."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
PRELUDE = """package kov2140.client
import std.collections.{BoundedVec, CollectionErrorKind, Vec}
import std.derive.{Clone, derive_clone}
import std.mem.{BitwiseCopy}
@unique
struct Guard { id: i64 }
@unique
struct Tracked { id: i64 }
impl Clone for Tracked {
    fn clone(self) -> Tracked { return Tracked { id: self.id } }
}
@unique
struct Impostor { id: i64 }
impl Impostor {
    pub fn clone(self) -> Impostor { return Impostor { id: self.id } }
}
fn require_copy[T: Copy](x: T) {}
fn fail(slot: []Guard) -> Result[Guard, CollectionErrorKind] {
    return Err(CollectionErrorKind.IndexOutOfRange)
}
fn transform(x: Guard) -> Guard { return Guard { id: x.id } }
fn pred(x: Guard) -> bool { return true }
fn project(x: Guard) -> i64 { return x.id }
fn add(a: i64, x: Guard) -> i64 { return a + x.id }
fn same(x: Guard, y: Guard) -> bool { return x.id == y.id }
"""


class VecBounds(unittest.TestCase):
    def invoke(self, mode, path, cached=False):
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                   KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"))
        if cached:
            env.pop("KOVA_NO_CACHE", None)
            env.pop("KEEL_NO_CACHE", None)
        else:
            env["KOVA_NO_CACHE"] = "1"
        return subprocess.run([KOVA, mode, path], cwd=path.parent, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=270, encoding="utf-8")

    def reject(self, source, diagnostic, cached=False):
        with tempfile.TemporaryDirectory(prefix="kov2140-") as tmp:
            path = Path(tmp) / "client.kova"
            path.write_text(PRELUDE + source + "\n", encoding="utf-8")
            for _ in range(2 if cached else 1):
                result = self.invoke("check", path, cached)
                self.assertNotEqual(result.returncode, 0, source)
                self.assertRegex(result.stdout, diagnostic, source + "\n" + result.stdout)

    def test_runtime(self):
        for name in ("collections/kov2140_vec_clone_test.kova", "std_units/vec_blocks.kova"):
            with self.subTest(name=name):
                result = self.invoke("test", ROOT / "tests" / name)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertIn("[PASS]", result.stdout)

    def test_clone(self):
        fixture = ROOT / "tools/baselines/object-copy-ownership/fixtures/vec_file_clone.kova"
        result = self.invoke("check", fixture)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stdout, "E0210.*File.*Clone")
        for expr in ("v.clone()", "v.try_clone_with(fail)", "derive_clone(v)",
                     "Vec[Vec[Guard]].new().clone()", "Vec[Impostor].new().clone()"):
            with self.subTest(expr=expr):
                self.reject("fn bad() { let v = Vec[Guard].new(); let _ = " + expr + " }",
                            "E0210.*Clone")
        self.reject("@derive(Clone)\nstruct Batch { items: Vec[Guard] }", "E0827")

    def test_copy(self):
        cases = ("Vec[Guard].filled(0, g)", "v.resize(0, g)", "v.extend(other)",
                 "v.extend_from_slice(other.as_slice())", "v.extend_from_within(0, 0)",
                 "v.get_copy(0)", "v.get_or(0, g)", "v.index_get(0)", "v.iter_get(0)",
                 "b.get(0)", "b.iter_get(0)", "v.filter(pred)", "v.map[i64](project)",
                 "v.fold[i64](0, add)", "v.dedup_by(same)",
                 "v.for_each_range_mut(0, 0, transform)")
        for kind, expressions in (("Guard", cases), ("Tracked", cases[:9])):
            for expr in expressions:
                with self.subTest(kind=kind, expr=expr):
                    self.reject("""fn bad() {
    let mut v = Vec[Guard].new()
    let other = Vec[Guard].new()
    let b = BoundedVec[Guard].new(0)
    let g = Guard { id: 1 }
    let _ = EXPR
}""".replace("EXPR", expr).replace("Guard", kind), "E0210.*`Copy`")

    def test_generic_bounds(self):
        for cached in (False, True):
            with self.subTest(cached=cached):
                self.reject("fn bad[T](v: Vec[T]) -> Vec[T] { return v.clone() }",
                            "E0913.*Clone", cached)
                for bound in ("Clone", "BitwiseCopy", "NoDrop"):
                    self.reject(f"fn bad[T: {bound}](v: Vec[T]) {{ let _ = v.get_copy(0) }}",
                                "E0913.*`Copy`", cached)

    def test_owner_transfer(self):
        for value in ("Vec[i64].new()", "BoundedVec[i64].new(0)"):
            self.reject(f"fn bad() {{ require_copy({value}) }}", "E0210.*`Copy`")
        self.reject("fn bad() { let v = Vec[i64].new(); let w = move v; let _ = v.len() }",
                    "E0208.*moved")
        self.reject("""fn bad() {
    let mut v = Vec[Guard].new()
    let g = Guard { id: 1 }
    v.push(move g)
    let _ = g.id
}""", "E0208.*moved")
        self.reject("""fn bad(v: Vec[Guard]) -> Option[Guard] {
    for item in v { return Some(move item) }
    return None
}""", "E0210.*Copy.*iter_get|E0713.*borrowed")


if __name__ == "__main__":
    unittest.main()
