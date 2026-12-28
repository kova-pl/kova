"""KOV-2145/2146/2150: explicit Copy/Move/Clone and cross-package ownership."""

from __future__ import annotations

import unittest

from _pack3_harness import Pack3TestCase


SOURCE = """\
pub struct MoveOnly { ptr: i64 }
pub fn consume(value: MoveOnly) -> i64 { return value.ptr }
"""


class CopyMoveTests(Pack3TestCase):
    def test_move_only_container_implicit_copy_is_rejected(self):
        path = self.harness.write("main.kova", SOURCE + """\
fn main() -> i64 {
    let a = MoveOnly { ptr: 7 }
    let b = a
    let c = a
    return b.ptr + c.ptr
}
""")
        result = self.harness.run(["check", path, "--format=agent"], check=False)
        self.assertNotEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertTrue("E" in combined)

    def test_explicit_clone_compiles(self):
        path = self.harness.write("clone.kova", """\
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
