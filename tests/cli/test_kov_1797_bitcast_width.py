"""Regression tests for KOV-1797: validate builtin.bitcast source and destination widths."""

import pytest


def test_valid_equal_width_bitcasts(kova):
    source = kova.source("valid_bitcast.kova", """
package main

fn to_u32[T](x: T) -> u32 {
    return builtin.bitcast[u32](x)
}

fn main() -> i32 {
    let a: i32 = 0x3f800000
    let fa: f32 = builtin.bitcast[f32](a)
    if builtin.bitcast[i32](fa) != 0x3f800000 { return 1 }
    if to_u32(fa) != 0x3f800000 { return 2 }
    if to_u32(a) != 0x3f800000 { return 3 }

    let b: u64 = 0x3ff0000000000000
    let fb: f64 = builtin.bitcast[f64](b)
    if builtin.bitcast[u64](fb) != 0x3ff0000000000000 { return 4 }

    let c: f32 = -0.0
    if c.bitcast[u32]() != 0x80000000 { return 5 }

    let d: i8 = -1
    if builtin.bitcast[u8](d) != 255 { return 6 }

    let e: i16 = -1
    if builtin.bitcast[u16](e) != 65535 { return 7 }

    let g: i128 = 42
    if builtin.bitcast[u128](g) != 42 { return 8 }

    let h: usize = 123
    if builtin.bitcast[isize](h) != 123 { return 9 }

    let p: *const i32 = unsafe { ptr.from_addr[*const i32](0) }
    let q: *const u8 = unsafe { builtin.bitcast[*const u8](p) }
    let _ = q
    return 0
}
""")
    kova.run("run", source, "--verify-llvm")


def test_reject_i64_to_f32_repro_without_llvm_crash(kova):
    source = kova.source("repro_kov_1797.kova", """
package main

fn main() -> i32 {
    let x: f32 = builtin.bitcast[f32](0x80000000)
    let _ = x
    return 0
}
""")
    errors = kova.diagnostics(source)
    assert any(
        err["code"] == "E0202"
        and "equal bit width" in err["message"]
        and "64-bit" in err["message"]
        and "32-bit" in err["message"]
        for err in errors
    ), errors

    out = kova.directory / "repro_kov_1797_bin"
    result = kova.run("build", source, "-o", out, status=1)
    combined = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert "bridge status 4" not in combined, combined
    assert "Invalid bitcast" not in combined, combined
    assert "equal bit width" in combined, combined


@pytest.mark.parametrize(
    "name,body,expected_substr",
    [
        (
            "i32_to_f64",
            "let a: i32 = 1\n    let x: f64 = builtin.bitcast[f64](a)\n    let _ = x",
            "equal bit width",
        ),
        (
            "u8_to_u32",
            "let a: u8 = 1\n    let x: u32 = builtin.bitcast[u32](a)\n    let _ = x",
            "equal bit width",
        ),
        (
            "method_i64_to_f32",
            "let a: i64 = 1\n    let x: f32 = a.bitcast[f32]()\n    let _ = x",
            "equal bit width",
        ),
        (
            "aggregate_struct_to_u64",
            "let p = Pair { a: 1, b: 2 }\n    let x: u64 = builtin.bitcast[u64](p)\n    let _ = x",
            "scalar types",
        ),
        (
            "ptr_to_u64",
            "let p: *const i32 = unsafe { ptr.from_addr[*const i32](0) }\n    let x: u64 = builtin.bitcast[u64](p)\n    let _ = x",
            "pointer and non-pointer",
        ),
        (
            "u64_to_ptr",
            "let a: u64 = 0\n    let p: *const i32 = builtin.bitcast[*const i32](a)\n    let _ = p",
            "pointer and non-pointer",
        ),
    ],
)
def test_reject_invalid_bitcast_forms(kova, name, body, expected_substr):
    source = kova.source(f"invalid_{name}.kova", f"""
package main

struct Pair {{ a: u32, b: u32 }}

fn main() -> i32 {{
    {body}
    return 0
}}
""")
    errors = kova.diagnostics(source)
    assert any(
        err["code"] == "E0202" and expected_substr in err["message"]
        for err in errors
    ), errors


def test_reject_monomorphized_generic_bitcast_width_mismatch(kova):
    source = kova.source("generic_mono_bitcast.kova", """
package main

fn bad_cast[T](x: T) -> f32 {
    return builtin.bitcast[f32](x)
}

fn main() -> i32 {
    let a: i64 = 0x80000000
    let f: f32 = bad_cast(a)
    let _ = f
    return 0
}
""")
    out = kova.directory / "generic_mono_bitcast_bin"
    result = kova.run("build", source, "-o", out, status=1)
    combined = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert "bridge status 4" not in combined, combined
    assert "Invalid bitcast" not in combined, combined
    assert "equal bit width" in combined, combined
