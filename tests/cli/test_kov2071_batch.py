"""Native two-partition comparison and non-copy API boundary checks."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def invoke(compiler, *args):
    return subprocess.run(
        [compiler, *args], cwd=ROOT, capture_output=True, text=True, timeout=150,
        env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                 KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std")), encoding="utf-8")


def main():
    compiler = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "noncopy.kova"
        path.write_text("""package noncopy
import std.collections.{BoundedVec, Vec}
@unique
struct Item { id: i64 }
@unique
struct MoveOnlyKey { id: i64 }
fn read(keys: BoundedVec[MoveOnlyKey]) {
    let first = keys.get(0)
    let second = keys.iter_get(0)
}
fn bad(mut dst: Vec[Item], src: []Item) {
    dst.extend_from_slice(src)
    let repeated = Vec[Item].filled(2, Item { id: 1 })
}
fn main() -> i64 { return 0 }
""", encoding="utf-8")
        result = invoke(compiler, "check", path)
        errors = result.stdout + result.stderr
        assert result.returncode == 1 and errors.count("[E0210]") == 6, errors
        for method in ("extend_from_slice", "filled", "get", "iter_get"):
            assert any("Copy" in line and f"`{method}`" in line for line in errors.splitlines()), errors
        for method in ("extend_from_slice", "filled"):
            assert any("BitwiseCopy" in line and f"`{method}`" in line for line in errors.splitlines()), errors

    run = invoke(compiler, "run", "--opt=2", "tests/stage1_conformance/kov2071_batch_test.kova")
    assert run.returncode == 0, run.stderr
    direct, push_allocs, direct_ns, empty, fill, publish, batch_allocs, staged_ns = map(
        int, run.stdout.split())
    assert direct == empty == fill == publish == 16384, run.stdout
    assert (push_allocs, batch_allocs) == (0, 2), run.stdout
    assert min(direct_ns, staged_ns) >= 0
    print(f"push writes={direct} extra_vec_allocations={push_allocs} elapsed_ns={direct_ns}")
    print(f"batch writes={empty + fill + publish} (empty={empty} fill={fill} publish={publish}) "
          f"extra_vec_allocations={batch_allocs} elapsed_ns={staged_ns}")


if __name__ == "__main__":
    main()
