"""KOV-2012 native PackedLanes conformance and comparison, Python 3.9+."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SOURCE = HERE / "packed.kova"
PASSES = 128
ROWS = 4096
LANES = 4

NEGATIVE = {
    "escape": """
fn escape() -> []u8 {
    let mut page = PackedLanes { data: Vec[u8].with_capacity(SIZE) }
    fill(mut page.data)
    return page.data.as_slice()[0..STRIDE]
}
""",
    "invalidate": """
fn stale() -> u8 {
    let mut page = PackedLanes { data: Vec[u8].with_capacity(SIZE) }
    fill(mut page.data)
    let column = page.data.as_slice()[STRIDE..2 * STRIDE]
    let alias = column
    page.data.clear()
    return alias[0]
}
""",
}


def invoke(*args, reject=None):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=180)
    log = result.stdout + result.stderr
    if reject:
        if result.returncode <= 0 or reject not in log:
            raise AssertionError(f"expected {reject} for {args}: {result.returncode} {log}")
    elif result.returncode:
        raise AssertionError(f"{args}: {result.returncode} {log}")
    return result.stdout


def allocator_flags():
    # Same native wrapping as compiler/driver_bench.kova.
    flags = []
    for name in ("malloc", "calloc", "realloc", "free"):
        if sys.platform == "darwin":
            flags.extend(["--link-lib=-alias", "--link-lib=_keel_bench_" + name,
                          "--link-lib=_" + name])
        elif sys.platform.startswith("linux"):
            flags.append("--link-lib=--wrap=" + name)
        else:
            return []
    # Static musl otherwise prefers mimalloc, bypassing libc interception.
    return ["--allocator=system", *flags]


def compare(binary, native):
    invoke(binary, "bounds")
    checksum = PASSES * sum(
        (1 + lane * ROWS + row) * (((7 + lane) * row + row // 17 + 11 * lane) & 15)
        for lane in range(LANES) for row in range(ROWS)
    )
    total = PASSES * LANES * ROWS
    report = {}
    for mode in ("copy", "borrow", "arena", "pool"):
        output = invoke(binary, mode)
        buffers, actual, copied, calls, ns, peak = map(int, output.split())
        expected = PASSES * LANES if mode in ("copy", "arena") else 0
        if (buffers, actual, copied) != (expected, checksum, expected * ROWS // 2):
            raise AssertionError((mode, output))
        if ns <= 0 or (native and peak <= 0) or calls < 0:
            raise AssertionError((mode, output))
        # A disconnected allocator hook would also return zero on the borrow path.
        if native and mode == "copy" and calls < expected:
            raise AssertionError(f"missing native Vec allocations: {calls}")
        if native and mode == "borrow" and calls:
            raise AssertionError(f"borrow allocated {calls} times")
        report[mode] = dict(checksum=actual, copied_bytes=copied, payload_buffers=buffers,
                            heap_calls=calls if native else None, elapsed_ns=ns, rows_per_s=total * 10**9 // ns,
                            peak_rss_bytes=peak or None)
    print(json.dumps(report, indent=2))


def main():
    kova = Path(os.environ["KOVA_BIN"]).resolve()
    with tempfile.TemporaryDirectory(prefix="kov2012-") as tmp:
        binary = Path(tmp) / ("packed.exe" if os.name == "nt" else "packed")
        flags = allocator_flags()
        source = SOURCE
        if not flags:
            # KovaRuntimeTargets omits rt_bench_native.c on these platforms.
            source = Path(tmp) / "portable.kova"
            code = SOURCE.read_text(encoding="utf-8")
            code = code.replace('extern "C" fn keel_bench_native_start() -> void',
                                'fn keel_bench_native_start() {}')
            code = code.replace('extern "C" fn keel_bench_thread_native_calls() -> i64',
                                'fn keel_bench_thread_native_calls() -> i64 { return 0 }')
            source.write_text(code, encoding="utf-8")
        invoke(kova, "build", source, "--release", "-o", binary, *flags)
        for case, code in NEGATIVE.items():
            source = Path(tmp) / (case + ".kova")
            source.write_text(SOURCE.read_text(encoding="utf-8") + code, encoding="utf-8")
            invoke(kova, "check", source, reject="E0712")
        compare(binary, bool(flags))


if __name__ == "__main__":
    main()
