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


def lift(code, x, y):
    """Decode the Win64 FCA leaf, including the borrow between its two words."""
    pos = 0

    def take():
        nonlocal pos
        value = code[pos]
        pos += 1
        return value

    def accept(hex_bytes):
        nonlocal pos
        data = bytes.fromhex(hex_bytes)
        if not code.startswith(data, pos):
            return False
        pos += len(data)
        return True

    def expect(hex_bytes):
        if not accept(hex_bytes):
            raise ValueError(f"unexpected Win64 sequence at {pos:#x}, expected {hex_bytes}")

    expect("55 48 89 e5 48 83 ec")
    frame = take()
    slots = {}

    def slot(size=8):
        offset = take() - 256
        if offset % size or not -frame <= offset <= -size:
            raise ValueError(f"unexpected stack offset {offset}")
        return offset

    # FCA passes low/high words in RCX:RDX and R8:R9.
    for store, word in zip(("48 89 4d", "48 89 55", "4c 89 45", "4c 89 4d"),
                           (*reversed(numeric.words(x)), *reversed(numeric.words(y)))):
        expect(store)
        slots[slot()] = word

    def load(op):
        expect(op)
        return slots[slot()]

    lo, hi = load("48 8b 45"), load("48 8b 55")
    other_lo, other_hi = load("4c 8b 55"), load("4c 8b 5d")
    if accept("4c 31 d0 4c 31 da 48 09 d0 0f"):
        zero = ((lo ^ other_lo) | (hi ^ other_hi)) == 0
        result = {0x94: zero, 0x95: z.Not(zero)}[take()]
    else:
        if accept("49 29 c2"):  # SUB r10, rax (reverse operands)
            lo, hi, other_lo, other_hi = other_lo, other_hi, lo, hi
            expect("49 19 d3")
            borrow = z.ULT(lo, other_lo)
        else:
            expect("4c 29 d0")
            if accept("4c 19 da"):  # SBB rdx, r11
                borrow = z.ULT(lo, other_lo)
            else:
                expect("4c 29 da")  # SUB rdx, r11 (mutant)
                borrow = z.BoolVal(False)
        diff = z.ZeroExt(1, hi) - z.ZeroExt(1, other_hi) - z.If(
            borrow, z.BitVecVal(1, 65), z.BitVecVal(0, 65))
        carry = z.Extract(64, 64, diff) == 1
        sign = z.Extract(63, 63, diff) == 1
        overflow = z.And((hi < 0) != (other_hi < 0), sign != (hi < 0))
        expect("0f")
        result = {0x92: carry, 0x93: z.Not(carry),
                  0x9C: sign != overflow, 0x9D: sign == overflow}[take()]

    expect("c0 0f b6 c0 88 45")
    saved = slot(1)
    expect("44 0f b6 5d")
    if slot(1) != saved:
        raise ValueError("wrong comparison slot")
    expect("44 88 5d")
    returned = slot(1)
    expect("e9 00 00 00 00 0f b6 45")
    if slot(1) != returned:
        raise ValueError("wrong result slot")
    expect("48 8d 65 00 5d c3")
    if pos != len(code):
        raise ValueError("unexpected bytes after return")
    return result
