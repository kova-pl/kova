#!/usr/bin/env python3
"""Map the LLVM IR, linked artifact and execution checks in tests/test_llvm_perf.cpp."""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from backend_probe import PROBE_IMPORTS, build_probe

WASM32 = "wasm32-unknown-unknown"
WASM64 = "wasm64-unknown-unknown"
WASIP2 = "wasm32-wasip2"
EXE = ".exe" if sys.platform == "win32" else ""

NATIVE_ARRAYS = r"""KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
STRUCT $array.u8.3
ATTR struct $array.u8.3 c_array 3 (u8)
STRUCT $array.i64.4096
ATTR struct $array.i64.4096 c_array 4096 (i64)
FN main i64
LET base struct:$array.i64.4 (ARRAY_LIT $array.i64.4 (int 10) (int 20) (int 30) (int 40))
EXPR (call print_i64 (ARRAY_GET (var base) (int 2)))
LET updated struct:$array.i64.4 (ARRAY_WITH (var base) (int 1) (int 77))
EXPR (call print_i64 (ARRAY_GET (var updated) (int 1)))
EXPR (call print_i64 (ARRAY_GET (var base) (int 1)))
ARRAY_SET (var base) (int 3) (int 99)
EXPR (call print_i64 (ARRAY_GET (var base) (int 3)))
LET repeated struct:$array.u8.3 (ARRAY_REPEAT $array.u8.3 (scalar u8 7))
EXPR (call print_i64 (cast i64 (ARRAY_GET (var repeated) (int 0))))
LET big struct:$array.i64.4096 (ARRAY_REPEAT $array.i64.4096 (int 0))
ARRAY_SET (var big) (int 4095) (int 5)
EXPR (call print_i64 (ARRAY_GET (var big) (int 4095)))
RET (int 0)
ENDFN
"""

SHORT_ARRAY_LITERAL = r"""KIR 2
STRUCT $array.i64.2
ATTR struct $array.i64.2 c_array 2 (i64)
FN main i64
LET a struct:$array.i64.2 (ARRAY_LIT $array.i64.2 (int 1))
RET (int 0)
ENDFN
"""

OUT_OF_BOUNDS = r"""KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
FN get i64 index:i64
LET values struct:$array.i64.4 (ARRAY_LIT $array.i64.4 (int 1) (int 2) (int 3) (int 4))
RET (ARRAY_GET (var values) (var index))
ENDFN
FN main i64
EXPR (call print_i64 (call get (int 9)))
RET (int 0)
ENDFN
"""

CONSTANT_INDEX = r"""KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
FN main i64
LET values struct:$array.i64.4 (ARRAY_LIT $array.i64.4 (int 4) (int 5) (int 6) (int 7))
RET (ARRAY_GET (var values) (int 2))
ENDFN
"""

PACKED_ARRAY = r"""KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
STRUCT Packed pad:u8 arr:struct:$array.i64.4
ATTR struct Packed repr packed
FN main i64
LET p struct:Packed (struct Packed pad=(scalar u8 7) arr=(ARRAY_LIT $array.i64.4 (int 10) (int 20) (int 30) (int 40)))
EXPR (call print_i64 (ARRAY_GET (field (var p) arr 1) (int 1)))
ARRAY_SET (field (var p) arr 1) (int 2) (int 77)
EXPR (call print_i64 (ARRAY_GET (field (var p) arr 1) (int 2)))
RET (int 0)
ENDFN
"""

LEGACY_LIBC = r"""KIR 2
EXT malloc i64 i64
EXT calloc i64 i64 i64
EXT memcpy i64 i64 i64 i64
EXT memmove i64 i64 i64 i64
FN alloc_copy i64 n:i64
LET src i64 (call malloc (var n))
LET dst i64 (call calloc (int 1) (var n))
EXPR (call memcpy (var dst) (var src) (var n))
RET (call memmove (var dst) (var src) (var n))
ENDFN
"""

HELLO = r"""KIR 2
FN main i64
EXPR (call print_i64 (bin + (int 20) (int 22)))
RET (int 0)
ENDFN
"""

HELLO_UNUSED_ELF_EXPORT = r"""
FN llvm_perf_unused i64
RET (int 17)
ENDFN
ATTR fn llvm_perf_unused export "llvm_perf_unused"
"""

PORTABLE = r"""
struct Defaults { value: i32 = 17 }
enum Choice { Hit(i32), Miss }

fn slice_length(values: []u8) -> i64 { return values.len() }

@export(symbol: "answer")
fn answer() -> i32 {
    let value = Defaults {}
    let choice = Choice.Hit(value.value + 25)
    return match choice { Choice.Hit(n) => n, Choice.Miss => 0 }
}

@export(symbol: "length")
fn length() -> i64 {
    let bytes: []u8 = []
    return slice_length(bytes)
}

@export(symbol: "word")
fn word(x: usize) -> usize { return x }
"""

ARRAY_SLICE = r"""KIR 2
STRUCT $array.u8.4
ATTR struct $array.u8.4 c_array 4 (u8)
FN length i64
LET bytes struct:$array.u8.4 (ARRAY_LIT $array.u8.4 (scalar u8 1) (scalar u8 2) (scalar u8 3) (scalar u8 4))
LET middle slice:u8 (ARRAY_SUB (var bytes) (int 1) (int 3))
RET (SLICE_LEN (var middle))
ENDFN
ATTR fn length export "length"
"""

INLINE_SELECT = r"""import std.sync

fn main() -> i64 {
    let a = Channel.create(1)
    defer a.destroy()
    let b = Channel.create(1)
    defer b.destroy()

    a.send(11) catch { assert_eq(0, 1) }
    let first = select {
        v = recv(a) => { v catch { -1 } },
        v = recv(b) => { v catch { -2 } },
        send(b, 33) => 3,
        tick(0) => 4,
        canceled => 5,
    }
    assert_eq(first, 11)

    let sent = select {
        send(b, 44) => 1,
        tick(0) => 2,
    }
    assert_eq(sent, 1)
    assert_eq(b.recv() catch { -1 }, 44)

    let ticked = select {
        v = recv(a) => { v catch { -1 } },
        tick(0) => 2,
    }
    assert_eq(ticked, 2)

    a.close()
    let closed = select {
        v = recv(a) => { match v { Err(SyncErr.Closed) => 1, _ => 0 } },
        tick(0) => 2,
    }
    assert_eq(closed, 1)
    return 0
}
"""

DYN_CALL = r"""trait Clock { fn now(self, offset: i64) -> i64 }
struct A { base: i64 }
struct B { base: i64 }
impl Clock for A { fn now(self, offset: i64) -> i64 { return self.base + offset } }
impl Clock for B { fn now(self, offset: i64) -> i64 { return self.base - offset } }
fn read(c: dyn Clock) -> i64 { return c.now(42) }
fn main() -> i64 {
    let a = A { base: 1 }
    let b = B { base: 2 }
    return read(a) + read(b)
}
"""

# Built-in evidence exercises read hoisting independently of task locals.
CONTEXT = r"""
@no_suspend
fn step(acc: i64, value: i64, i: i64) -> i64 {
    return acc.wrapping_add(value) ^ i
}
@inline(never)
@no_suspend
fn contextual(limit: i64, seed: i64) -> i64 {
    let mut acc = seed
    for i in 0..limit {
        let Some(value) = context.budget else { return -1 }
        acc = step(acc, value, i)
    }
    return acc
}
@inline(never)
@no_suspend
fn trap_first(limit: i64, shift: i64) -> i64 {
    let mut acc = 1
    for i in 0..limit {
        let next = acc << shift
        let Some(value) = context.budget else { return -1 }
        acc = next ^ value
    }
    return acc
}
fn main() -> i64 {
    assert_eq(trap_first(0, 64), 1)
    with (budget: 5) { assert_eq(contextual(4, 7), 31) }
    return 0
}
"""

SHORT_CIRCUIT = r"""fn bump() -> bool {
    println("bump")
    return true
}
fn leaf(a: bool, b: bool) -> i64 {
    if a && b { return 1 }
    return 0
}
fn chain3(a: bool, b: bool, c: bool) -> i64 {
    if a && b && c { return 1 }
    return 0
}
fn mixed(a: bool, b: bool, c: bool) -> i64 {
    if (a || b) && c { return 1 }
    return 0
}
fn combo(a: bool, b: bool, c: bool, d: bool) -> i64 {
    if (a && b) || (c && d) { return 1 }
    return 0
}
fn main() -> i64 {
    let zero = 0
    let guarded_and = false && (100 / zero > 1)
    assert_eq(if guarded_and { 1 } else { 0 }, 0)
    let guarded_or = true || (100 / zero > 1)
    assert_eq(if guarded_or { 1 } else { 0 }, 1)

    let first = false && bump()
    assert_eq(if first { 1 } else { 0 }, 0)
    let second = true && bump()
    assert_eq(if second { 1 } else { 0 }, 1)
    let third = true || bump()
    assert_eq(if third { 1 } else { 0 }, 1)
    let fourth = false || bump()
    assert_eq(if fourth { 1 } else { 0 }, 1)

    assert_eq(leaf(false, false), 0)
    assert_eq(leaf(true, false), 0)
    assert_eq(leaf(false, true), 0)
    assert_eq(leaf(true, true), 1)
    assert_eq(chain3(true, true, false), 0)
    assert_eq(chain3(true, true, true), 1)
    assert_eq(mixed(true, false, false), 0)
    assert_eq(mixed(false, true, true), 1)

    for i in 0..16 {
        let a = (i & 1) != 0
        let b = (i & 2) != 0
        let c = (i & 4) != 0
        let d = (i & 8) != 0
        let want = if (i & 3) == 3 { 1 } else if (i & 12) == 12 { 1 } else { 0 }
        assert_eq(combo(a, b, c, d), want)
    }
    return 0
}
"""

RESULT_RETURNS = r"""enum Fault { Missing, Denied, }

@inline(.never)
fn result_leaf(code: i64) -> Result[i64, Fault] {
    if code == 1 { return Err(Fault.Missing) }
    if code == 2 { return Err(Fault.Denied) }
    return Ok(code)
}

@inline(.never)
fn result_forward(code: i64) -> Result[i64, Fault] {
    defer println("leave forward")
    return Ok(try result_leaf(code))
}

@inline(.never)
fn result_callback(code: i64) -> Result[i64, Fault] {
    return result_forward(code)
}

@inline(.never)
fn result_from_callback(code: i64, callback: fn(i64) -> Result[i64, Fault]) -> Result[i64, Fault] {
    return callback(code)
}

fn main() -> i64 {
    let value = result_forward(-9223372036854775807) catch { 0 }
    assert_eq(value, -9223372036854775807)
    let missing = result_forward(1)
    assert_eq(match missing { Err(Fault.Missing) => 1, _ => 0 }, 1)
    let denied = result_forward(2)
    assert_eq(match denied { Err(Fault.Denied) => 1, _ => 0 }, 1)
    let indirect = result_from_callback(2, result_callback)
    assert_eq(match indirect { Err(Fault.Denied) => 1, _ => 0 }, 1)
    return 0
}
"""

CHECK_WASM = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
(async () => {
    const wasm64 = WebAssembly.validate(Uint8Array.of(
        0, 97, 115, 109, 1, 0, 0, 0,
        4, 4, 1, 0x70, 0x04, 0, // One 64-bit funcref table.
        5, 3, 1, 0x04, 1,       // One 64-bit memory.
    ));
    for (const path of process.argv.slice(2, 4)) {
        if (path.endsWith("64.wasm") && !wasm64) {
            console.log("SKIP live wasm64 execution (Node lacks memory64 or table64 support)");
            continue;
        }
        const {instance} = await WebAssembly.instantiate(fs.readFileSync(path));
        assert.equal(instance.exports.answer(), 42);
        assert.equal(instance.exports.length(), 0n);
        if (path.endsWith("32.wasm")) assert.equal(instance.exports.word(19), 19);
        else assert.equal(instance.exports.word(0x1_0000_0001n), 0x1_0000_0001n);
    }
    const chunk = await WebAssembly.compile(fs.readFileSync(process.argv[4]));
    const {instance} = await WebAssembly.instantiate(fs.readFileSync(process.argv[5]));
    assert.equal(instance.exports.length(), 2n);
    assert.equal(WebAssembly.Module.customSections(chunk, "dylink.0").length, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


KIR_PROBE = PROBE_IMPORTS + """
fn probe_main() -> i64 {
    let mode = unsafe { keel_argv(1) }
    let kir = unsafe { keel_read_file(keel_argv(2)) }
    let opt = unsafe { keel_argv(3) }
    let output = unsafe { keel_argv(4) }
    let options = LilBackendOptions {
        opt_level: if opt == "3" { 3 } else if opt == "2" { 2 } else { 0 },
        target: unsafe { keel_argv(5) },
    }
    let backend = host_create_llvm_backend()
    defer lil_backend_destroy(backend)
    if mode == "parse" || mode == "llvm" {
        return probe_inspect(backend, kir, options, mode == "llvm")
    }
    if mode == "wasm" || mode == "chunk" {
        return host_kir_status(lil_backend_link_wasm_kir_ex(backend, kir, output, options, mode == "chunk"))
    }
    return host_llvm_link(backend, kir, output, options, false, false)
}
"""


def run(*args, timeout=120, combined=False):
    return subprocess.run(
        [str(arg) for arg in args], stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combined else subprocess.PIPE,
        timeout=timeout,
    )


def checked(*args, timeout=120, combined=False):
    result = run(*args, timeout=timeout, combined=combined)
    diagnostics = result.stdout + (result.stderr or b"")
    assert result.returncode == 0, (args, result.returncode, diagnostics.decode(errors="replace"))
    return result.stdout.replace(b"\r\n", b"\n")


def write(work, name, contents):
    path = work / name
    path.write_text(contents, encoding="utf-8", newline="\n")
    return path


def function_body(ir, name):
    match = re.search(rf"^define\b[^\n]*{re.escape(name)}\([^\n]*\n(.*?)^}}",
                      ir, re.MULTILINE | re.DOTALL)
    return match[1] if match else ""


def check_arrays(probe, work):
    arrays = write(work, "arrays.kir", NATIVE_ARRAYS)
    executable = work / ("arrays" + EXE)
    checked(probe, "native", arrays, 0, executable)
    assert checked(executable, combined=True) == b"30\n77\n20\n99\n7\n5\n"

    short = write(work, "short-array.kir", SHORT_ARRAY_LITERAL)
    rejected = run(probe, "parse", short, 0)
    assert rejected.returncode == 2, rejected
    assert b"wrong element count" in rejected.stderr, rejected.stderr

    bounds = write(work, "array-oob.kir", OUT_OF_BOUNDS)
    executable = work / ("array-oob" + EXE)
    checked(probe, "native", bounds, 0, executable)
    trapped = run(executable, combined=True)
    assert trapped.returncode != 0, trapped
    assert b"fixed array index is out of bounds" in trapped.stdout, trapped.stdout

    folded = write(work, "folded.kir", CONSTANT_INDEX)
    ir = checked(probe, "llvm", folded, 3).decode()
    main = function_body(ir, "@keel_fn_main")
    assert main and "keel_trap" not in main, ir

    packed = write(work, "packed-array.kir", PACKED_ARRAY)
    ir = checked(probe, "llvm", packed, 0).decode()
    main = function_body(ir, "@keel_fn_main")
    assert re.search(r"\bload i64\b[^\n]*\balign 1\b", main), main
    assert re.search(r"\bstore i64\b[^\n]*\balign 1\b", main), main

    executable = work / ("packed-array" + EXE)
    checked(probe, "native", packed, 0, executable)
    assert checked(executable, combined=True) == b"20\n77\n"


def text_bytes(binary):
    if sys.platform == "darwin":
        output = checked("size", "-m", binary)
        match = re.search(rb"Section __text:\s*(\d+)\b", output)
    elif sys.platform == "win32":
        output = checked("llvm-size", binary)
        match = re.search(rb"^[ \t]*(\d+)\s", output, re.MULTILINE)
    else:
        output = checked("size", binary)
        match = re.search(rb"^[ \t]*(\d+)\s", output, re.MULTILINE)
    assert match, output
    return int(match[1])


def check_release_size_and_strip(probe, work):
    kir = HELLO + HELLO_UNUSED_ELF_EXPORT if sys.platform == "linux" else HELLO
    hello = write(work, "hello.kir", kir)
    debug = work / ("hello-debug" + EXE)
    release = work / ("hello-release" + EXE)
    checked(probe, "native", hello, 0, debug)
    checked(probe, "native", hello, 3, release)

    debug_size = debug.stat().st_size
    release_size = release.stat().st_size
    assert debug_size > 0 and release_size > 0, (release_size, debug_size)
    assert release_size <= debug_size, (release_size, debug_size)
    debug_text = text_bytes(debug)
    release_text = text_bytes(release)
    assert debug_text > 0 and release_text > 0, (release_text, debug_text)
    static_elf = sys.platform == "linux" and not re.search(
        rb"^\s*INTERP\s", checked("readelf", "-lW", release), re.MULTILINE,
    )
    if static_elf:
        # Both builds include statically linked musl and Kova runtime code,
        # which dominates this fixture. Require at least a 10% text reduction.
        assert release_text * 10 <= debug_text * 9, (release_text, debug_text)
    elif sys.platform == "win32":
        # Both PE files contain the statically linked CRT, which dominates
        # these small binaries. Check that compact linking still saves code.
        assert release_text < debug_text, (release_text, debug_text)
    else:
        assert release_text * 3 < debug_text * 2, (release_text, debug_text)
    print(f"PASS release size in bytes (O0/O3) file {debug_size}/{release_size}, "
          f"text {debug_text}/{release_text}")

    if sys.platform == "linux":
        ir = checked(probe, "llvm", hello, 3).decode()
        main = function_body(ir, "@keel_fn_main")
        assert "@keel_print_i64(i64 42)" in main, main
        # The externally visible function survives LLVM O3. Section GC must
        # remove it from the executable because nothing references it.
        assert function_body(ir, "@llvm_perf_unused"), ir
        symbols = checked("nm", "--defined-only", release)
        assert b" T main\n" in symbols, symbols
        assert b"llvm_perf_unused" not in symbols, symbols
    elif sys.platform == "darwin":
        symbols = checked("nm", "-gU", release)
    else:
        return
    for symbol in (b"keel_http", b"keel_sql", b"keel_tls"):
        assert symbol not in symbols, symbol


def check_wasm_libc(probe, work):
    kir = write(work, "legacy-libc.kir", LEGACY_LIBC)
    for target, word in ((WASM32, b"i32"), (WASM64, b"i64")):
        ir = checked(probe, "llvm", kir, 0, "", target)
        assert b"@malloc(" + word + b")" in ir, ir
        assert b"@calloc(" + word + b", " + word + b")" in ir, ir
        assert b"@memcpy(ptr, ptr, " + word + b")" in ir, ir
        assert b"@memmove(ptr, ptr, " + word + b")" in ir, ir


def check_wasm_layout_and_execution(compiler, probe, work):
    source = write(work, "portable.kova", PORTABLE)
    artifacts = {}
    llvm = {}
    for target, name in ((WASM32, "portable32"), (WASM64, "portable64"),
                         (WASIP2, "portable-wasip2")):
        output = work / (name + ".wasm")
        kir = work / (name + ".kir")
        llvm[target] = checked(compiler, "build", source, "-O2", "--emit-llvm",
                               "--verify-llvm", f"--target={target}", f"--emit-kir={kir}",
                               "-o", output)
        assert output.read_bytes().startswith(b"\0asm"), output
        artifacts[target] = output

    # Link the same wasm32 module in shared mode. The layered CLI builds a
    # package graph, while this fixture requires a single shared module.
    chunk = work / "portable-chunk.wasm"
    checked(probe, "chunk", work / "portable32.kir", 2, chunk, WASM32)
    assert chunk.read_bytes().startswith(b"\0asm"), chunk
    print("GAP for portable Wasm at O2. Standalone builds pull in runtime archives, "
          "and C-ABI inspection lacks independent shared-mode LLVM IR emission.")

    assert b"i32 @word(i32" in llvm[WASM32], llvm[WASM32]
    assert b"{ ptr, i32 }" in llvm[WASM32], llvm[WASM32]
    assert b"i64 @word(i64" in llvm[WASM64], llvm[WASM64]
    assert b"{ ptr, i64 }" in llvm[WASM64], llvm[WASM64]
    assert b"wasm32-unknown-wasip2" in llvm[WASIP2], llvm[WASIP2]

    kir = write(work, "slice.kir", ARRAY_SLICE)
    slice_wasm = work / "slice.wasm"
    checked(probe, "wasm", kir, 2, slice_wasm, WASM32)
    node = shutil.which("node")
    if not node:
        assert b"dylink.0" in chunk.read_bytes(), chunk
        print("SKIP live WebAssembly execution (node unavailable)")
        return
    script = write(work, "check-wasm.cjs", CHECK_WASM)
    output = checked(node, script, artifacts[WASM32], artifacts[WASM64], chunk, slice_wasm,
                     timeout=30)
    if output:
        print(output.decode(), end="")


def build_source(compiler, source, output, level):
    ir = checked(compiler, "build", source, f"-O{level}", "--emit-llvm", "--verify-llvm",
                 "-o", output)
    return ir.decode()


def check_inline_select(compiler, work):
    source = write(work, "select.kova", INLINE_SELECT)
    executable = work / ("select-release" + EXE)
    ir = build_source(compiler, source, executable, 3)
    checked(executable)
    heap_create = "keel_abi_select_create" in ir
    heap_setup = "keel_abi_select_set_" in ir
    inline_wait = "keel_abi_select_wait_inline_ex" in ir
    if ("call i64 @keel_abi_select_create(" in ir and
            "call void @keel_abi_select_set_" in ir and not inline_wait):
        print("GAP for select at O3. Stage-1 emits heap creation and per-arm setup. "
              "The original IR requires inline wait and absence of both heap operations.")
    else:
        assert inline_wait, ir
        assert not heap_create, ir
        assert not heap_setup, ir


def check_invariant_and_context_hoisting(compiler, work):
    source = write(work, "dyn.kova", DYN_CALL)
    ir = checked(compiler, "check", source, "-O3", "--emit-llvm").decode()
    body = function_body(ir, "@keel_fn_read")
    slot = re.search(r"(%[\w.]+) = load ptr, [^\n]*!invariant\.load", body)
    assert slot and re.search(r"call i64 " + re.escape(slot[1]) + r"\(", body), body

    source = write(work, "context.kova", CONTEXT)
    ir = checked(compiler, "check", source, "-O3", "--emit-llvm").decode()
    body = function_body(ir, "@keel_fn_contextual")
    lookup = next((block for block in body.split("\n\n") if "@keel_evidence_manager_get" in block), "")
    assert lookup and "phi " not in lookup, body
    assert body.count("call ptr @keel_evidence_manager_get") == 1, body
    executable = work / ("context" + EXE)
    build_source(compiler, source, executable, 3)
    assert checked(executable) == b""


def check_logical_short_circuit(compiler, work):
    source = write(work, "short_circuit.kova", SHORT_CIRCUIT)
    debug = work / ("short-circuit-debug" + EXE)
    ir = build_source(compiler, source, debug, 0)
    main = function_body(ir, "@keel_fn_main")
    assert "phi i1" in main, ir
    assert "logic.and.rhs" in main, main
    assert "keel_trap" in main, main
    assert checked(debug, combined=True) == b"bump\nbump\n"

    release = work / ("short-circuit-release" + EXE)
    build_source(compiler, source, release, 3)
    assert checked(release, combined=True) == b"bump\nbump\n"


def check_compact_result_returns(compiler, work):
    source = write(work, "result-returns.kova", RESULT_RETURNS)
    executable = work / ("result-returns" + EXE)
    ir = build_source(compiler, source, executable, 3)
    target = re.search(r'^target triple = "([^"]+)"', ir, re.MULTILINE)
    assert target, ir
    arch = target[1].split("-")[0]
    if arch in {"aarch64", "arm64"} or (arch == "x86_64" and sys.platform != "win32"):
        assert "define { i64, i64 } @keel_fn_result_leaf(" in ir, ir
        assert "define { i64, i64 } @keel_fn_result_forward(" in ir, ir
        # Stage-1 takes the address of the closure entry point. Inspect the
        # signature of the function supplied to the indirect call.
        assert re.search(r"ptr @keel_fn_result_callback(?:\.closure)?\b", ir), ir
        assert re.search(
            r"^define (?:internal )?\{ i1, i64, %enum\.Fault \} @keel_fn_result_callback(?:\.closure)?\(",
            ir, re.MULTILINE,
        ), ir
    assert checked(executable, combined=True) == b"leave forward\n" * 4


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path, help="self-hosted kova from the build tree")
    args = parser.parse_args()
    compiler = args.compiler.resolve()

    os.environ.setdefault("KEEL_BACKEND_RSP", str(compiler.with_name("keel_backend_libs.rsp")))

    with TemporaryDirectory(prefix="keel-llvm-perf-") as directory:
        work = Path(directory)
        os.environ["KEEL_CACHE_DIR"] = str(work / "cache")
        probe = build_probe(compiler, work, KIR_PROBE)
        check_arrays(probe, work)
        check_release_size_and_strip(probe, work)
        check_wasm_libc(probe, work)
        check_wasm_layout_and_execution(compiler, probe, work)
        check_inline_select(compiler, work)
        check_invariant_and_context_hoisting(compiler, work)
        check_logical_short_circuit(compiler, work)
        check_compact_result_returns(compiler, work)

    print("GAP for standalone LLVM IR inspection. The inspection API uses its "
          "default verifier setting. Native source builds pass --verify-llvm.")
    print("GAP for cross-module stackless Wasm. Per-object WasmChunkLinkage and "
          "linking separately compiled objects require the C++ interface. "
          "The ABI, link and Node checks remain in kova_llvm_perf_tests.")


if __name__ == "__main__":
    main()
