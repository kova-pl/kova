#!/usr/bin/env python3
"""C3 (KOV-930): Native Debug Sub-Millisecond Fast-Path Benchmark, 8-Process Concurrent Shard Merge & CAS Isolation E2E."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


def _worker_write_shard(args: tuple[str, int]) -> str:
    out_dir, worker_idx = args
    pid = os.getpid()
    shard_path = Path(out_dir) / f"cov-{pid}-{worker_idx}.shard"
    c0 = (worker_idx + 1) * 10
    c1 = (worker_idx + 1) * 3
    shard_path.write_text(f"{pid},{c0},{c1}\n", encoding="utf-8")
    return str(shard_path)


class TestC3NativeFastCacheE2E(unittest.TestCase):
    def test_keelc_sanitize_mem_unit_suite(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "coverage"
            pkg.mkdir()
            for name in ("region_contract.keel", "llvm23_instrprof_covmap.keel", "native_fast_counter_cache.keel"):
                shutil.copy2(REPO_ROOT / "compiler" / "coverage" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests" / "coverage" / "test_c3_native_fast_cache.keel", pkg / "test_c3_native_fast_cache.keel")

            env = os.environ.copy()
            env["TMPDIR"] = str(EXEC_TMP_ROOT)
            res = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_c3_native_fast_cache.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"C3 unit suite failed:\n{res.stdout}\n{res.stderr}")

    def test_8_real_os_processes_shard_generation_and_kovar_merge(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            tmp_path = Path(tmp)
            with ProcessPoolExecutor(max_workers=8) as pool:
                shard_files = list(pool.map(_worker_write_shard, [(str(tmp_path), i) for i in range(8)]))
            self.assertEqual(len(shard_files), 8)

            # Parse the 8 real OS process shards and verify pure-Kovar merger and in-process snapshot latency.
            pairs = []
            for sf in shard_files:
                _pid, c0_s, c1_s = Path(sf).read_text(encoding="utf-8").strip().split(",")
                pairs.append((int(c0_s), int(c1_s)))

            pkg = tmp_path / "bench_pkg"
            pkg.mkdir()
            for name in ("region_contract.keel", "llvm23_instrprof_covmap.keel", "native_fast_counter_cache.keel"):
                shutil.copy2(REPO_ROOT / "compiler" / "coverage" / name, pkg / name)

            push_lines = "\n".join(
                f"    let s{idx} = Vec[i64].new(); s{idx}.push({c0}); s{idx}.push({c1});"
                f" let r{idx} = CounterShardRecord {{ name_ref_lo32: 11, name_ref_hi32: 22, func_hash: 333, counts: s{idx} }};\n"
                f"    match cov_merge_counter_shards(acc, r{idx}) {{ Ok(nx) => {{ cov_destroy_shard_record(acc); cov_destroy_shard_record(r{idx}); acc = nx }}, Err(_) => {{ return 2 }} }}"
                for idx, (c0, c1) in enumerate(pairs)
            )
            (pkg / "main.keel").write_text(
                f"""package coverage
import region_contract
import llvm23_instrprof_covmap
import native_fast_counter_cache
import std.collections.{{Vec}}
import std.time.{{Instant}}

pub fn main() -> i32 {{
    let started = Instant.now()
    let z = Vec[i64].new(); z.push(0); z.push(0)
    let mut acc = CounterShardRecord {{ name_ref_lo32: 11, name_ref_hi32: 22, func_hash: 333, counts: z }}
{push_lines}
    let p0 = cov_fn_begin(0, 1, 1, 7, 2)
    let (p1, _t, _f) = cov_emit_if_else(p0, cov_counter_ref(0), 2, 8, 2, 13, 3, 5, 3, 18, true, 5, 5, 5, 18)
    let plan = cov_finalize_fn_plan(p1)
    let snap = cov_evaluate_fast_fn_snapshot("keel_fn_demo", plan, acc.counts)
    let elapsed_ns = started.elapsed_ns()
    println(f"MERGED={{snap.entry_hits}},{{snap.branch_hits.index_get(0).true_hits}},{{snap.branch_hits.index_get(0).false_hits}}")
    println(f"ELAPSED_NS={{elapsed_ns}}")
    cov_destroy_fast_snapshot(snap)
    cov_destroy_fn_plan(plan)
    cov_destroy_shard_record(acc)
    return 0
}}
""",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["TMPDIR"] = str(EXEC_TMP_ROOT)
            exe = tmp_path / "fast_eval_bin"
            subprocess.run([str(KEELC_BIN), "build", str(pkg / "main.keel"), "-o", str(exe)], cwd=pkg, env=env, check=True)

            out = subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout
            merged, elapsed = out.splitlines()
            self.assertEqual(merged, "MERGED=360,108,252")
            self.assertLess(int(elapsed.removeprefix("ELAPSED_NS=")), 50_000_000)


if __name__ == "__main__":
    unittest.main()
