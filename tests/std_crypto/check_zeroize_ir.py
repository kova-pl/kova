"""Check that optimized Kova callers and the C11 wipe retain the write."""

from pathlib import Path
import re
import subprocess
import sys
import tempfile


def run(command, log):
    with log.open("w") as output:
        result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT)
    if result.returncode:
        print("\n".join(log.read_text().splitlines()[-80:]), file=sys.stderr)
        result.check_returncode()
    return log.read_text()


def main():
    kova, clang = sys.argv[1:]
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="keel-zeroize-") as tmp:
        directory = Path(tmp)
        ir = run([
            kova, "build", str(root / "tests/std_crypto/zeroize.keel"), "-O3",
            "--emit-llvm", "--emit-obj", "-o", str(directory / "caller.o"),
        ], directory / "kova.log")
        if not re.search(r"call void @keel_rt_crypto_zeroize\(", ir):
            raise SystemExit("optimized Kova IR lost the zeroize call")
        for triple in ([], ["--target=wasm32-unknown-unknown"], ["--target=wasm32-unknown-wasip2"]):
            c_ir = run([
                clang, *triple, "-std=c11", "-O3", "-ffreestanding", "-fno-builtin",
                "-I", str(root / "runtime/abi/include"), "-S", "-emit-llvm",
                str(root / "runtime/native/rt_wasm_crypto/zeroize.c"), "-o", "-",
            ], directory / "clang.log")
            if not re.search(r"store volatile i8 0, ptr", c_ir):
                raise SystemExit(f"optimized wipe lost volatile stores for {triple or 'native'}")
    print("Kova call and native, wasm32, and wasip2 volatile stores survived -O3")


if __name__ == "__main__":
    main()
