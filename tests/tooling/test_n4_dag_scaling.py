#!/usr/bin/env python3
"""Regression tests for Track N4 DAG frontend scaling & determinism:
- Critical-path priority ready queue & frontend-first DAG scheduling
- Parallel deferred body-hash scanning on cold builds
- Direct PkgExports deep clone into exp_arena & borrow-check ScopeArena batching
- 100% bit-identical .exports/.bpir determinism between KOVA_CGU_JOBS=1 and multi-core
- Multi-core frontend scaling and generic-template / Drop / incremental soundness
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
B10_DIR = REPO_ROOT / "benchmarks" / "b10_monorepo_incremental"
sys.path.insert(0, str(B10_DIR))
import generators  # type: ignore  # noqa: E402


def find_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    candidates = [Path(env_bin)] if env_bin else [
        REPO_ROOT / "build" / "kova.exe",
        REPO_ROOT / "build" / "Release" / "kova.exe",
        REPO_ROOT / "build" / "kova",
    ]
    for cand in candidates:
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand.resolve()
    raise FileNotFoundError(f"kova binary not found (tried {candidates})")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_timings(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "total_wall_us" in data:
            return data
    raise AssertionError(f"no JSON timings record in stdout:\n{stdout}")


def base_env(cache_dir: Path, jobs: int) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "KOVA_NO_CACHE", "KEEL_NO_CACHE", "KOVA_NOOP_FASTPATH",
        "KEEL_LOCAL_CACHE_DIR", "KEEL_FRONTEND_CACHE", "KEEL_CGU_CACHE", "KOVA_RT_LIB",
    ):
        env.pop(key, None)
    env["LC_ALL"] = "C"
    env["KEEL_CACHE_DIR"] = str(cache_dir)
    env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KOVA_CGU_JOBS"] = str(jobs)
    env["KEEL_CGU_JOBS"] = str(jobs)
    env["KOVA_QUERY_JOBS"] = str(jobs)
    return env


def run_kova(kova: Path, args: list[str], cwd: Path, env: dict[str, str]) -> tuple[float, dict]:
    t0 = time.perf_counter()
    res = subprocess.run(
        [str(kova), *args, "--timings", "--format=json"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0
    if res.returncode != 0:
        raise AssertionError(
            f"command failed ({res.returncode}): {kova} {' '.join(args)}\n"
            f"stdout:\n{res.stdout[-2000:]}\nstderr:\n{res.stderr[-2000:]}"
        )
    return wall_ms, parse_timings(res.stdout)


def run_exe(exe: Path, cwd: Path, env: dict[str, str]) -> str:
    res = subprocess.run(
        [str(exe)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        raise AssertionError(f"{exe} exited {res.returncode}\n{res.stderr}")
    return res.stdout


class TestN4DagScalingStructure(unittest.TestCase):
    def test_dag_critical_path_heap_and_parallel_body_scan(self) -> None:
        qdag = (REPO_ROOT / "compiler" / "kova_query_dag.kova").read_text(encoding="utf-8")
        self.assertIn("fn dag_enqueue_fe_job(", qdag)
        self.assertIn("fn dag_try_claim_fe_job(", qdag)
        self.assertIn("fn dag_deep_clone_pkg_exports(", qdag)
        self.assertIn("needs_body_hash_scan: bool", qdag)
        self.assertIn("keel_mem_spin_pause", qdag)
        self.assertIn("keel_carrier_spin_yield", qdag)
        self.assertIn("be_backpressure_limit", qdag)
        self.assertIn("fn dag_exports_has_sync_hof_candidate(", qdag)
        self.assertIn("has_unloaded_hydratable", qdag)

    def test_borrow_checker_batches_scope_arena(self) -> None:
        borrow = (REPO_ROOT / "compiler" / "kova_hir_borrow.kova").read_text(encoding="utf-8")
        idx = borrow.index("pub fn check_borrows(")
        snippet = borrow[idx : idx + 1200]
        self.assertIn("while batch_start < total_bodies", snippet)
        self.assertIn('let scratch = ScopeArena.new_pass("hir.borrow.body")', snippet)

    def test_syntax_parser_fast_stream_backing(self) -> None:
        syn = (REPO_ROOT / "compiler" / "kova_syntax_arena.kova").read_text(encoding="utf-8")
        self.assertIn("struct SyntaxParserBacking", syn)
        self.assertIn("kinds_narrow: DomainVec[i32]", syn)
        self.assertIn("texts_vec: DomainVec[String]", syn)


class TestN4DagScalingEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova()

    def test_b10_determinism_jobs1_vs_jobs8_and_incremental(self) -> None:
        """KOVA_CGU_JOBS=1 vs KOVA_CGU_JOBS=8 must emit bit-identical .exports & .bpir."""
        with tempfile.TemporaryDirectory(prefix="n4-det-") as td:
            base = Path(td)
            graph = generators.package_graph(30)
            leaf = generators.leaf_packages(graph)[-1]
            ws = generators.write_workspace("keel", base / "ws", graph)
            expected_orig = generators.expected_checksum(graph)
            expected_leaf = generators.expected_checksum(graph, edited_leaf=leaf)
            expected_root = generators.expected_checksum(graph, edited_leaf=leaf, edited_root=True)

            exe_suffix = ".exe" if os.name == "nt" else ""
            cache1 = base / "cache_j1"
            cache8 = base / "cache_j8"
            out1 = base / f"app_j1{exe_suffix}"
            out8 = base / f"app_j8{exe_suffix}"
            env1 = base_env(cache1, 1)
            env8 = base_env(cache8, 8)

            _, t_j1 = run_kova(self.kova, ["build", str(ws.root), "-o", str(out1)], ws.root, env1)
            _, t_j8 = run_kova(self.kova, ["build", str(ws.root), "-o", str(out8)], ws.root, env8)
            self.assertLessEqual(t_j1.get("peak_rss_mib", 0), 500.0, f"j1 peak RSS regressed: {t_j1.get('peak_rss_mib')}")
            self.assertLessEqual(t_j8.get("peak_rss_mib", 0), 600.0, f"j8 peak RSS regressed: {t_j8.get('peak_rss_mib')}")

            self.assertEqual(
                generators.verify_checksum(run_exe(out1, ws.root, env1), expected_orig, "j1-cold"),
                expected_orig,
            )
            self.assertEqual(
                generators.verify_checksum(run_exe(out8, ws.root, env8), expected_orig, "j8-cold"),
                expected_orig,
            )

            # Every emitted .exports and .bpir file must be 100% bit-identical across thread schedules!
            for ext in ("*.exports", "*.bpir"):
                f1 = {p.relative_to(cache1): sha256_file(p) for p in sorted(cache1.rglob(ext))}
                f8 = {p.relative_to(cache8): sha256_file(p) for p in sorted(cache8.rglob(ext))}
                self.assertGreaterEqual(len(f1), 30, f"expected >= 30 {ext} artifacts")
                self.assertEqual(set(f1.keys()), set(f8.keys()), f"{ext} key set mismatch between jobs=1 and jobs=8")
                mismatches = [str(k) for k in f1 if f1[k] != f8[k]]
                self.assertEqual(mismatches, [], f"{ext} non-deterministic bytes: {mismatches[:5]}")

            # Leaf edit + root interface edit must preserve exact oracle checksums at both jobs=1 and jobs=8
            generators.edit_leaf_body(ws, leaf)
            _, t_j1 = run_kova(self.kova, ["build", str(ws.root), "-o", str(out1)], ws.root, env1)
            _, t_j8 = run_kova(self.kova, ["build", str(ws.root), "-o", str(out8)], ws.root, env8)
            self.assertLessEqual(t_j1.get("peak_rss_mib", 0), 500.0, f"j1 peak RSS regressed: {t_j1.get('peak_rss_mib')}")
            self.assertLessEqual(t_j8.get("peak_rss_mib", 0), 600.0, f"j8 peak RSS regressed: {t_j8.get('peak_rss_mib')}")
            self.assertEqual(
                generators.verify_checksum(run_exe(out1, ws.root, env1), expected_leaf, "j1-leaf"),
                expected_leaf,
            )
            self.assertEqual(
                generators.verify_checksum(run_exe(out8, ws.root, env8), expected_leaf, "j8-leaf"),
                expected_leaf,
            )

            generators.edit_root_interface(ws)
            _, t_j1 = run_kova(self.kova, ["build", str(ws.root), "-o", str(out1)], ws.root, env1)
            _, t_j8 = run_kova(self.kova, ["build", str(ws.root), "-o", str(out8)], ws.root, env8)
            self.assertLessEqual(t_j1.get("peak_rss_mib", 0), 500.0, f"j1 peak RSS regressed: {t_j1.get('peak_rss_mib')}")
            self.assertLessEqual(t_j8.get("peak_rss_mib", 0), 600.0, f"j8 peak RSS regressed: {t_j8.get('peak_rss_mib')}")
            self.assertEqual(
                generators.verify_checksum(run_exe(out1, ws.root, env1), expected_root, "j1-root"),
                expected_root,
            )
            self.assertEqual(
                generators.verify_checksum(run_exe(out8, ws.root, env8), expected_root, "j8-root"),
                expected_root,
            )

    def test_b10_check_multicore_scaling(self) -> None:
        """Multi-core DAG frontend must scale cleanly on 50-pkg B10."""
        cpus = os.cpu_count() or 1
        workers = min(8, cpus)
        with tempfile.TemporaryDirectory(prefix="n4-scale-") as td:
            base = Path(td)
            graph = generators.package_graph(50)
            ws = generators.write_workspace("keel", base / "ws", graph)

            _, t1 = run_kova(self.kova, ["check", str(ws.root)], ws.root, base_env(base / "c1", 1))
            _, tn = run_kova(self.kova, ["check", str(ws.root)], ws.root, base_env(base / "cn", workers))
            self.assertEqual(t1["frontend_package_misses"], tn["frontend_package_misses"])
            if workers >= 4:
                speedup = t1["parse_us"] / max(1, tn["parse_us"])
                self.assertGreaterEqual(
                    speedup, 2.0,
                    f"expected >= 2.0x parse_us scaling on {workers} cores, got {speedup:.2f}x "
                    f"(j1={t1['parse_us']}us, j{workers}={tn['parse_us']}us)",
                )

    def test_generics_drop_and_reexport_soundness(self) -> None:
        """Verify template hydration, Drop impl lookup, and pub import survive DAG fast paths."""
        with tempfile.TemporaryDirectory(prefix="n4-tpl-") as td:
            base = Path(td)
            proj = base / "proj"
            (proj / "src" / "tpl").mkdir(parents=True)
            (proj / "src" / "mid").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "n4tpl", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "tpl" / "tpl.kova").write_text(
                "package n4tpl.tpl\n"
                "pub struct Boxed[T] { pub v: T }\n"
                "pub fn wrap_val[T](x: T) -> Boxed[T] { return Boxed[T] { v: x } }\n"
                "@unique\n"
                "pub struct Guard { pub tag: i64 }\n"
                "impl Drop for Guard { fn drop(mut self) { } }\n",
                encoding="utf-8",
            )
            (proj / "src" / "mid" / "mid.kova").write_text(
                "package n4tpl.mid\n"
                "pub import tpl.{Boxed, wrap_val, Guard}\n"
                "pub fn make_val(x: i64) -> i64 {\n"
                "    let b = wrap_val[i64](x + 10)\n"
                "    let g = Guard { tag: b.v }\n"
                "    return g.tag\n"
                "}\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package n4tpl.app\n"
                "import mid\n"
                "fn main() -> i64 {\n"
                "    let b = wrap_val[i64](5)\n"
                "    println(make_val(b.v))\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            exe_suffix = ".exe" if os.name == "nt" else ""
            exe = base / f"app{exe_suffix}"
            env = base_env(base / "cache", 4)
            run_kova(self.kova, ["build", str(proj), "-o", str(exe)], proj, env)
            self.assertEqual(run_exe(exe, proj, env).strip(), "15")

    def test_warm_disk_hydrated_sync_hof_specialization(self) -> None:
        """Warm rebuild with disk-hydrated upstream pub suspending HOF must hydrate on demand so downstream @no_suspend caller stays valid."""
        with tempfile.TemporaryDirectory(prefix="n4-synchof-") as td:
            base = Path(td)
            proj = base / "proj"
            (proj / "src" / "hof").mkdir(parents=True)
            (proj / "src" / "mid").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "n4hof", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "hof" / "hof.kova").write_text(
                "package n4hof.hof\n"
                "pub fn apply_cb(x: i64, f: fn(i64) -> i64) -> i64 {\n"
                "    return f(x) + 1\n"
                "}\n",
                encoding="utf-8",
            )
            mid_path = proj / "src" / "mid" / "mid.kova"
            mid_path.write_text(
                "package n4hof.mid\n"
                "import hof\n"
                "pub fn run_sync(v: i64) -> i64 {\n"
                "    return apply_cb(v, |n: i64| -> i64 { return n * 2 })\n"
                "}\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package n4hof.app\n"
                "import mid\n"
                "@no_suspend\n"
                "fn verify_sync(v: i64) -> i64 {\n"
                "    return run_sync(v)\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    println(verify_sync(10))\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            exe_suffix = ".exe" if os.name == "nt" else ""
            exe = base / f"app{exe_suffix}"
            env = base_env(base / "cache", 4)
            # 1. Cold build populates disk cache for `n4hof.hof`; `n4hof.mid.run_sync`
            #    specializes `apply_cb` so `@no_suspend verify_sync` compiles cleanly.
            run_kova(self.kova, ["build", str(proj), "-o", str(exe)], proj, env)
            self.assertEqual(run_exe(exe, proj, env).strip(), "21")

            # 2. Edit `mid` only: `n4hof.hof` hydrates from disk (no live HIR),
            #    yet `mid` must still trigger on-demand HIR hydration so
            #    `specialize_sync_hof_calls` keeps `run_sync` non-suspending for `@no_suspend verify_sync`.
            mid_path.write_text(
                "package n4hof.mid\n"
                "import hof\n"
                "pub fn run_sync(v: i64) -> i64 {\n"
                "    return apply_cb(v, |n: i64| -> i64 { return n * 3 })\n"
                "}\n",
                encoding="utf-8",
            )
            run_kova(self.kova, ["build", str(proj), "-o", str(exe)], proj, env)
            self.assertEqual(run_exe(exe, proj, env).strip(), "31")


if __name__ == "__main__":
    unittest.main()
