"""Compare Debug arithmetic results and fatal trap records on Apple Silicon."""

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest

from test_direct_aarch64_macos_e2e import ROOT, resolve_kova_bin, resolve_rt_lib


OVERFLOW = ("ArithmeticOverflow", "arithmetic overflow")
SHIFT = ("RuntimeTrap", "shift count out of bounds")


def program(ty):
    """Select one fault per process via stdin, sharing a build for each type."""
    bits = int(ty[1:])
    signed = ty.startswith("i")
    high = f"(one << {bits - 1})"
    minimum = high if signed else "zero"
    maximum = f"{minimum}.wrapping_sub(one)"
    functions = ['extern "C" fn getchar() -> i32']
    cases = {}
    # A typed constant keeps negative narrow literals from defaulting to i64.
    if bits == 128:
        functions.append(f"const ONE: {ty} = 1")
        low = "(ONE << 127)" if signed else "(ONE ^ ONE)"
        high_limit = f"{low}.wrapping_sub(ONE)"
    else:
        low = str(-(1 << (bits - 1))) if signed else "0"
        high_limit = str((1 << (bits - int(signed))) - 1)
        if signed and bits < 64:
            functions.append(f"const MINIMUM: {ty} = {low}")
            low = "MINIMUM"
    literals = {"lo": low, "hi": high_limit}
    for name, op in zip(("add", "sub", "mul", "div", "rem", "shl", "shr"),
                        ("+", "-", "*", "/", "%", "<<", ">>")):
        functions.append(f"fn {name}(a: {ty}, b: {ty}) -> {ty} {{ return a {op} b }}")
    if signed:
        functions.append(f"fn neg(a: {ty}) -> {ty} {{ return -a }}")

    # Literal operands exercise the immediate folder where available. Construct
    # 128-bit limits from limbs because the scalar literal payload is 64 bits.
    for name, op, lhs, rhs in (("add", "+", "hi", 1), ("sub", "-", "lo", 1),
                               ("mul", "*", "hi", 2)):
        cases[f"{name}({lhs}, {rhs})"] = OVERFLOW
        cases[f"{literals[lhs]} {op} {rhs}"] = OVERFLOW

    cases["div(one, zero)"] = ("DivByZero", "division by zero")
    cases["rem(one, zero)"] = ("DivByZero", "modulo by zero")
    if signed:
        cases["div(lo, -1)"] = ("ArithmeticOverflow", "signed division overflow")
        cases["mul(lo, -1)"] = OVERFLOW
        cases["neg(lo)"] = OVERFLOW
        cases[f"-({literals['lo']})"] = OVERFLOW
    if bits == 128:
        cases["mul(one << 64, one << 64)"] = OVERFLOW
        cases["mul(one << 96, one << 96)"] = OVERFLOW
        cases["mul(hi, hi)"] = OVERFLOW
    for name, op in (("shl", "<<"), ("shr", ">>")):
        for count in (bits, bits + 1, "-1" if signed else "zero.wrapping_sub(one)"):
            cases[f"{name}(one, {count})"] = SHIFT
            cases[f"one {op} {count}"] = SHIFT
        if bits == 128:
            cases[f"{name}(one, one << 64)"] = SHIFT

    functions.append(f"""
fn main() {{
    let id = unsafe {{ getchar() }}
    let zero: {ty} = 0
    let one: {ty} = 1
    let lo: {ty} = {minimum}
    let hi: {ty} = {maximum}
""")
    for index, expr in enumerate(cases, 1):
        functions.append(f"    if id == {index} {{ let value: {ty} = {expr}; assert(value == zero); return }}")

    functions.extend([
        "    assert(hi.wrapping_add(one) == lo)",
        "    assert(lo.wrapping_sub(one) == hi)",
        "    assert(hi.wrapping_mul(2) == zero.wrapping_sub(2))",
        "    assert(add(hi, zero) == hi)",
        "    assert(sub(lo, zero) == lo)",
        "    assert(mul(hi, one) == hi)",
        "    assert(div(hi, one) == hi)",
        "    assert(rem(hi, one) == zero)",
    ])
    if signed:
        functions.extend([
            "    assert(rem(lo, -1) == zero)",
            "    assert(mul(lo, one) == lo)",
            "    assert(mul(-2, -3) == 6)",
            "    assert(div(-6, -1) == 6)",
            "    assert(neg(lo + one) == hi)",
            "    assert(neg(-one) == one)",
            "    assert(neg(zero) == zero)",
            "    assert(neg(one) == -one)",
            "    assert(neg(hi) == lo + one)",
        ])
    if bits == 128:
        functions.extend([
            "    assert(mul(one << 64, one << 62) == one << 126)",
            "    assert(div(one << 96, one << 64) == one << 32)",
            "    assert(rem(one << 96, one << 64) == zero)",
        ])

    # Compare each immediate encoding with the variable form in the same binary.
    value = "lo | 5" if signed else "hi.wrapping_sub(2)"
    functions.append(f"    let pattern: {ty} = {value}")
    for count in range(bits):
        for name, op in (("shl", "<<"), ("shr", ">>")):
            functions.append(f"    assert((pattern {op} {count}) == {name}(pattern, {count}))")

    # Print all result bits, including the upper limb of wide shifts.
    functions.append(f"    let mut n: {ty} = 0")
    functions.append(f"    while n < {bits} {{")
    for name in ("shl", "shr"):
        functions.append(f"        let {name}_value = {name}(pattern, n)")
        unsigned = f"builtin.bitcast[u{bits}]({name}_value)" if signed else f"{name}_value"
        if bits == 128:
            for shift in (0, 64):
                functions.append(f"        print_i64(builtin.bitcast[i64](builtin.truncate[u64]({unsigned} >> {shift})))")
        elif bits == 64:
            functions.append(f"        print_i64(builtin.bitcast[i64]({unsigned}))")
        else:
            functions.append(f"        print_i64(builtin.to[i64]({unsigned}))")
    functions.extend(["        n += one", "    }", "}"])
    return "\n".join(functions), cases


@unittest.skipUnless(platform.system() in ("Darwin", "Linux") and platform.machine() in ("arm64", "aarch64"),
                     "requires native AArch64")
class DebugTraps(unittest.TestCase):
    def test_arithmetic(self):
        with tempfile.TemporaryDirectory(prefix="arm64-traps-") as temp:
            for bits in (8, 16, 32, 64, 128):
                for prefix in ("i", "u"):
                    ty = f"{prefix}{bits}"
                    with self.subTest(ty=ty):
                        self.compare(Path(temp), ty)

    def compare(self, root, ty):
        source, cases = program(ty)
        src = root / f"ops_{ty}.kova"
        src.write_text(source)
        results = {}
        for backend in ("llvm", "direct-strict"):
            exe = root / f"{ty}-{backend}"
            cache = str(root / backend)
            env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                       KEEL_STD_DIR=str(ROOT / "std"), KOVA_DIRECT_TRACE="1",
                       KOVA_GLOBAL_CACHE_DIR=cache, KEEL_GLOBAL_CACHE_DIR=cache)
            if runtime := resolve_rt_lib():
                env["KEEL_RT_LIB"] = runtime
            build = subprocess.run([resolve_kova_bin(), "build", f"--backend={backend}", src, "-o", exe],
                                   env=env, capture_output=True, text=True, timeout=240)
            self.assertEqual(build.returncode, 0, build.stderr)
            if backend == "direct-strict":
                self.assertIn("backend=direct-aarch64", build.stderr)
            for index, expr in enumerate(["valid", *cases]):
                with self.subTest(backend=backend, expr=expr):
                    crash = root / "trap"
                    crash.unlink(missing_ok=True)
                    run = subprocess.run([exe], input=bytes([index]), capture_output=True,
                                         env=dict(env, KEEL_CRASH_OUT=str(crash)), timeout=15)
                    if index:
                        kind, msg = cases[expr]
                        self.assertNotEqual(run.returncode, 0)
                        self.assertIn(msg.encode(), run.stderr)
                        self.assertIn(kind.encode() + b"\0", crash.read_bytes())
                    else:
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(len(run.stdout.splitlines()), int(ty[1:]) * (4 if ty.endswith("128") else 2))
                    actual = run.returncode, run.stdout, run.stderr
                    if backend == "llvm":
                        results[expr] = actual
                    elif expr in results:
                        self.assertEqual(actual, results[expr])


if __name__ == "__main__":
    unittest.main()
