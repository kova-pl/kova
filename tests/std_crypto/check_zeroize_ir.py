"""Check that optimized Kova callers and the C11 wipe retain the write."""

from pathlib import Path
import re
import subprocess
import sys
import tempfile


ALLOC_CALL_PATTERN = re.compile(
    r"call [^\n]*@(?:(?:\"[^\"]*(?:try_with_capacity|buffer_destroy)[^\"]*\")|"
    r"(?:keel_arena_alloc|keel_alloc|keel_realloc|keel_calloc|"
    r"keel_fn_buffer_destroy|malloc|calloc|realloc))\("
)


def run(command, log):
    with log.open("w") as output:
        result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT)
    if result.returncode:
        print("\n".join(log.read_text().splitlines()[-80:]), file=sys.stderr)
        result.check_returncode()
    return log.read_text()


def ir_function(ir, name):
    match = re.search(rf"^define [^\n]* @{name}\([^\n]*\{{\n(.*?)^}}", ir, re.MULTILINE | re.DOTALL)
    return match[1] if match else ""


def main():
    kova, clang = sys.argv[1:]
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="keel-zeroize-") as tmp:
        directory = Path(tmp)
        ir = run([
            kova, "build", str(root / "tests/std_crypto/zeroize.kova"), "-O3",
            "--emit-llvm", "--emit-obj", "-o", str(directory / "caller.o"),
        ], directory / "kova.log")
        dead_buffer = ir_function(ir, "keel_fn_wipe_dead_buffer")
        zeroize_fn = ir_function(ir, "keel_fn_zeroize")
        runtime_call = r"call void @keel_rt_crypto_zeroize\("
        if not re.search(runtime_call, dead_buffer):
            if not re.search(r"call void @keel_fn_zeroize\(", dead_buffer):
                raise SystemExit("optimized Kova IR lost the wipe of the dead buffer")
            if not re.search(runtime_call, zeroize_fn):
                raise SystemExit("optimized Kova zeroize lost the runtime call")
        if zeroize_fn:
            if not re.search(runtime_call, zeroize_fn):
                raise SystemExit("optimized Kova zeroize lost the runtime call")
            if ALLOC_CALL_PATTERN.search(zeroize_fn):
                raise SystemExit("optimized Kova zeroize still performs dynamic allocation")
        if re.search(r"try_with_capacity|buffer_destroy", dead_buffer):
            raise SystemExit("optimized Kova wipe_dead_buffer still contains zeroize heap adapter calls")
        for triple in ([], ["--target=wasm32-unknown-unknown"], ["--target=wasm32-unknown-wasip2"]):
            c_ir = run([
                clang, *triple, "-std=c11", "-O3", "-ffreestanding", "-fno-builtin",
                "-I", str(root / "runtime/abi/include"), "-S", "-emit-llvm",
                str(root / "runtime/native/rt_wasm_crypto/zeroize.c"), "-o", "-",
            ], directory / "clang.log")
            if not re.search(r"store volatile i8 0, ptr", c_ir):
                raise SystemExit(f"optimized wipe lost volatile stores for {triple or 'native'}")
            if 'fence syncscope("singlethread") seq_cst' not in c_ir:
                raise SystemExit(f"optimized wipe lost the compiler fence for {triple or 'native'}")
    print("Kova call and native, wasm32, and wasip2 volatile stores survived -O3")


if __name__ == "__main__":
    main()
