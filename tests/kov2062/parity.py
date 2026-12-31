"""KOV-2062. Compare independently specified values and ordered call traces."""
from collections import Counter
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
sys.path.insert(0, str(TESTS / "kov2056"))
from comparisons import CALL_RESOLVED, ENV, _parse_cbpir

BASE = TESTS / "kov2054"
TRACES = [54141, 541, 54, 23232323, 3, 1, 0]
TARGET = "--target=wasm32-unknown-unknown"


def native_backends(system, machine):
    yield "llvm", 0
    yield "llvm", 2
    arch = machine.lower()
    if system == "Windows" and arch in ("amd64", "x86_64"):
        # COFF weak_odr definitions still need LLVM. Check each fallback below.
        yield "direct", 0
    elif arch in ("arm64", "aarch64"):
        yield "direct-strict", 0
    else:
        print(f"UNCOVERED direct-strict (unsupported host: {system} {machine})")


def vectors():
    # Use the specification column, never the old observed (+0 != -0) result.
    cases = json.loads((BASE / "inventory.json").read_text(encoding="utf-8"))["cases"]["floats"]
    ops = re.findall(r"println\(left (\S+) right\)", (BASE / "floats.kova").read_text(encoding="utf-8"))
    assert ops == ["==", "!=", "<", "<=", ">", ">="]
    assert [case.split()[1] for case, _, _ in cases] == ops * 2
    flags = [int(spec == "true") for _, spec, _ in cases]
    src = (HERE / "dispatch.kova").read_text(encoding="utf-8")
    src += """
const N: f64 = 0.0 / 0.0
@export("runtime")
pub fn runtime(index: i32, left: f64, right: f64) -> bool {
"""
    for i, op in enumerate(ops):
        src += f"    if index == {i} {{ return left {op} right }}\n"
    src += "    return false\n}\n"
    for i, op in enumerate(ops * 2):
        a, b = ("N", "N") if i < 6 else ("0.0", "-0.0")
        src += f"const C{i}: bool = {a} {op} {b}\n"
    src += '@export("folded")\npub fn folded(index: i32) -> bool {\n'
    for i in range(12):
        src += f"    if index == {i} {{ return C{i} }}\n"
    src += "    return AGGREGATE && ALIASES && WIDE_SIGNED && WIDE_UNSIGNED\n}\n"
    return src, TRACES + flags + flags + [1]


def native_main():
    lines = [f"dispatch({i})" for i in range(len(TRACES))]
    lines += [f"runtime({i}, {args})" for args in ("N, N", "0.0, -0.0") for i in range(6)]
    lines += [f"folded({i})" for i in range(13)]
    return "fn main() {\n" + "".join(f"    println({line})\n" for line in lines) + "}\n"


JS = """
const m = new WebAssembly.Module(require('fs').readFileSync(process.argv[1]));
const e = new WebAssembly.Instance(m, {}).exports;
for (let i = 0; i < 7; i++) console.log(String(e.dispatch(i)));
for (const pair of [[NaN, NaN], [0, -0]])
    for (let i = 0; i < 6; i++) console.log(e.runtime(i, ...pair));
for (let i = 0; i < 13; i++) console.log(e.folded(i));
"""


def check_pir(path):
    ir = _parse_cbpir(path.read_bytes())
    funcs = ir["funcs"]

    def calls(fn):
        return [ir["function_names"][inst["op2"]] for inst in funcs[fn]["insts"]
                if inst["opcode"] == CALL_RESOLVED]

    # A raw aggregate comparison here would hand user equality to emit_equal.
    for fn in ("Pair.eq", "Slot.eq", "aliases"):
        assert not any(i["opcode"] in (11, 28) for i in funcs[fn]["insts"]), fn
    assert calls("Pair.eq").count("Slot.eq") == 2, calls("Pair.eq")
    assert calls("Slot.eq").count("Key.eq") == 1, calls("Slot.eq")
    assert calls("Key.partial_cmp").count("Key.cmp") == 1, calls("Key.partial_cmp")
    # Only the index tests may call methods. In particular, no const getter
    # or comparison on a constant operand should survive in this accessor.
    assert calls("folded") == ["i32.eq"] * 12, calls("folded")
    assert calls("dispatch").count("Key.partial_cmp") == 5, calls("dispatch")
    assert calls("aliases").count("Token.eq") == 4, calls("aliases")


def check_windows_emissions(log):
    records = re.findall(r"^kova cgu emit pkg=(\S+) backend=(\S+)", log, re.M)
    # Only these definitions still require LLVM's COFF COMDAT support.
    fallback = {"main": "record", "std.ffi": "out_i64"}
    assert ("std.cmp", "direct-x86_64") in records, log
    assert fallback.keys() <= {pkg for pkg, _ in records}, log
    expected = Counter()
    for pkg, backend in records:
        if backend == "direct-x86_64":
            continue
        assert backend == "llvm" and pkg in fallback, log
        reason = f"direct_x86_64_fallback: Win64 COFF weak_odr COMDAT in {fallback[pkg]}"
        expected[pkg, reason] += 1

    # Diagnostics can interleave across CGUs. Require one reason per LLVM emission.
    reasons = re.findall(r"^kova direct-x86_64 fallback pkg=(\S+): (.*)$", log, re.M)
    assert Counter(reasons) == expected, log
    for pkg, reason in reasons:
        print("UNCOVERED direct-strict", pkg, reason)


def main(exe, mode):
    assert mode in ("check", "run")
    with tempfile.TemporaryDirectory(prefix="kov2062-") as tmp:
        root = Path(tmp)
        src = root / "main.kova"
        env = dict(ENV, KOVA_NO_CACHE="1", KEEL_GLOBAL_CACHE_DIR=str(root / "cache"),
                   KOVA_DIRECT_TRACE="1", KOVA_CGU_TIMINGS="1", KEEL_CGU_CACHE="0")

        def run(*args, error=None):
            p = subprocess.run(args, cwd=root, env=env, capture_output=True,
                               text=True, encoding="utf-8", timeout=180)
            log = p.stdout + p.stderr
            if error:
                assert p.returncode == 1 and "E0202" in log and error in log, log
            elif p.returncode:
                raise RuntimeError(log)
            return p.stdout, log

        code, expected = vectors()
        if mode == "check":
            src.write_text(code + "fn main() {}\n", encoding="utf-8", newline="\n")
            _, log = run(exe, "check", src, "--emit-cbpir=test.pir", "--opt=0")
            if os.environ.get("KOV2062_TRACE_CTFE"):
                trace = re.findall(r"^CTFE dispatch (.*)$", log, re.M)
                assert trace == ["eq", "eq"], trace
                print("PASS const dispatch", trace)
            check_pir(root / "test.pir")
            # Reuse the non-const methods from the KOV-2056 provider.
            provider = (TESTS / "kov2056/provider/user.kova").read_text(encoding="utf-8")
            prefix = provider.replace("package provider", "package main")
            for op in ("==", "!=", "<", "<=", ">", ">="):
                expr = f"User {{ id: 2, label: 7 }} {op} User {{ id: 2, label: 8 }}"
                trait = "PartialEq.eq" if op in ("==", "!=") else "PartialOrd.partial_cmp"
                src.write_text(prefix + f"const BAD: bool = {expr}\nfn main() {{}}\n", encoding="utf-8", newline="\n")
                run(exe, "check", src, error="const initializer cannot call non-const " + trait)
                src.write_text(prefix + f"const fn bad() -> bool {{ return {expr} }}\nfn main() {{}}\n", encoding="utf-8", newline="\n")
                run(exe, "check", src, error="const fn cannot call a non-const function")
            src.write_text("""package main
import std.cmp.{PartialEq, PartialOrd, Ordering}
struct Rank { id: i64 }
impl PartialEq for Rank {
    @no_suspend
    pub const fn eq(self, other: Rank) -> bool { return self.id == other.id }
}
impl PartialOrd for Rank {
    @no_suspend
    pub const fn partial_cmp(self, other: Rank) -> Option[Ordering] {
        return Some(Ordering.Less)
    }
}
const BAD: bool = Rank { id: 2 } < Rank { id: 1 }
fn main() {}
""", encoding="utf-8", newline="\n")
            run(exe, "check", src, error="const evaluation does not support PartialOrd.partial_cmp")
            print("PASS HIR/CBPIR and const diagnostics")
            return

        def verify(label, output):
            actual = [int({"true": "1", "false": "0"}.get(v, v)) for v in output.split()]
            assert actual == expected, (label, actual, expected)
            print("PASS", label, actual)

        src.write_text(code + native_main(), encoding="utf-8", newline="\n")
        binary = root / ("dispatch.exe" if os.name == "nt" else "dispatch")
        for backend, opt in native_backends(platform.system(), platform.machine()):
            _, log = run(exe, "build", src, "--backend=" + backend, f"--opt={opt}", "-o", binary)
            emitted = set(re.findall(r"^kova cgu emit \S+ backend=([\w-]+)", log, re.M))
            allowed = ({"llvm"},) if backend == "llvm" else ({"direct-aarch64"}, {"direct-x86_64"})
            if backend == "direct":
                check_windows_emissions(log)
            else:
                assert emitted in allowed, log
            verify(f"{backend} O{opt}", run(binary)[0])

        src.write_text(code + "fn main() {}\n", encoding="utf-8", newline="\n")
        wasm = root / "dispatch.wasm"
        try:
            run(exe, "build", src, TARGET, "--backend=llvm", "--opt=0", "-o", wasm)
        except RuntimeError as err:
            if not any(s in str(err) for s in ("standalone Wasm runtime not found",
                                               "wasm-ld.exe not found on PATH",
                                               "No available targets are compatible with triple")):
                raise
            print("UNCOVERED all Wasm cases", err)
            return
        if not shutil.which("node"):
            print("UNCOVERED all Wasm executions (Node unavailable)")
            return
        verify("Wasm/Node", run("node", "-e", JS, wasm)[0])


if __name__ == "__main__":
    main(str(Path(sys.argv[1]).resolve()), sys.argv[2])
