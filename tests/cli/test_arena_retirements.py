"""Manager counters use the same runtime for compiler commands and user programs."""

import json
import os
import re
import subprocess

import pytest


SOURCE = """import std.mem.{ByteSize, ArenaMgr}
fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(102400))
    let text = with (mem: arena) {
        let value = "0123456789abcdefghij" + "0123456789abcdefghij"
        arena.evacuate(value)
    }
    let used = arena.used()
    println(f"{used}")
    arena.destroy()
    assert_eq(text, "0123456789abcdefghij0123456789abcdefghij")
    return 0
}
"""


def measure(directory, *command):
    output = directory / "counters.json"
    output.unlink(missing_ok=True)
    env = dict(os.environ, KEEL_BENCH_COUNTERS_OUT=str(output), KOVA_ARENA_WARN_BYTES="1",
               KEEL_NO_CACHE="1", KEEL_FRONTEND_CACHE="0", KEEL_NOOP_FASTPATH="0")
    result = subprocess.run(command, cwd=directory, env=env, capture_output=True,
                            text=True, check=True, timeout=90)
    report = json.loads(output.read_text())
    # Compare the aggregate against every actual teardown, including the
    # runtime root. Do not assume a particular number or size of compiler arenas.
    charges = [int(n) for n in re.findall(r"arena high-watermark: peak used_bytes=(\d+)", result.stderr)]
    assert charges, result.stderr
    assert report["arena_retirements"] == {
        "count": len(charges),
        "used_bytes_total": sum(charges),
        "single_arena_peak_bytes": max(charges),
    }
    return result.stdout, charges, report["logical_counters"]


@pytest.mark.parametrize("opt", [0, 2])
def test_native_program_arena_cost(kova, opt, monkeypatch):
    source = kova.source("charge.kova", SOURCE)
    binary = kova.directory / ("charge.exe" if os.name == "nt" else "charge")
    # Request the full runtime even at O2, as for kova bench.
    monkeypatch.setenv("KEEL_BENCH_BUILD", "1")
    kova.run("build", source, f"--opt={opt}", "--verify-llvm", "-o", binary)
    stdout, charges, logical = measure(kova.directory, binary)
    assert int(stdout) in charges
    assert logical["evacuate_calls"] == 1
    assert logical["evacuate_bytes"] == 40


def test_measured_compiler_lint(kova):
    source = kova.source("charge.kova", SOURCE)
    stdout, charges, logical = measure(kova.directory, kova.executable, "lint", source, "--format=json")
    assert json.loads(stdout)["error_count"] == 0
    assert len(charges) > 1
    assert logical["evacuate_bytes"] > 0


def test_byte_buffer_evacuation_counts_payload_once(kova):
    source = kova.source("buffer.kova", """import std.mem.{ByteSize, ArenaMgr}
extern "C" fn keel_bytes_from_str_owned(text: String) -> i64
extern "C" fn keel_bytes_evacuate(handle: i64) -> i64
extern "C" fn keel_bytes_destroy(handle: i64)
extern "C" fn keel_bytes_len(handle: i64) -> i64

fn main() {
    let data = unsafe { keel_bytes_from_str_owned("测试") }
    assert(data != 0)
    defer { unsafe { keel_bytes_destroy(data) } }
    let dest = ArenaMgr.create(ByteSize.b(65536))
    defer dest.destroy()
    with (mem: dest) {
        let copy = unsafe { keel_bytes_evacuate(data) }
        assert(copy != 0)
        assert_eq(unsafe { keel_bytes_len(copy) }, 6)
    }
}
""")
    binary = kova.directory / ("buffer.exe" if os.name == "nt" else "buffer")
    kova.run("build", source, "--opt=0", "--verify-llvm", "-o", binary)
    _, _, logical = measure(kova.directory, binary)
    assert logical["evacuate_calls"] == 1
    assert logical["evacuate_bytes"] == 6


def test_wire_inspection_releases_command_storage(kova):
    padding = "x" * 131072
    source = kova.source("wire.kova", f"package sample\n//{padding}\npub struct Shape {{ pub weight: i64 }}\n")
    stdout, charges, _ = measure(kova.directory, kova.executable,
                                 "inspect", "wire-shape", source, "--json")
    report = json.loads(stdout)
    assert report["kind"] == "wire-shape" and report["package"] == "sample"
    assert [item["name"] for item in report["types"]] == ["Shape"]
    # The source bytes must be charged to a retired domain. The number of
    # helper domains varies with cache and host paths.
    assert max(charges) >= len(padding)
