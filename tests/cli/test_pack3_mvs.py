"""KOV-2145/2146/2150: explicit Copy/Move/Clone and cross-package ownership."""

from __future__ import annotations

import unittest

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pack3_harness import Pack3TestCase


SOURCE = """\
import std.collections.{Vec}
pub struct MoveOnly { values: Vec[i64] }
pub fn consume(value: MoveOnly) -> i64 { return value.values.len() }
"""


class CopyMoveTests(Pack3TestCase):
    def test_move_only_container_implicit_copy_is_rejected(self):
        path = self.harness.write("main.kova", SOURCE + """\
fn main() -> i64 {
    let mut a = MoveOnly { values: Vec[i64].new() }
    a.values.push(7)
    let b = a
    let c = a
    return b.values.len() + c.values.len()
}
""")
        result = self.harness.run(["check", path, "--format=agent"], check=False)
        self.assertNotEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("E0208", combined)

    def test_explicit_clone_compiles(self):
        path = self.harness.write("clone.kova", """\
import std.derive.{Clone, derive_clone}
@derive(Clone)
struct CopyValue { value: i64 }
fn main() -> i64 {
    let a = CopyValue { value: 7 }
    let b = a.clone()
    return a.value + b.value
}
""")
        self.harness.run(["check", path])

    def test_cross_package_view_blocks_live_source_mutation(self):
        self.harness.write("pkg_a/mod.kova", """\
package pkg_a
pub struct Snapshot { value: i64 }
pub fn make() -> Snapshot { return Snapshot { value: 1 } }
""")
        path = self.harness.write("pkg_b/main.kova", """\
package pkg_b
import pkg_a.{Snapshot, make}
fn main() -> i64 {
    let source = make()
    let view = source
    source.value = 2
    return view.value
}
""")
        result = self.harness.run(["check", path, "--format=agent"], check=False)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
