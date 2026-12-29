"""KOV-2043: batch-index validation, parity, and hot-loop envelope."""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

from run_test_env import environment
from test_goosedb_numeric import _compiler


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BATCH_INDEX = HERE / "batch_index.kova"
SCHEMA = "kova.goosedb.batch-index.v1"
ROWS = 4096
SEED = 0x5EED1234
SELECTIONS = ("all", "none", "sparse")
NULLS = ("none", "dense", "sparse", "all_null")
MAX_U32 = (1 << 32) - 1
MAX_I64 = (1 << 63) - 1
FACTS: dict = {}


def dataset(rows: int = ROWS, seed: int = SEED):
    state = seed
    mask = (1 << 64) - 1
    for _ in range(rows):
        x = (state ^ (state << 13)) & mask
        if x >= 1 << 63:
            x -= 1 << 64
        y = x ^ (x >> 7)
        state = (y ^ (y << 17)) & mask
        if state >= 1 << 63:
            state -= 1 << 64
        yield state


def row_trace(values, valid, selection):
    trace = []
    hits = 0
    for row in selection:
        result = -1 if not valid[row] else int(values[row] > 0)
        hits += result == 1
        trace.extend((row, values[row], result))
    return trace, hits


def replay_oracle(selection: str, nulls: str):
    values = list(dataset())
    valid = [{
        "none": True, "dense": i % 2 == 0, "sparse": i % 16 != 0,
        "all_null": False,
    }[nulls] for i in range(len(values))]
    selected = [
        row for row in range(len(values))
        if selection == "all" or (selection == "sparse" and row % 8 == 0)
    ]
    return row_trace(values, valid, selected)


def execute(command, env, timeout=240):
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                            timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{command}: {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout


def rss_bytes(command, env):
    if not hasattr(os, "wait4") or sys.platform not in ("darwin", "linux"):
        return None
    with tempfile.TemporaryFile() as output:
        child = subprocess.Popen(command, cwd=ROOT, env=env, stdout=output,
                                 stderr=subprocess.DEVNULL)
        _, wait_status, usage = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(wait_status)
        if child.returncode:
            raise RuntimeError(f"{command}: exited {child.returncode}")
    return usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)


class BatchIndexTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.kova = _compiler()
        cls.tempdir = tempfile.TemporaryDirectory(prefix="kov2043-index-")
        cls.temp = Path(cls.tempdir.name)
        cls.env = environment()
        FACTS.clear()
        FACTS.update({
            "schema": SCHEMA,
            "host": platform.platform(),
            "python": platform.python_version(),
            "version": cls._version(),
            "seed": SEED,
            "rows": ROWS,
            "selection": {},
            "edges": {},
            "hot_loop": {},
            "limits": {},
        })

    @classmethod
    def tearDownClass(cls):
        cls.tempdir.cleanup()

    @classmethod
    def _version(cls):
        result = subprocess.run([str(cls.kova), "--version"], text=True,
                                capture_output=True, encoding="utf-8",
                                errors="replace", timeout=30)
        return (result.stdout + result.stderr).strip()

    def build(self, source, label, opt="--opt=2"):
        binary = self.temp / (label + (".exe" if sys.platform == "win32" else ".bin"))
        cache = self.temp / f"cache-{label}"
        started = time.monotonic()
        execute([str(self.kova), "build", source.as_posix(), opt,
                 "--global-cache-dir", cache.as_posix(), "-o", binary.as_posix()], self.env)
        return binary, round((time.monotonic() - started) * 1000.0, 1)

    def test_source_contract(self):
        source = BATCH_INDEX.read_text(encoding="utf-8")
        self.assertNotIn("lossy_to", source)
        begin = source.index("// HOT_LOOP_BEGIN")
        end = source.index("// HOT_LOOP_END")
        loop = source[begin:end]
        self.assertNotIn("try_to", loop)
        self.assertNotIn("checked_", loop)
        self.assertNotIn("lossy", loop)
        for marker in ("checked_bytes", "count_u32_to_i64", "count_i64_to_u32"):
            self.assertIn(marker, source)
        result = subprocess.run(
            [str(self.kova), "check", BATCH_INDEX.as_posix(), "--emit-llvm"],
            cwd=ROOT, env=self.env, text=True, capture_output=True,
            encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ir = result.stdout
        begin = ir.index("define weak_odr hidden noundef i64 @kova_fn_goosedb_batch_index__validated_hits")
        end = ir.index("\n}", begin)
        loop = ir[begin:end]
        cmp_begin = ir.index("define weak_odr hidden noundef i64 @kova_fn_goosedb_batch_index__compare_valid")
        cmp_end = ir.index("\n}", cmp_begin)
        hot_ir = loop + "\n" + ir[cmp_begin:cmp_end]
        self.assertIn("zext i32", hot_ir)
        self.assertNotIn("trunc ", hot_ir)
        self.assertNotIn("llvm.sadd.with.overflow.i32", hot_ir)
        self.assertNotIn("llvm.ssub.with.overflow.i32", hot_ir)
        for name in ("checked_bytes", "count_i64_to_u32", "count_u32_to_usize"):
            self.assertNotIn(name, hot_ir)
        FACTS["hot_loop_ir"] = {
            "symbol": "kova_fn_goosedb_batch_index__validated_hits",
            "index_widening": "zext i32 to i64",
            "checked_conversions_in_loop": 0,
            "lossy_to_in_loop": 0,
            "ir_bytes_checked": len(loop),
        }

    def test_selfcheck_and_edges(self):
        binary, compile_ms = self.build(BATCH_INDEX, "index")
        FACTS["compile_ms"] = compile_ms
        self.assertEqual(execute([str(binary), "selftest"], self.env).split(), [
            "1", "1", "0", str(MAX_I64), "1", "0", str(MAX_I64), "1", "1",
            str(-(1 << 63)), "-1", "2", "0", str(MAX_U32), str(MAX_U32),
            *(["1"] * 10),
        ])
        output = [int(x) for x in execute([str(binary), "edge"], self.env).split()]
        cases = []
        cursor = 0

        def take_case(name, expected_rows):
            nonlocal cursor
            self.assertEqual(output[cursor], 1, name)
            cursor += 1
            expected_trace, expected_hits = expected_rows
            count = len(expected_trace) // 3
            self.assertEqual(output[cursor:cursor + len(expected_trace)],
                             expected_trace, (name, "trace"))
            cursor += len(expected_trace)
            self.assertEqual(output[cursor], expected_hits, (name, "hits"))
            cursor += 1
            cases.append({"name": name, "rows": count, "hits": expected_hits})

        take_case("empty", ([], 0))
        take_case("duplicate", row_trace([MAX_I64, -(1 << 63)],
                                         [True, False], [0, 0, 1]))
        self.assertEqual(output[cursor], 0); cursor += 1
        cases.append({"name": "empty/oob", "rows": 0, "hits": 0, "valid": False})
        self.assertEqual(output[cursor:cursor + 2], [0, 0]); cursor += 2
        cases.extend([{"name": "out_of_bounds", "valid": False},
                      {"name": "mismatched_mask", "valid": False}])
        take_case("dense", row_trace([1, 2, 3, 4],
                                     [True, False, True, False], [0, 1, 2, 3]))
        take_case("sparse", row_trace([1, 2, 3, 4, 5],
                                      [False, True, True, False, True],
                                      [0, 1, 2, 3, 4]))
        take_case("all_null", row_trace([1, 2, 3],
                                        [False, False, False], [0, 1, 2]))
        take_case("extremes", row_trace(
            [-(1 << 63), -1, 0, MAX_I64],
            [True, True, True, True], [0, 1, 2, 3, 3]))
        probes = {
            "u32_to_i64": output[cursor],
            "u32_to_usize_to_i64": output[cursor + 1],
            "next_u32_rejected": output[cursor + 2],
            "negative_u32_rejected": output[cursor + 3],
            "negative_usize_rejected": output[cursor + 4],
            "u64_max_to_i64_rejected": output[cursor + 5],
            "u32_span_ok": output[cursor + 6],
            "zero_product_ok": output[cursor + 7],
            "i64_max_times_2_overflow": output[cursor + 8],
            "last_safe_8byte_span": output[cursor + 9],
            "first_overflowing_span": output[cursor + 10],
            "negative_span_rejected": output[cursor + 11],
        }
        cursor += 12
        self.assertEqual(cursor, len(output), output[cursor:])
        self.assertEqual(probes, {
            "u32_to_i64": MAX_U32,
            "u32_to_usize_to_i64": MAX_U32,
            "next_u32_rejected": 1,
            "negative_u32_rejected": 1,
            "negative_usize_rejected": 1,
            "u64_max_to_i64_rejected": 1,
            "u32_span_ok": 1,
            "zero_product_ok": 1,
            "i64_max_times_2_overflow": 1,
            "last_safe_8byte_span": 1,
            "first_overflowing_span": 1,
            "negative_span_rejected": 1,
        })
        FACTS["edges"] = {
            "cases": cases,
            "conversion_probes": probes,
            "covered": ["empty", "duplicate", "out_of_bounds", "dense",
                        "sparse", "all_null", "boundary_extremes",
                        "synthetic_overflow"],
        }

    def test_replay_parity(self):
        binary, compile_ms = self.build(BATCH_INDEX, "index-trace")
        FACTS["compile_ms_trace"] = compile_ms
        for selection in SELECTIONS:
            for nulls in NULLS:
                case = f"{selection}/{nulls}"
                expected_trace, expected_hits = replay_oracle(selection, nulls)
                actual = [int(x) for x in execute(
                    [str(binary), "trace", selection, nulls], self.env).split()]
                self.assertEqual(actual[:-1], expected_trace, case)
                self.assertEqual(actual[-1], expected_hits, case)
                FACTS["selection"][case] = {
                    "rows": len(expected_trace) // 3,
                    "hits": expected_hits,
                    "triples_checked": len(expected_trace) // 3,
                }
        self.assertGreaterEqual(sum(v["triples_checked"] for v in FACTS["selection"].values()),
                                ROWS)

    def test_hot_loop_envelope(self):
        binary, compile_ms = self.build(BATCH_INDEX, "index-bench")
        times = []
        peaks = []
        expected_hits = sum(value > 0 for value in dataset())
        for run in range(4):
            elapsed, samples, selected, hits, alloc = [
                int(x) for x in execute(
                    [str(binary), "bench", "all", "none"], self.env).split()]
            self.assertGreater(elapsed, 0)
            self.assertEqual((samples, selected, hits),
                             (128, ROWS, expected_hits))
            self.assertEqual(alloc, 0, "hot loop allocated")
            if run:
                times.append(elapsed)
            peaks.append(rss_bytes([str(binary), "bench", "all", "none"], self.env))
        FACTS["hot_loop"] = {
            "compile_ms": compile_ms,
            "samples": 128,
            "selected_rows": ROWS,
            "triples": ROWS,
            "totals_ns": times,
            "median_total_ns": statistics.median(times),
            "rows_per_second": round(ROWS * 128 * 1e9 / statistics.median(times)),
            "heap_alloc_total": 0,
            "peak_rss_bytes": max((p for p in peaks if p is not None), default=None),
            "rss_source": "wait4 ru_maxrss" if peaks[0] is not None else None,
        }
        FACTS["limits"] = {
            "max_u32": MAX_U32,
            "max_i64": MAX_I64,
            "max_u64": (1 << 64) - 1,
            "byte_elem": 8,
            "selection_elem": 4,
            "synthetic_u32_plus_one": MAX_U32 + 1,
            "last_safe_8byte_rows": MAX_I64 // 8,
            "first_overflowing_8byte_rows": MAX_I64 // 8 + 1,
        }
if __name__ == "__main__":
    atexit.register(lambda: print(json.dumps(FACTS, indent=2, sort_keys=True)))
    _compiler()
    unittest.main()
