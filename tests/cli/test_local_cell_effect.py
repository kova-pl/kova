"""Local manager cells support synchronous access without granting thread sharing."""


def test_local_cell_operations_do_not_suspend(kova):
    source = kova.source("cell.kova", """import std.mem.{UnsafeCell}
@no_suspend
fn bump(cell: UnsafeCell[i64]) -> i64 {
    cell.set(cell.get() + 1)
    return cell.get()
}
fn main() -> i64 { return bump(UnsafeCell[i64].new(41)) }
""")
    kova.run("run", source, "--verify-llvm", status=42)
