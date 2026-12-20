"""A rejected environment uses the same structural Drop plan as a local."""
import pytest


PROVIDER = """
package submit
import std.task.{TaskMgr}

struct Pair[T] { left: T, right: T }
fn consume[T](move value: T) { println("entered") }
@io
pub fn dispatch[T: Send](mgr: TaskMgr, move a: T, move b: T) {
    let pair = Pair[T] { left: move a, right: move b }
    assert(mgr.spawn(move || { consume(move pair) }).is_err())
}
"""

MAIN = """
import std.task.{TaskMgr}
import submit.{dispatch}

@unique
struct Secret { id: i64 }
impl Drop for Secret {
    fn drop(move self) { println(f"released {self.id}") }
}

fn main() {
    let manager = TaskMgr.local(1)
    defer manager.destroy()
    manager.close()
    dispatch(manager, Secret { id: 1 }, Secret { id: 2 })
}
"""


@pytest.mark.parametrize("level", ["--opt=0", "--opt=2"])
def test_rejected_generic_fields_keep_private_drop(kova, level):
    kova.source("submit.kova", PROVIDER)
    result = kova.run("run", kova.source("main.kova", MAIN), "--verify-llvm", level)
    assert result.stdout.splitlines() == [b"released 2", b"released 1"]
