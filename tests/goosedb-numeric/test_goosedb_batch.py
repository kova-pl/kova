"""KOV-2043: replay the KOV-1997 signed comparison through compact gathers."""
import itertools
import json
import os
from pathlib import Path
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

from test_goosedb_numeric import HERE, KERNEL, ROOT, _compiler, _env, _parse_bench_lines

BATCH = HERE / "batch.kova"
ROWS = 4096
SEED = 0x5EED1234


def dataset():
    state = SEED
    mask = (1 << 64) - 1
    for _ in range(ROWS):
        x = (state ^ (state << 13)) & mask
        if x >= 1 << 63:
            x -= 1 << 64
        y = x ^ (x >> 7)
        state = (y ^ (y << 17)) & mask
        if state >= 1 << 63:
            state -= 1 << 64
        yield state


def oracle(selection, nulls):
    trace = []
    hits = 0
    for i, value in enumerate(dataset()):
        if selection == "none" or (selection == "sparse" and i % 8):
            continue
        valid = {"none": True, "dense": i % 2 == 0,
                 "sparse": i % 16 != 0, "all_null": False}[nulls]
        result = int(value > 0) if valid else -1
        hits += result == 1
        trace.extend((i, value, result))
    return trace + [hits]


def trace_kernel():
    # Instrument only a temporary copy. Keep the original predicate and hit
    # counter, emit nulls too, and stop after the first signed comparison.
    source = KERNEL.read_text(encoding="utf-8")
    branch = """if row_selected(selection, i) && row_not_null(nulls, i) {
            if kgt_i64(values[i], bound) { hits += 1 }
        }"""
    end = "    let h_u64 = compare_u64("
    if source.count(end) != 1 or source.count(branch) != 1:
        raise ValueError("review KOV-1997 trace insertion points")
    source = source.split(end)[0] + "    print_i64(h_i64)\n    return 0\n}\n"
    traced = branch.replace("hits += 1 }", """hits += 1
                result = 1
            } else { result = 0 }""")
    return source.replace(branch, "let mut result: i64 = -1\n        " + traced + """
        if row_selected(selection, i) {
            print_i64(i)
            print_i64(values[i])
            print_i64(result)
        }""")


def execute(command, env):
    result = subprocess.run(command, env=env, cwd=ROOT, capture_output=True,
                            text=True, timeout=120, encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"{command}: {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout


def measure(binary, name, env, temp, expected_result):
    times, peaks = [], []
    for run in range(4):
        # wait4 gives this process's high-water mark, excluding the compiler.
        if hasattr(os, "wait4") and sys.platform in ("darwin", "linux"):
            with tempfile.TemporaryFile(dir=temp) as output:
                with subprocess.Popen([binary], env=env, stdout=output) as child:
                    _, status, usage = os.wait4(child.pid, 0)
                    child.returncode = os.waitstatus_to_exitcode(status)
                    if child.returncode:
                        raise RuntimeError(f"{binary} exited {child.returncode}")
                output.seek(0)
                text = output.read().decode()
                if run:
                    peaks.append(usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024))
        else:
            text = execute([binary], env)
        result = text.rstrip().split("\n")[-1]
        if result != str(expected_result):
            raise ValueError(f"{name} run {run}: expected {expected_result}, got {result!r}")
        row, = (r for r in _parse_bench_lines(text) if r["name"] == name)
        if row["iterations"] != 64 or row["total_ns"] <= 0:
            raise ValueError(row)
        if run:
            times.append(row["total_ns"])
    return {"total_ns": times, "peak_rss_bytes": max(peaks, default=None),
            "rows_per_second": round(ROWS * 64 * 1e9 / statistics.median(times))}


class BatchReplay(unittest.TestCase):
    def test_replay(self):
        self.assertIsNone(re.search(r"\blossy_to\b", BATCH.read_text(encoding="utf-8")))
        compiler = _compiler()
        env = _env()
        env.pop("KOV2043_TRACE", None)
        env.update(KOV_BENCH_BATCH_ROWS=str(ROWS), KOV_BENCH_SELECTION="all",
                   KOV_BENCH_NULLS="none")
        # With all rows valid and selected, both signed kernels count positives.
        # The unsigned kernel counts every nonzero bit pattern.
        signed = sum(value > 0 for value in dataset())
        unsigned = sum(value != 0 for value in dataset())
        checksums = {BATCH: signed, KERNEL: 2 * signed + unsigned}
        report = {"host": platform.platform(), "seed": SEED, "rows": ROWS,
                  "opt": 2, "warmup": 1, "runs": 3, "parity": {}}
        with tempfile.TemporaryDirectory(prefix="kov2043-") as directory:
            temp = Path(directory)
            probe = temp / "reference.kova"
            probe.write_text(trace_kernel(), encoding="utf-8")
            # Run boundary assertions with optimizations off as well.
            execute([compiler, "run", BATCH, "--opt=0"], env)
            for source in (KERNEL, BATCH, probe):
                binary = temp / (source.stem + ".exe")
                start = time.monotonic()
                execute([compiler, "build", source, "--opt=2", "--global-cache-dir",
                         temp / source.stem, "-o", binary], env)
                ms = round((time.monotonic() - start) * 1000, 1)
                if source != probe:
                    series = "compare" if source == KERNEL else "batch"
                    metrics = measure(binary, f"goosedb.{series}.i64", env, temp,
                                      checksums[source])
                    report[series] = dict(metrics, compile_ms=ms)

            for selection, nulls in itertools.product(
                    ("all", "none", "sparse"), ("none", "dense", "sparse", "all_null")):
                case = f"{selection}/{nulls}"
                replay = dict(env, KOV2043_TRACE="1", KOV_BENCH_SELECTION=selection,
                              KOV_BENCH_NULLS=nulls)
                expected = oracle(selection, nulls)
                for name in ("reference", "batch"):
                    output = execute([temp / (name + ".exe")], replay)
                    actual = list(map(int, output.split()))
                    self.assertEqual(len(actual), len(expected), (case, name))
                    self.assertEqual(actual[2:-1:3].count(1), actual[-1], (case, name))
                    for position, (got, want) in enumerate(zip(actual, expected)):
                        self.assertEqual(got, want, (case, name, divmod(position, 3)))
                report["parity"][case] = {"rows": len(expected) // 3, "hits": expected[-1]}
        print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    _compiler()
    unittest.main()
