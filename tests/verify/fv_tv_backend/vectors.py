"""Generate individual, exit-code-addressable checks from concrete BV evaluations."""

import os
from pathlib import Path
import platform
import subprocess
import tempfile

import z3 as z

from . import harness, numeric


def literal(value, signed):
    v = z.simplify(value)
    return f"{v.as_signed_long() if signed else v.as_long()}{'i' if signed else 'u'}{v.size()}"


def comparisons():
    for signed in (True, False):
        ty = "i128" if signed else "u128"
        lo, hi = numeric.bounds(128, signed)
        pairs = [(lo, hi), (hi, lo), (lo, lo), (hi, hi), (0, 0), (hi, 0),
                 (0, 1 << 63), (1 << 63, 0), ((1 << 64) - 1, 1 << 64),
                 (1 << 64, (1 << 64) - 1), (-1, 0), (1 << 127, 1)]
        for a, b in pairs:
            x, y = z.BitVecVal(a, 128), z.BitVecVal(b, 128)
            for rel, fn in (numeric.REL if signed else numeric.UNSIGNED).items():
                expected = z.simplify(fn(x, y))
                call = f"{ty}_{rel}({literal(x, signed)}, {literal(y, signed)})"
                yield f"{call} == {str(expected).lower()}"


def scalars(arm):
    lo, hi = numeric.bounds(64, True)
    for a, b in ((hi, 1), (lo, -1), (lo, hi), (-1, 0), (0, 1)):
        x, y = z.BitVecVal(a, 64), z.BitVecVal(b, 64)
        args = f"{literal(x, True)}, {literal(y, True)}"
        wrapped = numeric.arithmetic("wrapping", "add", x, y, True)
        yield f"wrap({args}) == {literal(wrapped, True)}"
        yield f"shr({literal(x, True)}, 63) == {literal(x >> 63, True)}"
        pair = f"swap(Pair {{ left: {literal(x, True)}, right: {literal(y, True)} }})"
        for side, expected in (("Left", y), ("Right", x), ("Empty", z.BitVecVal(42, 64))):
            yield f"value_or(choose({pair}, Choice.{side}), 42) == {literal(expected, True)}"
        if arm:
            sat = numeric.arithmetic("saturating", "add", x, y, True)
            yield f"sat({args}) == {literal(sat, True)}"
            valid, value = numeric.arithmetic("checked", "add", x, y, True)
            result = z.If(valid, value, z.BitVecVal(42, 64))
            yield f"value_or(checked({args}), 42) == {literal(result, True)}"
            fits, payload = numeric.narrow(x, True, 8, False)
            result = z.If(fits, payload, z.BitVecVal(17, 8))
            yield f"byte_or({literal(x, True)}) == {literal(result, False)}"


def wide_arithmetic():
    for signed in (True, False):
        ty = "i128" if signed else "u128"
        lo, hi = numeric.bounds(128, signed)
        for op, a, b in (("add", hi, 1), ("add", (1 << 64) - 1, 1),
                         ("sub", lo, 1), ("sub", 1 << 64, 1)):
            x, y = z.BitVecVal(a, 128), z.BitVecVal(b, 128)
            args = f"{literal(x, signed)}, {literal(y, signed)}"
            for mode in ("wrapping", "saturating", "checked"):
                result = numeric.arithmetic(mode, op, x, y, signed)
                if mode == "checked":
                    fits, payload = result
                    result = z.If(fits, payload, z.BitVecVal(17, 128))
                yield f"{ty}_{mode}_{op}({args}) == {literal(result, signed)}"


def program():
    source = harness.read(harness.HERE / "numeric.kova") + harness.read(harness.HERE / "abi.kova")
    # Win64 intop currently supports wrapping arithmetic only.
    arm = platform.machine().lower() in ("arm64", "aarch64")
    if arm:
        source += """
fn sat(x: i64, y: i64) -> i64 { return builtin.saturating_add(x, y) }
fn checked(x: i64, y: i64) -> Option[i64] { return builtin.checked_add(x, y) }
fn byte_or(x: i64) -> u8 { return builtin.try_to[u8](x) ?? 17u8 }
"""
        for ty in ("i128", "u128"):
            for op in ("add", "sub"):
                for mode in ("wrapping", "saturating", "checked"):
                    name = f"{mode}_{op}"
                    fallback = f" ?? 17{ty}" if mode == "checked" else ""
                    source += (f"fn {ty}_{name}(x: {ty}, y: {ty}) -> {ty} {{ "
                               f"return builtin.{name}(x, y){fallback} }}\n")
    cases = [*comparisons(), *scalars(arm)]
    if arm:
        cases.extend(wide_arithmetic())
    if not 0 < len(cases) < 256:
        raise ValueError("need one distinct nonzero exit code per case")
    source += "\nfn main() -> i64 {\n"
    for index, case in enumerate(cases, 1):
        source += f"    if !({case}) {{ return {index} }}\n"
    return source + "    return 0\n}\n", cases


def run(backend, source, cases):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        exe = work / ("probe.exe" if os.name == "nt" else "probe")
        harness.build(work, source, exe, f"--backend={backend}")
        log = work / "run.log"
        with log.open("wb") as stream:
            result = subprocess.run([exe], cwd=work, stdout=stream, stderr=subprocess.STDOUT,
                                    timeout=270)
        code = result.returncode
        if code:
            failed = cases[code - 1] if 0 < code <= len(cases) else "abnormal termination"
            raise AssertionError(f"{backend} exit {code}: {failed}\n" + harness.read(log)[-2000:])
        return code
