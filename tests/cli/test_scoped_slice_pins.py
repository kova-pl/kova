"""A call-local freeze pin must be proved in ordinary user code as well."""

import os
import subprocess

import pytest


PIN = "unsafe { keel_coro_pin_freeze() }"
RELEASE = "defer { unsafe { keel_coro_unpin_freeze() } }"
YIELD = "unsafe { keel_coro_yield() }"
CALL = "apply[i64](out, |x| { return x + 1 })"
SOURCE = """extern "C" fn keel_coro_pin_freeze()
extern "C" fn keel_coro_unpin_freeze()
extern "C" fn keel_coro_yield()

@scoped(update)
fn apply[T](items: []mut T, update: fn(T) -> T) {
    unsafe { keel_coro_pin_freeze() }
    defer { unsafe { keel_coro_unpin_freeze() } }
    if items.len() == 0 { return }
    items[0] = update(items[0])
    unsafe { keel_coro_yield() }
}
fn main() -> i64 {
    let out: []mut i64 = [41, 0]
    apply[i64](out, |x| { return x + 1 })
    return out[0] - 42
}
"""


def test_local_scoped_slice_readback(kova):
    source = kova.source("main.kova", SOURCE)
    kova.run("check", source)
    kova.run("build", source, "-o", "readback")
    binary = kova.directory / ("readback.exe" if os.name == "nt" else "readback")
    subprocess.run([binary], check=True, timeout=30)


@pytest.mark.parametrize("before,after", [
    ("@scoped(update)", ""),
    (PIN, ""),
    (RELEASE, ""),
    (RELEASE, RELEASE + "\n    unsafe { keel_coro_unpin_freeze() }"),
    (PIN, YIELD + "\n    " + PIN),
    (CALL, YIELD + "\n    " + CALL),
    (CALL, CALL + "\n    " + YIELD),
    (CALL, "let alias = out\n    " + CALL.replace("(out,", "(alias,")),
    (CALL, "let view = out[0..1]\n    " + CALL.replace("(out,", "(view,")),
    (CALL, "let other: []mut i64 = [1]\n    " + CALL.replace("(out,", "(other,")),
])
def test_no_relief_without_exact_scoped_pin(kova, before, after):
    source = kova.source("main.kova", SOURCE.replace(before, after))
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0912" for d in diagnostics), diagnostics


@pytest.mark.parametrize("name", ["keel_coro_pin_freeze", "keel_coro_unpin_freeze"])
def test_same_spelled_local_function_is_not_the_runtime_abi(kova, name):
    forged = SOURCE.replace(f'extern "C" fn {name}()', f'fn {name}() {{}}')
    forged = forged.replace(f'unsafe {{ {name}() }}', f'{name}()')
    diagnostics = kova.diagnostics(kova.source("main.kova", forged))
    assert any(d["code"] == "E0912" for d in diagnostics), diagnostics


@pytest.mark.parametrize("change", ["out = [41, 0]", "rebind(mut out, other)"])
def test_pin_cannot_follow_a_rebound_descriptor(kova, change):
    text = SOURCE.replace("let out:", "let mut out:")
    text = text.replace("fn main()", "fn rebind(mut dst: []mut i64, src: []mut i64) { dst = src }\nfn main()")
    text = text.replace(CALL, "let other: []mut i64 = [41, 0]\n    " + change + "\n    " + CALL)
    diagnostics = kova.diagnostics(kova.source("main.kova", text))
    assert any(d["code"] == "E0912" for d in diagnostics), diagnostics
