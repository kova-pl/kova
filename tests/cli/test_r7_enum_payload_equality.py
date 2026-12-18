"""Runtime LLVM equality tests for multi-field enums and error unions."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


KOVA_SOURCE = """package r7.enum_payload_equality

import std.process.{env_get}

struct Big {
    a: i64,
    b: i64,
    c: u8,
}

enum PureTag {
    Red,
    Green,
}

enum Multi {
    Empty,
    Pair(i64, i64),
    Triple(i64, i64, i64),
    BigThenInt(Big, i64),
    Label(i64, String),
    OtherPair(i64, i64),
}

enum Fault {
    Alpha,
    Beta,
    Code(i64, i64),
    Named(i64, String),
}

enum Failure {
    Gamma,
    Broken(i64, i64),
}

fn next_value(mut counter: i64) -> i64 {
    counter += 1
    return counter
}

fn make_pair[T](first: T, second: i64) -> Multi {
    return .Pair(first, second)
}

fn check_multi(a: Multi, b: Multi, expected: bool) {
    assert_eq(a == b, expected)
    assert_eq(a != b, !expected)
}

fn check_pure(a: PureTag, b: PureTag, expected: bool) {
    assert_eq(a == b, expected)
    assert_eq(a != b, !expected)
}

fn check_err_union(
    a: Result[i64, Fault | Failure],
    b: Result[i64, Fault | Failure],
    expected: bool,
) {
    let flag: i64 = a catch ea {
        b catch eb {
            let eq: bool = ea == eb
            let ne: bool = ea != eb
            assert_eq(ne, !eq)
            if eq { 1 } else { 0 }
        }
    }
    let same: bool = flag == 1
    assert_eq(same, expected)
    assert_eq(a == b, expected)
    assert_eq(a != b, !expected)
}

fn make_fault_alpha() -> Result[i64, Fault | Failure] {
    return Err(Fault.Alpha)
}

fn make_fault_beta() -> Result[i64, Fault | Failure] {
    return Err(Fault.Beta)
}

fn make_fault_code(a: i64, b: i64) -> Result[i64, Fault | Failure] {
    return Err(Fault.Code(a, b))
}

fn make_fault_named(a: i64, s: String) -> Result[i64, Fault | Failure] {
    return Err(Fault.Named(a, s))
}

fn make_failure_gamma() -> Result[i64, Fault | Failure] {
    return Err(Failure.Gamma)
}

fn make_failure_broken(a: i64, b: i64) -> Result[i64, Fault | Failure] {
    return Err(Failure.Broken(a, b))
}

fn main() -> i64 {
    let tag_a = env_get("R7_A") ?? { "1" }
    let tag_b = env_get("R7_B") ?? { "2" }
    let tag_c = env_get("R7_C") ?? { "3" }
    let tag_alt = env_get("R7_ALT") ?? { "999" }
    let suffix = env_get("R7_SUFFIX") ?? { "me" }

    let v1: i64 = if tag_a == "1" { 1 } else { 11 }
    let v2: i64 = if tag_b == "2" { 2 } else { 22 }
    let v3: i64 = if tag_c == "3" { 3 } else { 33 }
    let v999: i64 = if tag_alt == "999" { 999 } else { 888 }
    let built: String = "sa" + suffix

    // Pure-tag enum and empty variant fast paths.
    check_pure(PureTag.Red, PureTag.Red, true)
    check_pure(PureTag.Red, PureTag.Green, false)
    check_multi(Multi.Empty, Multi.Empty, true)
    check_multi(Multi.Empty, Multi.Pair(v1, v2), false)

    // Pair(1, 2) == Pair(1, 2) -> true; Pair(1, 2) == Pair(1, 999) -> false.
    check_multi(Multi.Pair(v1, v2), Multi.Pair(v1, v2), true)
    check_multi(Multi.Pair(v1, v2), Multi.Pair(v1, v999), false)

    // Preserve source order and evaluate each payload exactly once.
    let mut counter: i64 = 0
    let ordered = Multi.Pair(next_value(mut counter), next_value(mut counter))
    assert_eq(counter, 2)
    check_multi(ordered, make_pair[i64](1, 2), true)

    // Three-field enum where only the third field differs -> false.
    check_multi(Multi.Triple(v1, v2, v3), Multi.Triple(v1, v2, v3), true)
    check_multi(Multi.Triple(v1, v2, v3), Multi.Triple(v1, v2, v999), false)

    // First field is a struct larger than 8 bytes, second field differs -> false.
    let big_lhs = Big { a: v1, b: v2, c: 7 }
    let big_rhs = Big { a: v1, b: v2, c: 7 }
    check_multi(Multi.BigThenInt(big_lhs, v3), Multi.BigThenInt(big_rhs, v3), true)
    check_multi(Multi.BigThenInt(big_lhs, v3), Multi.BigThenInt(big_rhs, v999), false)

    // Same string content with different backing storage -> true; different content -> false.
    check_multi(Multi.Label(v1, "same"), Multi.Label(v1, built), true)
    check_multi(Multi.Label(v1, "same"), Multi.Label(v1, built + "!"), false)

    // Different enum tags with identical payloads -> false.
    check_multi(Multi.Pair(v1, v2), Multi.OtherPair(v1, v2), false)

    // ErrorUnion: same member, different inner variant -> false.
    check_err_union(make_fault_alpha(), make_fault_alpha(), true)
    check_err_union(make_fault_alpha(), make_fault_beta(), false)

    // ErrorUnion: different member -> false.
    check_err_union(make_fault_alpha(), make_failure_gamma(), false)
    check_err_union(make_fault_code(v1, v2), make_failure_broken(v1, v2), false)

    // ErrorUnion: same member, different inner payload (including multi-field & string) -> false / true.
    check_err_union(make_fault_code(v1, v2), make_fault_code(v1, v2), true)
    check_err_union(make_fault_code(v1, v2), make_fault_code(v1, v999), false)
    check_err_union(make_fault_named(v1, "same"), make_fault_named(v1, built), true)
    check_err_union(make_fault_named(v1, "same"), make_fault_named(v1, built + "!"), false)

    println("r7-enum-payload-equality-ok")
    return 0
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_r7_enum_and_errunion_payload_equality(tmp_path: Path, opt: int) -> None:
    assert COMPILER.is_file(), f"Set KOVA_BIN to compiler binary: {COMPILER}"
    source = tmp_path / f"r7_enum_payload_eq_opt{opt}.kova"
    source.write_text(KOVA_SOURCE, encoding="utf-8")
    env = {
        **os.environ,
        "KOVA_NO_CACHE": "1",
        "R7_A": "1",
        "R7_B": "2",
        "R7_C": "3",
        "R7_ALT": "999",
        "R7_SUFFIX": "me",
    }
    proc = subprocess.run(
        [
            str(COMPILER),
            "run",
            "--backend=llvm",
            "--verify-llvm",
            f"--opt={opt}",
            str(source),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"kova run --opt={opt} --verify-llvm failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "r7-enum-payload-equality-ok" in proc.stdout
