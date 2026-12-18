"""Regression tests for LLVM array, slice, place, and subslice index width normalization."""

from pathlib import Path
import os
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _kova_bin() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def _build_binary(tmp_path: Path, name: str, source_text: str, opt: int) -> tuple[subprocess.CompletedProcess[str], Path]:
    src = tmp_path / f"{name}.kova"
    src.write_text(source_text, encoding="utf-8")
    binary = tmp_path / (f"{name}_o{opt}.exe" if os.name == "nt" else f"{name}_o{opt}")
    env = dict(os.environ, KOVA_NO_CACHE="1")
    build = subprocess.run(
        [str(_kova_bin()), "build", str(src), f"--opt={opt}", "--verify-llvm", "-o", str(binary)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    return build, binary


VALID_SOURCE = """extern "C" fn keel_argc() -> i64

struct Cell { value: u8 }

fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let i0: u8 = builtin.lossy_to[u8](zero + 0)
    let i127: u8 = builtin.lossy_to[u8](zero + 127)
    let i128: u8 = builtin.lossy_to[u8](zero + 128)
    let i255: u8 = builtin.lossy_to[u8](zero + 255)

    // [256]u8 write + read across full u8 range (including >= 128)
    let mut arr: [256]u8 = [0; 256]
    arr[i0] = builtin.lossy_to[u8](11)
    arr[i127] = builtin.lossy_to[u8](22)
    arr[i128] = builtin.lossy_to[u8](33)
    arr[i255] = builtin.lossy_to[u8](44)
    assert_eq(builtin.lossy_to[i64](arr[i0]), 11)
    assert_eq(builtin.lossy_to[i64](arr[i127]), 22)
    assert_eq(builtin.lossy_to[i64](arr[i128]), 33)
    assert_eq(builtin.lossy_to[i64](arr[i255]), 44)

    // Fixed array place-taking (field write through indexed array place)
    let mut cells: [256]Cell = [Cell { value: builtin.lossy_to[u8](0) }; 256]
    cells[i0].value = builtin.lossy_to[u8](5)
    cells[i127].value = builtin.lossy_to[u8](6)
    cells[i128].value = builtin.lossy_to[u8](7)
    cells[i255].value = builtin.lossy_to[u8](8)
    cells[i128].value += builtin.lossy_to[u8](10)
    assert_eq(builtin.lossy_to[i64](cells[i0].value), 5)
    assert_eq(builtin.lossy_to[i64](cells[i127].value), 6)
    assert_eq(builtin.lossy_to[i64](cells[i128].value), 17)
    assert_eq(builtin.lossy_to[i64](cells[i255].value), 8)

    // Slice indexing with u16 valid positions
    let mut wide: [300]u8 = [0; 300]
    let w128: u16 = builtin.lossy_to[u16](zero + 128)
    let w299: u16 = builtin.lossy_to[u16](zero + 299)
    wide[w128] = builtin.lossy_to[u8](55)
    wide[w299] = builtin.lossy_to[u8](66)
    let view = wide[0..300]
    assert_eq(builtin.lossy_to[i64](view[w128]), 55)
    assert_eq(builtin.lossy_to[i64](view[w299]), 66)

    // Mutable slice place-taking with u16 index
    let mut mslice: []mut u8 = [1, 2, 3, 4]
    let m2: u16 = builtin.lossy_to[u16](zero + 2)
    mslice[m2] = builtin.lossy_to[u8](99)
    assert_eq(builtin.lossy_to[i64](mslice[m2]), 99)

    // Mixed-width subslices (u8 start, u16 end) on array and slice
    let end256: u16 = builtin.lossy_to[u16](zero + 256)
    let sub_arr = arr[i128..end256]
    assert_eq(sub_arr.len(), 128)
    assert_eq(builtin.lossy_to[i64](sub_arr[i0]), 33)
    assert_eq(builtin.lossy_to[i64](sub_arr[i127]), 44)

    let end300: u16 = builtin.lossy_to[u16](zero + 300)
    let sub_sl = view[i128..end300]
    assert_eq(sub_sl.len(), 172)
    assert_eq(builtin.lossy_to[i64](sub_sl[i0]), 55)

    // Empty subslice at start == end == length
    let empty_arr = arr[end256..end256]
    assert_eq(empty_arr.len(), 0)
    let empty_sl = view[end300..end300]
    assert_eq(empty_sl.len(), 0)

    // String subslice with mixed-width indices
    let text = "abcdef"
    let s1: u8 = builtin.lossy_to[u8](zero + 1)
    let s4: u16 = builtin.lossy_to[u16](zero + 4)
    let sub_str = text[s1..s4]
    assert_eq(sub_str, "bcd")
    return 0
}
"""


TRAP_CASES = [
    (
        "array_255_u8_255_read",
        "fixed array index is out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arr: [255]u8 = [0; 255]
    let idx: u8 = builtin.lossy_to[u8](zero + 255)
    return builtin.lossy_to[i64](arr[idx])
}
""",
    ),
    (
        "array_255_u8_255_write",
        "fixed array index is out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let mut arr: [255]u8 = [0; 255]
    let idx: u8 = builtin.lossy_to[u8](zero + 255)
    arr[idx] = builtin.lossy_to[u8](1)
    return builtin.lossy_to[i64](arr[0])
}
""",
    ),
    (
        "array_255_u8_255_place",
        "fixed array index is out of bounds",
        """extern "C" fn keel_argc() -> i64
struct Cell { value: u8 }
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let mut cells: [255]Cell = [Cell { value: builtin.lossy_to[u8](0) }; 255]
    let idx: u8 = builtin.lossy_to[u8](zero + 255)
    cells[idx].value = builtin.lossy_to[u8](9)
    return builtin.lossy_to[i64](cells[0].value)
}
""",
    ),
    (
        "array_256_i8_neg1_read",
        "fixed array index is out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arr: [256]u8 = [0; 256]
    let idx: i8 = builtin.lossy_to[i8](zero - 1)
    return builtin.lossy_to[i64](arr[idx])
}
""",
    ),
    (
        "array_256_i8_neg1_place",
        "fixed array index is out of bounds",
        """extern "C" fn keel_argc() -> i64
struct Cell { value: u8 }
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let mut cells: [256]Cell = [Cell { value: builtin.lossy_to[u8](0) }; 256]
    let idx: i8 = builtin.lossy_to[i8](zero - 1)
    cells[idx].value = builtin.lossy_to[u8](9)
    return builtin.lossy_to[i64](cells[0].value)
}
""",
    ),
    (
        "slice_i8_neg1_read",
        "slice index out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arr: [256]u8 = [0; 256]
    let view = arr[0..256]
    let idx: i8 = builtin.lossy_to[i8](zero - 1)
    return builtin.lossy_to[i64](view[idx])
}
""",
    ),
    (
        "slice_u16_eq_len_place",
        "slice index out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let mut mslice: []mut u8 = [1, 2, 3, 4]
    let idx: u16 = builtin.lossy_to[u16](zero + 4)
    mslice[idx] = builtin.lossy_to[u8](7)
    return builtin.lossy_to[i64](mslice[0])
}
""",
    ),
    (
        "subslice_start_gt_end",
        "slice range out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arr: [256]u8 = [0; 256]
    let start: u16 = builtin.lossy_to[u16](zero + 130)
    let end: u8 = builtin.lossy_to[u8](zero + 128)
    let sub = arr[start..end]
    return sub.len()
}
""",
    ),
    (
        "subslice_neg_start",
        "slice range out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arr: [256]u8 = [0; 256]
    let start: i8 = builtin.lossy_to[i8](zero - 1)
    let end: u8 = builtin.lossy_to[u8](zero + 2)
    let sub = arr[start..end]
    return sub.len()
}
""",
    ),
    (
        "subslice_end_gt_len",
        "slice range out of bounds",
        """extern "C" fn keel_argc() -> i64
fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arr: [256]u8 = [0; 256]
    let start: u8 = builtin.lossy_to[u8](zero + 0)
    let end: u16 = builtin.lossy_to[u16](zero + 257)
    let sub = arr[start..end]
    return sub.len()
}
""",
    ),
]


WIDE_U128_SOURCE = """extern "C" fn keel_argc() -> i64

fn main() -> i64 {
    let one: u128 = builtin.lossy_to[u128](unsafe { keel_argc() })
    let wide_idx: u128 = (one << 64) + builtin.lossy_to[u128](1)
    let arr: [256]u8 = [0; 256]
    return builtin.lossy_to[i64](arr[wide_idx])
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_valid_array_slice_and_subslice_index_widths(tmp_path, opt):
    build, binary = _build_binary(tmp_path, "valid_index_widths", VALID_SOURCE, opt)
    assert build.returncode == 0, f"build failed at -O{opt}:\n{build.stdout}\n{build.stderr}"
    run = subprocess.run([str(binary)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, f"runtime failed at -O{opt}:\n{run.stdout}\n{run.stderr}"


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("case_name,expected_msg,source", TRAP_CASES, ids=[c[0] for c in TRAP_CASES])
def test_out_of_bounds_indices_trap_at_runtime(tmp_path, opt, case_name, expected_msg, source):
    build, binary = _build_binary(tmp_path, case_name, source, opt)
    assert build.returncode == 0, (
        f"compile failure must not masquerade as runtime bounds trap ({case_name}, -O{opt}):\n"
        f"{build.stdout}\n{build.stderr}"
    )
    trapped = subprocess.run([str(binary)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    combined = trapped.stdout + trapped.stderr
    assert trapped.returncode != 0, f"expected runtime bounds trap for {case_name} at -O{opt}, got exit 0"
    assert expected_msg in combined, (
        f"expected {expected_msg!r} in trap output for {case_name} at -O{opt}, got:\n{combined}"
    )


@pytest.mark.parametrize("opt", [0, 2])
def test_ultra_wide_u128_index_rejected_or_traps(tmp_path, opt):
    build, binary = _build_binary(tmp_path, "wide_u128_index", WIDE_U128_SOURCE, opt)
    if build.returncode != 0:
        diag = build.stdout + build.stderr
        assert "error[E" in diag, f"expected explicit frontend diagnostic, got:\n{diag}"
        return
    trapped = subprocess.run([str(binary)], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    combined = trapped.stdout + trapped.stderr
    assert trapped.returncode != 0, f"ultra-wide u128 index bypassed bounds check at -O{opt}"
    assert "out of bounds" in combined, f"expected bounds trap for u128 index at -O{opt}, got:\n{combined}"
