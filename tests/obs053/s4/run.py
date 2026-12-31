"""Run OBS-S4 against an out-of-tree Stage-1 build."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def run(*args):
    result = subprocess.run(args, cwd=ROOT, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=300)
    if result.returncode:
        raise SystemExit(result.stdout[-6000:] or f"Failed: {args}")
    return result.stdout


def benchmark(kova, tmp):
    exe = tmp / "index"
    run(kova, "build", HERE / "benchmark.kova", "--release", "-o", exe)
    start = time.monotonic()
    samples = {size: [] for size in (10000, 50000, 100000, 200000)}
    for line in run(exe).splitlines():
        size, ns = map(int, line.split())
        samples[size].append(ns)
    print(f"Native process wall time {time.monotonic()-start:.3f}s")
    p95 = {}
    for size, values in samples.items():
        if len(values) != 30 or min(values) <= 0:
            raise SystemExit(f"Invalid samples for {size}")
        p95[size] = sorted(values)[28]  # nearest rank, ceil(0.95 * 30)
        print(f"{size} p95 {p95[size]/1e6:.6f} ms")
    small_ratio = p95[100000] / p95[50000]
    ratio = p95[200000] / p95[100000]
    print(f"100k/50k p95 ratio {small_ratio:.9f}")
    print(f"200k/100k p95 ratio {ratio:.9f}")
    if (p95[50000] > 55_000_000 or p95[100000] > 100_000_000
            or p95[200000] > 220_000_000 or max(small_ratio, ratio) > 2.6):
        raise SystemExit("Indexing budget exceeded")


def fixtures(kova, tmp):
    # Resolve just the two Stage-1 modules as local imports. This avoids
    # bringing the compiler entry point into the native test executable.
    for name in ("kova_obs_latency.kova", "kova_obs_fairness.kova"):
        shutil.copyfile(ROOT / "compiler" / name, tmp / name)
    capacity = ROOT / "tests/conformance/rfc0066_0069_capacity_test.kova"
    for source in [*sorted(HERE.glob("*_test.kova")), capacity]:
        test = source
        if "import stage1." in source.read_text():
            test = tmp / source.name
            test.write_text(source.read_text().replace("import stage1.", "import "))
        output = run(kova, "test", test)
        if "[PASS]" not in output or "[FAIL]" in output:
            raise SystemExit(output)
        print(source.name, output.count("[PASS]"), "passed")
    heartbeat = tmp / "heartbeat"
    gc = "-Wl,-dead_strip" if sys.platform == "darwin" else "-Wl,--gc-sections"
    run("cc", "-std=c11", "-ffunction-sections", gc, "-I", ROOT / "runtime/abi/include",
        HERE / "heartbeat.c", "-o", heartbeat)
    run(heartbeat)
    print("heartbeat passed")
    print(run(sys.executable, ROOT / "tests/cli/test_kova_obs_why_diff.py").strip())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--suite", choices=("all", "benchmark"), default="all")
    args = parser.parse_args()
    build = args.build_dir.resolve()
    kova = build / "stage1-bin/kova"
    os.environ.update(KOVA_SOURCE_ROOT=str(ROOT), KOVA_BUILD_DIR=str(build),
                      KOVA_BIN=str(kova), KOVA_CGU_JOBS="2")
    with tempfile.TemporaryDirectory(dir=build) as directory:
        if args.suite == "all":
            fixtures(kova, Path(directory))
        benchmark(kova, Path(directory))


if __name__ == "__main__":
    main()
