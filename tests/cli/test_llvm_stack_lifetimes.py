# verify_cmd: cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF && cmake --build build --target kova kova_llvm_bridge_abi_tests && ctest --test-dir build --no-tests=error -R '^kova_llvm_(stack_lifetimes|bridge_abi_tests)$' --output-on-failure
"""Check stack reuse and cleanup ordering in a recursive LLVM dispatcher."""

import os
from pathlib import Path
import re
import subprocess
import tempfile


BRANCH = """
    if n % 16 == INDEX {
        let packet = copy_packet(Packet { data: [n; 12], label: f"INDEX={n}" })
        if packet.label != f"INDEX={n}" { return -100000 }
        total = packet.data[11] + INDEX
    }
"""
SOURCE = """
struct Packet { data: [12]i64, label: String }

fn echo(p: Packet) -> Packet { return p }
fn bump(mut count: i64) { count += 1 }

fn dispatch(n: i64, parent: i64, mut count: i64) -> i64 {
    let copy_packet: fn(Packet) -> Packet = echo
    let mut saved = n
    let ptr = unsafe { builtin.stack_addr(saved) }
    let here = builtin.lossy_to[i64](builtin.addr(ptr))
    defer {
        if saved == n + 8 || n == 0 { bump(mut count) }
    }
    if n == 0 {
        print_i64(parent - here)
        return 0
    }
    let mut total: i64 = 0
    BRANCHES
    let mut i: i64 = 0
    while i < 6 {
        i += 1
        if i == 2 { continue }
        if i == 5 { break }
        unsafe { *ptr += i }
    }
    let child = dispatch(n - 1, here, mut count)
    return total + saved + child
}

fn main() {
    let mut count: i64 = 0
    print_i64(dispatch(208, 0, mut count))
    print_i64(count)
}
""".replace("BRANCHES", "".join(BRANCH.replace("INDEX", str(i)) for i in range(16)))


def run(*args):
    result = subprocess.run(args, capture_output=True, encoding="utf-8", timeout=240)
    if result.returncode:
        raise AssertionError(f"{args} failed ({result.returncode})\n{result.stderr[-3000:]}")
    return result.stdout


def main():
    compiler = os.environ["KOVA_BIN"]
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "dispatch.kova"
        source.write_text(SOURCE, encoding="utf-8", newline="\n")
        ir = run(compiler, "check", source, "--emit-llvm", "--opt=0", "--verify-llvm")
        for marker in ("start", "end"):
            for slot in ("fmt.tmp", "large.arg", "large.sret", '"packet$'):
                pattern = rf"call void @llvm\.lifetime\.{marker}.*%{re.escape(slot)}"
                assert re.search(pattern, ir), (marker, slot)
        assert re.search(r'store ptr %"saved\$', ir)
        assert not re.search(r'@llvm\.lifetime\..*%"saved\$', ir)
        exe = Path(tmp) / ("dispatch.exe" if os.name == "nt" else "dispatch")
        for opt in ("--opt=0", "--release"):
            run(compiler, "build", source, "--backend=llvm", "--verify-llvm", opt, "-o", exe)
            stride, value, count = map(int, run(exe).split())
            assert value == sum(2 * n + n % 16 + 8 for n in range(1, 209)), value
            assert count == 209, count
            if opt == "--release":
                # One buffer per arm alone would exceed this recursive frame stride.
                assert 0 < abs(stride) < 16 * 384, stride


if __name__ == "__main__":
    main()
