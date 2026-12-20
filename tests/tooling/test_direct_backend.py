"""Exercise the live kova CLI and optionally benchmark both code generators."""

import argparse
import json
import os
from pathlib import Path
import platform
import statistics
import struct
import subprocess
import tempfile
import time


WASM_SOURCE = """\
fn scale(value: i32) -> i32 {
    let next = value.wrapping_add(7)
    return next.wrapping_mul(3)
}
@export("wrap32")
pub fn wrap32(value: i32) -> i32 { return scale(value) }
@export("wide")
pub fn wide(value: i64) -> i64 { return value.wrapping_add(9223372036854775807) }
fn main() -> i32 { return scale(7) }
"""

NATIVE_SOURCE = """\
extern "C" fn adjust(value: i64) -> i64
@export("w14_answer")
@io
pub fn answer(value: i64) -> i64 {
    let offset = value.wrapping_add(7)
    return unsafe { adjust(offset) }
}
"""

FALLBACK_SOURCE = """\
@export("choose")
pub fn choose(value: i32) -> i32 {
    if value == 0 { return 23 }
    return 87
}
fn main() -> i32 { return choose(0) }
"""

PIR_OBJECT_SOURCE = """\
@export("pir_answer")
pub fn answer(value: i64) -> i64 { return value.wrapping_add(7) }
fn main() -> i64 { return answer(35) }
"""

X86_TEXT_SOURCE = r"""
extern "C" fn keel_str_byte_len(text: String) -> i64
extern "C" fn keel_str_byte_at(text: String, index: i64) -> i64
extern "C" fn keel_str_slice_cstr(text: String, start: i64, end: i64) -> String

fn main() -> i64 {
    let text = "prefix\0suffix beyond the inline capacity"
    let size = unsafe { keel_str_byte_len(text) }
    let slice = unsafe { keel_str_slice_cstr(text, 3, size) }
    if unsafe { keel_str_byte_len(slice) } != size - 3 { return 1 }
    if unsafe { keel_str_byte_at(slice, 3) } != 0 { return 2 }
    if unsafe { keel_str_byte_at(slice, 4) } != 115 { return 3 }
    if slice != "fix\0suffix beyond the inline capacity" { return 4 }
    return 0
}
"""

WASM = ("--target=wasm32-unknown-unknown",)
ELF = ("--target=linux-aarch64", "--emit-obj")
ARM_HOST = platform.machine().lower() in {"aarch64", "arm64"}


def run(command, cwd, env=None, status=0):
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == status, (command, result.returncode, result.stdout, result.stderr)
    return result


class Fixture:
    def __init__(self, compiler, node, root):
        self.compiler = compiler
        self.node = node
        self.root = root
        self.env = dict(
            os.environ, KEEL_NO_CACHE="1", KEEL_NOOP_FASTPATH="0",
            KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0",
        )

    def compile(self, source, output, target, backend=None, timings=True, status=0):
        command = [self.compiler, "build", source, *target, "-o", output]
        if backend is not None:
            command.append(f"--backend={backend}")
        if timings:
            command.append("--timings")
        return run(command, self.root, self.env, status)

    def wasm(self, output, assertions):
        run([self.node, "-e", """
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const moduleObject = new WebAssembly.Module(readFileSync(process.argv[1]));
const instance = new WebAssembly.Instance(moduleObject, {});
const exp = instance.exports;
""" + assertions, output], self.root)


def elf_sections(path):
    data = path.read_bytes()
    assert data[:7] == b"\x7fELF\x02\x01\x01"
    assert struct.unpack_from("<HH", data, 16) == (1, 183)  # ET_REL, EM_AARCH64
    table, = struct.unpack_from("<Q", data, 40)
    entry_size, count, names_index = struct.unpack_from("<HHH", data, 58)
    assert entry_size == 64 and 0 < names_index < count
    headers = [struct.unpack_from("<IIQQQQIIQQ", data, table + entry_size * i) for i in range(count)]
    names_start = headers[names_index][4]
    sections = {}
    for name, _, _, _, offset, size, *_ in headers:
        end = data.index(b"\0", names_start + name)
        sections[data[names_start + name:end].decode()] = data[offset:offset + size]
    return sections


def verify_native(path):
    sections = elf_sections(path)
    words = struct.unpack(f"<{len(sections['.text']) // 4}I", sections[".text"])
    assert words[:3] == (0xA9BF7BFD, 0x910003FD, 0xD100C3FF)  # stp, mov, sub sp,sp,#48
    assert 0xD28000E9 in words  # mov x9,#7
    assert 0x8B0A0129 in words  # add x9,x9,x10
    assert words[-3:] == (0x910003BF, 0xA8C17BFD, 0xD65F03C0)  # mov, ldp, ret

    strings = sections[".strtab"]
    symbols = []
    for name, info, _, section, offset, size in struct.iter_unpack("<IBBHQQ", sections[".symtab"]):
        end = strings.index(b"\0", name)
        symbols.append((strings[name:end].decode(), info, section, offset, size))
    assert ("w14_answer", 0x12, 1, 0, len(sections[".text"])) in symbols
    assert ("keel_fn_answer", 0x12, 1, 0, len(sections[".text"])) in symbols
    offset, relocation, addend = struct.unpack("<QQq", sections[".rela.text"])
    assert addend == 0 and relocation & 0xFFFFFFFF == 283  # R_AARCH64_CALL26
    assert symbols[relocation >> 32][0:3] == ("adjust", 0x10, 0)
    assert words[offset // 4] == 0x94000000  # bl, resolved by the linker

    assert sections[".debug_abbrev"]
    for name in (".debug_info", ".debug_line"):
        size, version = struct.unpack_from("<IH", sections[name])
        assert size == len(sections[name]) - 4 and version == 5
    info_relocs = {info & 0xFFFFFFFF for _, info, _ in struct.iter_unpack("<QQq", sections[".rela.debug_info"])}
    assert info_relocs == {257, 258}  # R_AARCH64_ABS64, R_AARCH64_ABS32
    offset, line_reloc, _ = struct.unpack("<QQq", sections[".rela.debug_line"])
    assert offset > 0 and line_reloc & 0xFFFFFFFF == 257

    frame = sections[".eh_frame"]
    cie_size, cie_id = struct.unpack_from("<II", frame)
    assert cie_id == 0 and frame[8:15] == b"\x01zR\0\x01\x78\x1e"  # x30 return register
    fde = cie_size + 4
    fde_size, cie_pointer, _, address_range = struct.unpack_from("<IIII", frame, fde)
    assert cie_pointer == fde + 4 and address_range == len(sections[".text"])
    assert frame[fde + 4 + fde_size:] == bytes(4)
    offset, frame_reloc, addend = struct.unpack("<QQq", sections[".rela.eh_frame"])
    assert offset == fde + 8 and frame_reloc & 0xFFFFFFFF == 261 and addend == 0  # R_AARCH64_PREL32


def verify_x86_verified_pir_objects(fixture):
    for target, output, kind in (
        ("x86_64-unknown-linux-gnu", "verified-pir.o", "elf"),
        ("x86_64-pc-windows-msvc", "verified-pir.obj", "coff"),
    ):
        result = run(
            [fixture.compiler, "build", "pir_object.kova", f"--target={target}",
             "--emit-obj", "--backend=direct-strict", "--timings", "--format=json", "-o", output],
            fixture.root, dict(fixture.env, KOVA_STAGE_MEM_TRACE="1"),
        )
        data = (fixture.root / output).read_bytes()
        if kind == "elf":
            assert data[:7] == b"\x7fELF\x02\x01\x01", data[:20]
            assert struct.unpack_from("<HH", data, 16) == (1, 62)  # ET_REL, EM_X86_64
            assert struct.unpack_from("<H", data, 60)[0] > 0  # section count
        else:
            machine, sections, _, _, _, optional_size, _ = struct.unpack_from("<HHIIIHH", data)
            assert machine == 0x8664 and sections > 0 and optional_size == 0, data[:20]
            assert b".text" in data[20:20 + sections * 40]
        released = result.stderr.find("pir_frontend_released")
        direct = result.stderr.find("pir_direct_codegen")
        typed = result.stderr.find("kova stage memory body: frontend_typed_hir_without_kir main\n")
        assert 0 <= typed < released < direct, result.stderr
        assert "pir_default_codegen" not in result.stderr
        timing = json.loads(result.stdout.splitlines()[-1])
        assert timing["kir_materialization_skipped"] is True, timing


def verify(fixture):
    verify_x86_verified_pir_objects(fixture)
    direct = fixture.compile("wasm.kova", "direct.wasm", WASM, "direct")
    assert "backend: direct (wasm32)" in direct.stderr, direct.stderr
    wasm_assertions = """
assert.equal(exp.keel_fn_main(), 42);
assert.equal(exp.wrap32(2147483647), -2147483630);
assert.equal(exp.wide(1n), -9223372036854775808n);
"""
    fixture.wasm("direct.wasm", wasm_assertions)
    fixture.compile("wasm.kova", "llvm.wasm", WASM)
    default_wasm = (fixture.root / "llvm.wasm").read_bytes()
    llvm = fixture.compile("wasm.kova", "llvm.wasm", WASM, "llvm")
    assert "backend: direct" not in llvm.stderr, llvm.stderr
    fixture.wasm("llvm.wasm", wasm_assertions)
    assert (fixture.root / "llvm.wasm").read_bytes() == default_wasm

    native = fixture.compile("native.kova", "direct.o", ELF, "direct")
    assert "backend: direct (aarch64 ELF64)" in native.stderr, native.stderr
    verify_native(fixture.root / "direct.o")
    implicit = fixture.compile("native.kova", "implicit.o", ("--target=aarch64",), "direct")
    assert "backend: direct (aarch64 ELF64)" in implicit.stderr, implicit.stderr
    assert (fixture.root / "implicit.o").read_bytes() == (fixture.root / "direct.o").read_bytes()

    fallback = fixture.compile("fallback.kova", "fallback.wasm", WASM, "direct")
    assert "backend: direct -> llvm (unsupported KIR" in fallback.stderr, fallback.stderr
    fixture.wasm("fallback.wasm", "assert.equal(exp.keel_fn_main(), 23); assert.equal(exp.choose(1), 87);")
    fallback_wasm = (fixture.root / "fallback.wasm").read_bytes()
    fixture.compile("fallback.kova", "fallback.wasm", WASM, "llvm")
    assert (fixture.root / "fallback.wasm").read_bytes() == fallback_wasm
    if ARM_HOST:
        fallback = fixture.compile("fallback.kova", "fallback.o", ELF, "direct")
        assert "backend: direct -> llvm (unsupported KIR" in fallback.stderr, fallback.stderr
        sections = elf_sections(fixture.root / "fallback.o")
        assert any(data for name, data in sections.items() if name == ".text" or name.startswith(".text."))
        native = fixture.compile("native.kova", "native.o", ("--emit-obj",), "direct")
        assert "backend: direct (aarch64 ELF64)" in native.stderr, native.stderr
        verify_native(fixture.root / "native.o")

    # Verification requires LLVM. The permissive preference falls back, while
    # strict mode rejects the same capability gap without producing an output.
    verified = fixture.compile("wasm.kova", "verified.wasm", (*WASM, "--verify-llvm"), "direct")
    assert "backend: direct -> llvm (target or build options require LLVM)" in verified.stderr, verified.stderr
    fixture.wasm("verified.wasm", wasm_assertions)
    strict = fixture.compile("wasm.kova", "strict.wasm", (*WASM, "--verify-llvm"), "direct-strict", status=1)
    assert "direct-strict backend does not support" in strict.stderr, strict.stderr
    assert not (fixture.root / "strict.wasm").exists()

    # Object planning and emitter failures are separate strict rejection paths.
    for target, name in ((ELF, "arm"), (("--target=x86_64-unknown-linux-gnu", "--emit-obj"), "x86")):
        strict_object = fixture.compile("native.kova", f"strict-{name}.o", target, "direct-strict")
        assert "backend: direct (" in strict_object.stderr, strict_object.stderr
        unsupported = fixture.compile("native.kova", f"unsupported-{name}.o",
                                      (*target, "--verify-llvm"), "direct-strict", status=1)
        assert "direct-strict backend does not support the requested target or build flags" in unsupported.stderr
        assert not (fixture.root / f"unsupported-{name}.o").exists()

    fallback_object = fixture.compile("fallback.kova", "fallback-cross.o", ELF, "direct")
    assert "backend: direct -> llvm (unsupported KIR" in fallback_object.stderr, fallback_object.stderr
    assert (fixture.root / "fallback-cross.o").read_bytes()[:4] == b"\x7fELF"
    failed = fixture.compile("fallback.kova", "strict-failed.o", ELF, "direct-strict", status=1)
    assert "direct-strict backend failed: unsupported KIR" in failed.stderr, failed.stderr
    assert not (fixture.root / "strict-failed.o").exists()

    invalid = fixture.compile("wasm.kova", "invalid.wasm", WASM, "invalid", status=2)
    assert "--backend" in invalid.stderr and not (fixture.root / "invalid.wasm").exists()

    x86 = ("--target=x86_64-unknown-linux-gnu",)
    compiled = fixture.compile("x86_text.kova", "x86_text.o", (*x86, "--emit-obj"), "direct")
    assert "backend: direct (x86_64 ELF64)" in compiled.stderr, compiled.stderr
    obj = (fixture.root / "x86_text.o").read_bytes()
    for symbol in (b"keel_str_value_byte_len", b"keel_str_value_byte_at", b"keel_str_value_slice_bytes"):
        assert symbol + b"\0" in obj, symbol
    if platform.system() == "Linux" and platform.machine() == "x86_64":
        linked = fixture.compile("x86_text.kova", "x86_text", x86, "direct")
        assert "backend: direct (x86_64 ELF64 + native link)" in linked.stderr, linked.stderr
        run([fixture.root / "x86_text"], fixture.root)


def benchmark(fixture, runs):
    cases = [("Wasm32", "wasm.kova", "bench.wasm", (*WASM, "--wasm-bridge=none"))]
    if ARM_HOST:
        cases.append(("AArch64 ELF64", "native.kova", "bench.o", ELF))
    for label, source, output, target in cases:
        samples = {"llvm": [], "direct": []}
        for i in range(runs + 3):
            order = ("llvm", "direct") if i % 2 == 0 else ("direct", "llvm")
            for backend in order:
                (fixture.root / output).unlink(missing_ok=True)
                start = time.perf_counter_ns()
                fixture.compile(source, output, target, backend, timings=False)
                if i >= 3:
                    samples[backend].append((time.perf_counter_ns() - start) / 1_000_000)
        llvm, direct = (statistics.median(samples[key]) for key in ("llvm", "direct"))
        print(f"{label} ({runs} runs each) LLVM {llvm:.3f} ms, direct {direct:.3f} ms, {llvm / direct:.3f}x")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("node", type=Path)
    parser.add_argument("--bench-runs", type=int, default=0)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="kova-direct-backend-") as directory:
        root = Path(directory)
        for name, source in (("wasm", WASM_SOURCE), ("native", NATIVE_SOURCE),
                             ("fallback", FALLBACK_SOURCE), ("x86_text", X86_TEXT_SOURCE),
                             ("pir_object", PIR_OBJECT_SOURCE)):
            (root / f"{name}.kova").write_text(source, encoding="utf-8")
        fixture = Fixture(args.compiler.absolute(), args.node.absolute(), root)
        verify(fixture)
        print("Direct Wasm32, AArch64 ELF64/DWARF5, x86-64 text lowering, and LLVM fallback verified")
        if args.bench_runs > 0:
            benchmark(fixture, args.bench_runs)


if __name__ == "__main__":
    main()
