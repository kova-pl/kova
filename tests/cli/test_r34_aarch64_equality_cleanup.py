"""Regression tests for Direct AArch64 structural equality and format cleanup."""

from __future__ import annotations

import os
import platform
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()
IS_NATIVE_AARCH64 = platform.system() in ("Darwin", "Linux") and platform.machine() in (
    "arm64",
    "aarch64",
)


def _make_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    cache = str(tmp_path / "cache")
    env = {
        **os.environ,
        "KEEL_SOURCE_ROOT": str(ROOT),
        "KOVA_STD_DIR": str(ROOT / "std"),
        "KEEL_STD_DIR": str(ROOT / "std"),
        "KOVA_NO_CACHE": "1",
        "KOVA_DIRECT_TRACE": "1",
        "KOVA_GLOBAL_CACHE_DIR": cache,
        "KEEL_GLOBAL_CACHE_DIR": cache,
        "KOVA_LOCAL_CACHE_DIR": str(tmp_path / "local-cache"),
        "KEEL_LOCAL_CACHE_DIR": str(tmp_path / "local-cache"),
    }
    if extra:
        env.update(extra)
    return env


def _build_and_run(
    tmp_path: Path,
    name: str,
    source_text: str,
    backend: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    assert COMPILER.is_file(), f"Set KOVA_BIN to compiler binary: {COMPILER}"
    case_dir = tmp_path / f"{name}_{backend.replace('-', '_')}"
    case_dir.mkdir(parents=True, exist_ok=True)
    src = case_dir / f"{name}.kova"
    exe = case_dir / f"{name}{EXE}"
    src.write_text(source_text, encoding="utf-8")
    env = _make_env(case_dir, extra_env)

    build = subprocess.run(
        [str(COMPILER), "build", f"--backend={backend}", str(src), "-o", str(exe)],
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert build.returncode == 0, (
        f"kova build --backend={backend} failed (rc={build.returncode})\n"
        f"stdout:\n{build.stdout}\nstderr:\n{build.stderr}"
    )
    if backend == "direct-strict":
        assert "backend=direct-aarch64" in build.stderr, (
            f"expected direct-aarch64 backend trace in stderr:\n{build.stderr}"
        )

    run = subprocess.run(
        [str(exe)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, (
        f"binary ({backend}) failed (rc={run.returncode})\n"
        f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}"
    )
    return run


EQUALITY_SOURCE = """package r34.aarch64_equality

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
    assert_eq(flag == 1, expected)
    assert_eq(a == b, expected)
    assert_eq(a != b, !expected)
}

fn check_nested_result(
    a: Result[Result[i64, Fault | Failure], Fault | Failure],
    b: Result[Result[i64, Fault | Failure], Fault | Failure],
    expected: bool,
) {
    assert_eq(a == b, expected)
    assert_eq(a != b, !expected)
}

fn make_fault_alpha() -> Result[i64, Fault | Failure] { return Err(Fault.Alpha) }
fn make_fault_beta() -> Result[i64, Fault | Failure] { return Err(Fault.Beta) }
fn make_fault_code(a: i64, b: i64) -> Result[i64, Fault | Failure] { return Err(Fault.Code(a, b)) }
fn make_fault_named(a: i64, s: String) -> Result[i64, Fault | Failure] { return Err(Fault.Named(a, s)) }
fn make_failure_gamma() -> Result[i64, Fault | Failure] { return Err(Failure.Gamma) }
fn make_failure_broken(a: i64, b: i64) -> Result[i64, Fault | Failure] { return Err(Failure.Broken(a, b)) }

fn wrap_ok(inner: Result[i64, Fault | Failure]) -> Result[Result[i64, Fault | Failure], Fault | Failure] {
    return Ok(inner)
}

fn wrap_err_fault(a: i64, b: i64) -> Result[Result[i64, Fault | Failure], Fault | Failure] {
    return Err(Fault.Code(a, b))
}

fn main() -> i64 {
    let tag_a = env_get("R34_A") ?? { "1" }
    let tag_b = env_get("R34_B") ?? { "2" }
    let tag_c = env_get("R34_C") ?? { "3" }
    let tag_alt = env_get("R34_ALT") ?? { "999" }
    let suffix = env_get("R34_SUFFIX") ?? { "me" }
    let long_suffix = env_get("R34_LONG_SUFFIX") ?? { "payload-text-for-heap-string" }

    let v1: i64 = if tag_a == "1" { 1 } else { 11 }
    let v2: i64 = if tag_b == "2" { 2 } else { 22 }
    let v3: i64 = if tag_c == "3" { 3 } else { 33 }
    let v999: i64 = if tag_alt == "999" { 999 } else { 888 }
    let built: String = "sa" + suffix
    let built_long: String = "prefix-" + long_suffix

    check_pure(PureTag.Red, PureTag.Red, true)
    check_pure(PureTag.Red, PureTag.Green, false)
    check_multi(Multi.Empty, Multi.Empty, true)
    check_multi(Multi.Empty, Multi.Pair(v1, v2), false)

    // Pair: only second field differs.
    check_multi(Multi.Pair(v1, v2), Multi.Pair(v1, v2), true)
    check_multi(Multi.Pair(v1, v2), Multi.Pair(v1, v999), false)

    // Triple: only third field differs.
    check_multi(Multi.Triple(v1, v2, v3), Multi.Triple(v1, v2, v3), true)
    check_multi(Multi.Triple(v1, v2, v3), Multi.Triple(v1, v2, v999), false)

    // Large struct followed by integer: stride advances cleanly.
    let big_lhs = Big { a: v1, b: v2, c: 7 }
    let big_rhs = Big { a: v1, b: v2, c: 7 }
    let big_diff = Big { a: v1, b: v2, c: 9 }
    check_multi(Multi.BigThenInt(big_lhs, v3), Multi.BigThenInt(big_rhs, v3), true)
    check_multi(Multi.BigThenInt(big_lhs, v3), Multi.BigThenInt(big_rhs, v999), false)
    check_multi(Multi.BigThenInt(big_lhs, v3), Multi.BigThenInt(big_diff, v3), false)

    // Different backing storage with identical text content.
    check_multi(Multi.Label(v1, "same"), Multi.Label(v1, built), true)
    check_multi(Multi.Label(v1, "same"), Multi.Label(v1, built + "!"), false)
    check_multi(
        Multi.Label(v1, "prefix-payload-text-for-heap-string"),
        Multi.Label(v1, built_long),
        true,
    )
    check_multi(
        Multi.Label(v1, "prefix-payload-text-for-heap-string"),
        Multi.Label(v1, built_long + "!"),
        false,
    )

    // Different enum tags with identical payloads.
    check_multi(Multi.Pair(v1, v2), Multi.OtherPair(v1, v2), false)

    // ErrUnion: same member, different variant.
    check_err_union(make_fault_alpha(), make_fault_alpha(), true)
    check_err_union(make_fault_alpha(), make_fault_beta(), false)

    // ErrUnion: different members.
    check_err_union(make_fault_alpha(), make_failure_gamma(), false)
    check_err_union(make_fault_code(v1, v2), make_failure_broken(v1, v2), false)

    // ErrUnion: same member and variant, different payload.
    check_err_union(make_fault_code(v1, v2), make_fault_code(v1, v2), true)
    check_err_union(make_fault_code(v1, v2), make_fault_code(v1, v999), false)
    check_err_union(make_fault_named(v1, "same"), make_fault_named(v1, built), true)
    check_err_union(make_fault_named(v1, "same"), make_fault_named(v1, built + "!"), false)

    // Nested Result and ErrUnion parity with LLVM.
    check_nested_result(wrap_ok(make_fault_alpha()), wrap_ok(make_fault_alpha()), true)
    check_nested_result(wrap_ok(make_fault_alpha()), wrap_ok(make_fault_beta()), false)
    check_nested_result(wrap_ok(make_fault_code(v1, v2)), wrap_ok(make_fault_code(v1, v999)), false)
    check_nested_result(wrap_ok(make_fault_code(v1, v2)), wrap_ok(make_failure_broken(v1, v2)), false)
    check_nested_result(wrap_err_fault(v1, v2), wrap_err_fault(v1, v2), true)
    check_nested_result(wrap_err_fault(v1, v2), wrap_err_fault(v1, v999), false)

    println("r34-aarch64-equality-ok")
    return 0
}
"""


@pytest.mark.skipif(
    not IS_NATIVE_AARCH64,
    reason="requires native AArch64 (macOS or Linux)",
)
def test_r34_aarch64_enum_and_errunion_equality(tmp_path: Path) -> None:
    extra = {
        "R34_A": "1",
        "R34_B": "2",
        "R34_C": "3",
        "R34_ALT": "999",
        "R34_SUFFIX": "me",
        "R34_LONG_SUFFIX": "payload-text-for-heap-string",
    }
    direct_run = _build_and_run(tmp_path, "r34_eq", EQUALITY_SOURCE, "direct-strict", extra)
    llvm_run = _build_and_run(tmp_path, "r34_eq", EQUALITY_SOURCE, "llvm", extra)
    assert "r34-aarch64-equality-ok" in direct_run.stdout
    assert direct_run.stdout == llvm_run.stdout


CLEANUP_SOURCE = """package r34.aarch64_fmt_cleanup

extern "C" fn keel_rt_audit_live_handles() -> i64

enum FmtErr {
    Boom(i64),
}

fn maybe_value(fail: bool, v: i64) -> Result[i64, FmtErr] {
    if fail {
        return Err(FmtErr.Boom(v))
    }
    return Ok(v)
}

fn fmt_try_single(fail: bool, v: i64) -> Result[String, FmtErr] {
    let out = f"head-{maybe_value(fail, v)?}-tail"
    return Ok(out)
}

fn fmt_try_nested(fail: bool, v: i64) -> Result[String, FmtErr] {
    let out = f"outer({v}):{f"inner({maybe_value(fail, v)?})"}"
    return Ok(out)
}

fn fmt_try_with_defers(fail: bool, v: i64, mut defer_hits: i64, mut errdefer_hits: i64) -> Result[String, FmtErr] {
    defer {
        defer_hits += 1
    }
    errdefer {
        errdefer_hits += 1
    }
    let out = f"guarded:{maybe_value(fail, v)?}"
    return Ok(out)
}

fn fmt_loop_early_exits() -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < 12 {
        i += 1
        let skipped = f"cont-{if i % 2 == 0 { continue } else { i }}"
        assert_eq(skipped, f"cont-{i}")
        let stopped = f"brk-{if i == 7 { break } else { i }}"
        assert_eq(stopped, f"brk-{i}")
        sum += i
    }
    return sum
}

fn fmt_nested_loop_boundary() -> String {
    let out = f"sum={ { let mut acc: i64 = 0; let mut j: i64 = 0; while j < 10 { j += 1; if j == 5 { break }; acc += j }; acc } }"
    return out
}

fn main() -> i64 {
    let baseline = unsafe { keel_rt_audit_live_handles() }

    // 1. Normal interpolation: exact output and no double-free or leak.
    let mut i: i64 = 0
    while i < 8 {
        let s = f"item={i}, double={i * 2}, label=ok"
        if i == 3 {
            assert_eq(s, "item=3, double=6, label=ok")
        }
        i += 1
    }
    assert_eq(unsafe { keel_rt_audit_live_handles() }, baseline)

    // 2. TRY failure inside interpolation: live handles return to baseline.
    let mut t: i64 = 0
    while t < 16 {
        let ok_res = fmt_try_single(false, t)
        match ok_res {
            Ok(text) => { assert_eq(text, f"head-{t}-tail") },
            Err(_) => { assert_eq(1, 0) },
        }
        let err_res = fmt_try_single(true, t)
        match err_res {
            Ok(_) => { assert_eq(1, 0) },
            Err(e) => { assert_eq(e, FmtErr.Boom(t)) },
        }
        t += 1
    }
    assert_eq(unsafe { keel_rt_audit_live_handles() }, baseline)

    // 3. Nested interpolation TRY failure: both buffers unwound cleanly.
    let mut n: i64 = 0
    while n < 16 {
        let ok_nested = fmt_try_nested(false, n)
        match ok_nested {
            Ok(text) => { assert_eq(text, f"outer({n}):inner({n})") },
            Err(_) => { assert_eq(1, 0) },
        }
        let err_nested = fmt_try_nested(true, n)
        match err_nested {
            Ok(_) => { assert_eq(1, 0) },
            Err(e) => { assert_eq(e, FmtErr.Boom(n)) },
        }
        n += 1
    }
    assert_eq(unsafe { keel_rt_audit_live_handles() }, baseline)

    // 4. Loop continue/break inside interpolation and inner-loop boundary preservation.
    let mut r: i64 = 0
    while r < 8 {
        assert_eq(fmt_loop_early_exits(), 9)
        assert_eq(fmt_nested_loop_boundary(), "sum=10")
        r += 1
    }
    assert_eq(unsafe { keel_rt_audit_live_handles() }, baseline)

    // 5. defer and errdefer still execute around format buffer unwinding.
    let mut defer_hits: i64 = 0
    let mut errdefer_hits: i64 = 0
    let ok_d = fmt_try_with_defers(false, 42, mut defer_hits, mut errdefer_hits)
    match ok_d {
        Ok(text) => { assert_eq(text, "guarded:42") },
        Err(_) => { assert_eq(1, 0) },
    }
    assert_eq(defer_hits, 1)
    assert_eq(errdefer_hits, 0)

    let err_d = fmt_try_with_defers(true, 99, mut defer_hits, mut errdefer_hits)
    match err_d {
        Ok(_) => { assert_eq(1, 0) },
        Err(e) => { assert_eq(e, FmtErr.Boom(99)) },
    }
    assert_eq(defer_hits, 2)
    assert_eq(errdefer_hits, 1)
    assert_eq(unsafe { keel_rt_audit_live_handles() }, baseline)

    println("r34-aarch64-fmt-cleanup-ok")
    return 0
}
"""


@pytest.mark.skipif(
    not IS_NATIVE_AARCH64,
    reason="requires native AArch64 (macOS or Linux)",
)
def test_r34_aarch64_format_buffer_cleanup(tmp_path: Path) -> None:
    direct_run = _build_and_run(tmp_path, "r34_fmt_cleanup", CLEANUP_SOURCE, "direct-strict")
    llvm_run = _build_and_run(tmp_path, "r34_fmt_cleanup", CLEANUP_SOURCE, "llvm")
    assert "r34-aarch64-fmt-cleanup-ok" in direct_run.stdout
    assert direct_run.stdout == llvm_run.stdout
