"""Regression tests for LLVM lowering of nullable Option returns."""

import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]


def resolve_kova_bin() -> Path:
    configured = os.environ.get("KOVA_BIN")
    if configured:
        return Path(configured).resolve(strict=True)
    return (ROOT / "build" / "kova").resolve(strict=True)


def build_and_run(tmp_path: Path, name: str, source: str, opt: int) -> subprocess.CompletedProcess[str]:
    source_path = tmp_path / f"{name}_opt{opt}.kova"
    out_path = tmp_path / f"{name}_opt{opt}"
    source_path.write_text(source, encoding="utf-8")

    build_cmd = [
        str(resolve_kova_bin()),
        "build",
        str(source_path),
        "--backend=llvm",
        "--verify-llvm",
        f"--opt={opt}",
        "-o",
        str(out_path),
    ]
    build_res = subprocess.run(build_cmd, capture_output=True, text=True, timeout=90)
    assert build_res.returncode == 0, (build_cmd, build_res.stdout, build_res.stderr)

    run_res = subprocess.run([str(out_path)], capture_output=True, text=True, timeout=15)
    return run_res


DYN_OPTION_SOURCE = """trait Speaker {
    @no_suspend
    @no_alloc
    fn speak(self) -> i64
}

struct Bell { tone: i64 }

impl Speaker for Bell {
    @no_suspend
    @no_alloc
    fn speak(self) -> i64 {
        return self.tone
    }
}

fn make_dyn(flag: bool) -> Option[dyn Speaker] {
    if flag {
        let s: dyn Speaker = Bell { tone: 42 }
        return Some(s)
    }
    return None
}

fn make_dyn_with_defer(flag: bool) -> Option[dyn Speaker] {
    defer { println("dyn_defer_once") }
    if flag {
        let s: dyn Speaker = Bell { tone: 77 }
        return Some(s)
    }
    return None
}

fn main() -> i64 {
    assert_eq(builtin.size_of[dyn Speaker](), 16)
    assert_eq(builtin.size_of[Option[dyn Speaker]](), 16)

    let some_dyn = make_dyn(true)
    let none_dyn = make_dyn(false)
    let some_val = match some_dyn {
        Some(speaker) => speaker.speak(),
        None => 0,
    }
    let none_val = match none_dyn {
        Some(speaker) => speaker.speak(),
        None => 19,
    }
    assert_eq(some_val, 42)
    assert_eq(none_val, 19)

    let defer_some = make_dyn_with_defer(true)
    let defer_none = make_dyn_with_defer(false)
    assert_eq(match defer_some { Some(speaker) => speaker.speak(), None => 0 }, 77)
    assert_eq(match defer_none { Some(speaker) => speaker.speak(), None => 88 }, 88)

    println("dyn_ok")
    return 0
}
"""


REF_OPTION_SOURCE = """struct Entry { value: i64 }

fn pick_ref(entry: ref Entry, take: bool) -> Option[ref Entry] {
    if take {
        return Some(entry)
    }
    return None
}

fn pick_ref_with_defer(entry: ref Entry, take: bool) -> Option[ref Entry] {
    defer { println("ref_defer_once") }
    if take {
        return Some(entry)
    }
    return None
}

fn main() -> i64 {
    assert_eq(builtin.size_of[ref Entry](), 8)
    assert_eq(builtin.size_of[Option[ref Entry]](), 8)

    let item: ref Entry = new Entry { value: 33 }
    let fallback: ref Entry = new Entry { value: 99 }

    let some_ref = pick_ref(item, true)
    let none_ref = pick_ref(item, false)
    assert_eq(match some_ref { Some(e) => e.value, None => 0 }, 33)
    assert_eq(match none_ref { Some(e) => e.value, None => 99 }, 99)
    assert_eq((some_ref ?? fallback).value, 33)
    assert_eq((none_ref ?? fallback).value, 99)

    let defer_some = pick_ref_with_defer(item, true)
    let defer_none = pick_ref_with_defer(item, false)
    assert_eq(match defer_some { Some(e) => e.value, None => 0 }, 33)
    assert_eq(match defer_none { Some(e) => e.value, None => 55 }, 55)

    println("ref_ok")
    return 0
}
"""


TAGGED_OPTION_AND_RESULT_SOURCE = """fn make_i64(take: bool) -> Option[i64] {
    defer { println("opt_defer_once") }
    if take {
        return Some(123)
    }
    return None
}

fn make_result(ok: bool) -> Result[i64, i64] {
    defer { println("res_defer") }
    errdefer { println("res_errdefer") }
    if ok {
        return Ok(55)
    }
    return Err(7)
}

fn main() -> i64 {
    let some_i64 = make_i64(true)
    let none_i64 = make_i64(false)
    assert_eq(match some_i64 { Some(v) => v, None => 0 }, 123)
    assert_eq(match none_i64 { Some(v) => v, None => 456 }, 456)

    let ok_res = make_result(true)
    let err_res = make_result(false)
    assert_eq(match ok_res { Ok(v) => v, Err(_) => 0 }, 55)
    assert_eq(match err_res { Ok(_) => 0, Err(e) => e }, 7)

    println("tagged_ok")
    return 0
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_nullable_dyn_option_return_and_defer(tmp_path: Path, opt: int):
    result = build_and_run(tmp_path, "dyn_option", DYN_OPTION_SOURCE, opt)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.splitlines() == [
        "dyn_defer_once",
        "dyn_defer_once",
        "dyn_ok",
    ]


@pytest.mark.parametrize("opt", [0, 2])
def test_nullable_ref_option_return(tmp_path: Path, opt: int):
    result = build_and_run(tmp_path, "ref_option", REF_OPTION_SOURCE, opt)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.splitlines() == [
        "ref_defer_once",
        "ref_defer_once",
        "ref_ok",
    ]


@pytest.mark.parametrize("opt", [0, 2])
def test_tagged_option_and_result_errdefer_preserved(tmp_path: Path, opt: int):
    result = build_and_run(tmp_path, "tagged_option_result", TAGGED_OPTION_AND_RESULT_SOURCE, opt)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.splitlines() == [
        "opt_defer_once",
        "opt_defer_once",
        "res_defer",
        "res_errdefer",
        "res_defer",
        "tagged_ok",
    ]
