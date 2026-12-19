"""Direct conversions must preserve expression-local operand temporaries."""

import os
from pathlib import Path
import subprocess

import pytest


WIDEN = """
fn id(b: u8) -> u8 { return b }
fn read(a: []u8) -> i64 { return builtin.to[i64](id(a[0])) }
fn main() -> i64 { return read([42]) }
"""

NARROW = """
fn wide(b: u8) -> i64 { return builtin.to[i64](b) }
fn read(a: []u8) -> i64 {
    let byte = builtin.truncate[u8](wide(a[0]) * 16 + wide(a[1]))
    let checked = builtin.try_to[u8](wide(a[0]))
    let narrowed = builtin.narrow[u8](wide(a[1]))
    assert((checked ?? 0) == 2)
    assert(narrowed == 10)
    // The unselected operand must not execute its out-of-bounds read.
    assert(byte == 42 || builtin.truncate[u8](wide(a[99])) == 0)
    return builtin.to[i64](byte)
}
fn main() -> i64 { return read([2, 10]) }
"""

ADDRESS = """
fn ptr_of(b: u8) -> *const u8 {
    return unsafe { ptr.from_addr[*const u8](builtin.to[usize](b)) }
}
fn read(a: []u8) -> i64 {
    let address = builtin.addr(ptr_of(a[0]))
    return builtin.lossy_to[i64](address)
}
fn main() -> i64 { return read([42]) }
"""


@pytest.mark.parametrize("source", [WIDEN, NARROW, ADDRESS], ids=["widen", "narrow", "address"])
@pytest.mark.parametrize("opt", [0, 2])
def test_conversion_of_call_with_borrowed_scalar(tmp_path, source, opt):
    compiler = Path(os.environ.get("KOVA_BIN", "build/kova")).resolve()
    program = tmp_path / "case.kova"
    program.write_text(source, encoding="utf-8")
    exe = tmp_path / "case"
    result = subprocess.run(
        [compiler, "build", program, f"--opt={opt}", "--verify-llvm", "-o", exe],
        env=dict(os.environ, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0",
                 KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache")),
        text=True, capture_output=True, timeout=90,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert subprocess.run([exe], timeout=10).returncode == 42
