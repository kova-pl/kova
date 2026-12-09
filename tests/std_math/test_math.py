"""Run math boundary and LLVM lowering checks with a built Stage-1 compiler."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FLOAT_OPS = {
    "sqrt", "fabs", "floor", "ceil", "trunc", "round", "copysign", "fma",
    "minimum", "maximum", "minnum", "maxnum",
}
BIT_OPS = {"ctlz", "cttz", "ctpop", "bitreverse", "bswap"}
WASM_TARGETS = ("wasm32-unknown-unknown", "wasm64-unknown-unknown")
NATIVE_IR_TARGETS = ("aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu")


def run(command, env, log):
    with log.open("wb") as output:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=output, stderr=output, check=False)
    if result.returncode:
        lines = log.read_text(errors="replace").splitlines()
        raise RuntimeError(f"{command} exited {result.returncode}\n" + "\n".join(lines[-80:]))


def function_body(ir, name):
    match = re.search(rf"^define [^\n]+@{name}\([^\n]+\{{\n(.*?)^\}}", ir, re.M | re.S)
    if match is None:
        raise AssertionError(f"missing LLVM definition for {name}")
    return match[1]


def check_intrinsics(ir, target):
    for width, scalar in ((32, "float"), (64, "double")):
        for name, ops, suffix in (
            (f"math{width}", FLOAT_OPS, f"f{width}"),
            (f"bits{width}", BIT_OPS, f"i{width}"),
        ):
            body = function_body(ir, name)
            calls = set(re.findall(r"\bcall [^\n]*?@([^\s(]+)", body))
            expected = {f"llvm.{op}.{suffix}" for op in ops}
            assert calls == expected, (target, name, "missing", expected - calls, "extra", calls - expected)
            if ops == BIT_OPS:
                for op in ("ctlz", "cttz"):
                    assert re.search(rf"@llvm\.{op}\.{suffix}\([^\n]+, i1 false\)", body), (target, name, op)

        for name, src, dest in (
            (f"to_bits{width}", scalar, f"i{width}"),
            (f"from_bits{width}", f"i{width}", scalar),
        ):
            body = function_body(ir, name)
            assert re.search(rf"\bbitcast {src} %\S+ to {dest}\b", body), (target, name)
            assert not re.search(r"\b(call|invoke|alloca)\b", body), (target, name)
    assert not re.search(r"\bdeclare\b[^\n]*@memcpy\(", ir), target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--node", default="node")
    parser.add_argument("--llvm-opt", default="opt")
    options = parser.parse_args()
    compiler = str(options.compiler.resolve())
    std = str(ROOT / "std")
    env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=std, KEEL_STD_DIR=std)
    with tempfile.TemporaryDirectory(prefix="keel-std-math-") as temporary:
        work = Path(temporary)
        log = work / "test.log"
        for source in ("float.keel", "integer.keel"):
            for opt in ("-O0", "-O2"):
                run([compiler, "run", str(HERE / source), opt], env, log)
            for target in WASM_TARGETS:
                artifact = work / f"{target}-{source}.wasm"
                run([compiler, "build", str(HERE / source), "-O2", f"--target={target}",
                     "--wasm-bridge=none", "-o", str(artifact)], env, log)
                run([options.node, "--input-type=module", "-e",
                     'import {readFileSync} from "node:fs"; import assert from "node:assert/strict";'
                     'const {instance} = await WebAssembly.instantiate(readFileSync(process.argv[1]));'
                     'assert.equal(instance.exports.keel_fn_main(), 0n);', str(artifact)], env, log)
        ir_command = [compiler, "check", str(HERE / "intrinsics.keel"), "--emit-llvm"]
        run([*ir_command, "-O2"], env, log)
        check_intrinsics(log.read_text(), "native")
        for target in WASM_TARGETS:
            run([*ir_command, "-O2", f"--target={target}"], env, log)
            check_intrinsics(log.read_text(), target)
        # The public CLI exposes foreign native IR in its linker-free mode at
        # O0. Optimize that exact IR with LLVM to check the same O2 contract.
        raw_ir, optimized = work / "foreign.ll", work / "optimized.ll"
        for target in NATIVE_IR_TARGETS:
            run([*ir_command, "-O0", f"--target={target}"], env, raw_ir)
            run([options.llvm_opt, "-passes=default<O2>", "-S", str(raw_ir), "-o", str(optimized)], env, log)
            check_intrinsics(optimized.read_text(), target)
    print("std.math boundaries and LLVM lowering passed on native, wasm32 and wasm64")


if __name__ == "__main__":
    main()
