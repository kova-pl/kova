"""Lift the actual Win64 comparison sequence from an AMD64 COFF object."""

from pathlib import Path
import struct
import tempfile

import z3 as z

from . import harness, numeric


def object_code():
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = harness.read(harness.HERE / "numeric.kova")
        harness.compile_source(work, source, "check", "--target=x86_64-pc-windows-msvc",
                               "--emit-cbpir", "win.cb")
        exe = work / "lower.exe"
        harness.build(work, harness.read(harness.HERE / "win64.kova"), exe, "--backend=llvm")
        harness.run(work, exe)
        return functions((work / "comparisons.obj").read_bytes())


def functions(obj):
    machine, sections, _, table, count, optional = struct.unpack_from("<HHIIIH", obj)
    if machine != 0x8664 or not sections or optional or obj[20:28].rstrip(b"\0") != b".text":
        raise ValueError("expected AMD64 COFF with .text first")
    size, start = struct.unpack_from("<II", obj, 20 + 16)
    strings = table + count * 18
    symbols = []
    index = 0
    while index < count:
        zero, offset, addr, section, kind, _, aux = struct.unpack_from(
            "<IIIhHBB", obj, table + index * 18)
        if section == 1 and kind == 0x20 and zero == 0:
            name = obj[strings + offset:].split(b"\0", 1)[0].decode("utf-8")
            symbols.append((addr, name.removeprefix("kova_fn_stage1_fv_backend__")))
        index += 1 + aux
    symbols.sort()
    ends = [addr for addr, _ in symbols[1:]] + [size]
    return {name: obj[start + addr:start + end] for (addr, name), end in zip(symbols, ends)}


# SETcc following CMP rcx from rax. Decode the condition independently of
# the probe name and expected signedness.
SETCC = {0x92: z.ULT, 0x93: z.UGE, 0x94: numeric.REL["eq"], 0x95: numeric.REL["ne"],
         0x96: z.ULE, 0x97: z.UGT, 0x9C: numeric.REL["lt"], 0x9D: numeric.REL["ge"],
         0x9E: numeric.REL["le"], 0x9F: numeric.REL["gt"]}


def lift(code, x, y):
    """Decode just the current leaf-function shape, rejecting unknown bytes."""
    pos = 0

    def take(n=1):
        nonlocal pos
        data = code[pos:pos + n]
        pos += n
        return int.from_bytes(data, "little")

    def expect(hex_bytes):
        nonlocal pos
        expected = bytes.fromhex(hex_bytes)
        if not code.startswith(expected, pos):
            raise ValueError(f"unexpected Win64 sequence at {pos:#x}, expected {hex_bytes}")
        pos += len(expected)

    expect("55 48 89 e5 48 81 ec")  # establish frame, sub rsp, imm32
    frame = take(4)
    slots = {}

    def slot():
        offset = take()
        if offset % 8 or offset + 8 > frame or offset >= 128:
            raise ValueError(f"unexpected stack offset {offset}")
        return offset

    # Indirect arguments via RCX, RDX. Copy through r11 to stack temporaries.
    for load, word in zip(("4c 8b 19", "4c 8b 59 08", "4c 8b 1a", "4c 8b 5a 08"),
                          (*reversed(numeric.words(x)), *reversed(numeric.words(y)))):
        expect(load)
        expect("4c 89 5c 24")
        slots[slot()] = word
    for _ in range(4):
        expect("4c 8b 5c 24")
        word = slots[slot()]
        expect("4c 89 5c 24")
        slots[slot()] = word

    def compare():
        expect("48 8b 44 24")
        left = slots[slot()]
        expect("48 8b 4c 24")
        right = slots[slot()]
        expect("48 39 c8")
        return left, right

    def setcc(pair):
        expect("0f")
        result = SETCC[take()](*pair)
        expect("c0 0f b6 c0")
        return result

    high = compare()
    expect("0f 84")  # JE low
    low_pc = take(4) + pos
    high_result = setcc(high)
    expect("e9")
    join_pc = take(4) + pos
    if pos != low_pc:
        raise ValueError("bad tie branch")
    low_result = setcc(compare())
    if pos != join_pc:
        raise ValueError("bad comparison join")
    expect("88 44 24")
    saved = slot()
    expect("0f b6 44 24")
    if slot() != saved:
        raise ValueError("wrong result slot")
    expect("e9 00 00 00 00 48 8d 65 00 5d c3")
    if pos != len(code):
        raise ValueError("unexpected bytes after return")
    return z.If(high[0] == high[1], low_result, high_result)
