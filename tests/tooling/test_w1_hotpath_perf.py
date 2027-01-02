#!/usr/bin/env python3
"""Regression & soundness tests for W1 hot-path optimizations:
- Detached transferable HIR attrs (early HIR arena reclaim / Peak RSS reduction)
- Pre-DAG Tier A Final-Binary CAS restore (`worktree2_cold`)
- Sound Whole-Program Reachability & Plan Snapshot (`m22-reach-plan/`)
- LRU-eviction prevention for `--emit-llvm` and `--emit-cbpir`
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
B10_DIR = REPO_ROOT / "benchmarks" / "b10_monorepo_incremental"
sys.path.insert(0, str(B10_DIR))
import generators  # type: ignore  # noqa: E402


def find_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    candidates = [Path(env_bin)] if env_bin else [
        Path("/tmp/bld-w1-hotpath/kova"),
        REPO_ROOT / "build" / "kova",
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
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


def run_build_with_stderr(kova: Path, src: Path, out: Path, env: dict[str, str], extra: list[str] | None = None) -> tuple[dict, str]:
    cmd = [str(kova), "build", str(src), "-o", str(out), "--timings", "--format=json", *(extra or [])]
    res = subprocess.run(cmd, cwd=src if src.is_dir() else src.parent, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{res.stdout[-2000:]}\nstderr:\n{res.stderr[-2000:]}"
        )
    return parse_timings(res.stdout), res.stderr


def run_build(kova: Path, src: Path, out: Path, env: dict[str, str], extra: list[str] | None = None) -> dict:
    timings, _ = run_build_with_stderr(kova, src, out, env, extra)
    return timings


def run_exe(exe: Path, cwd: Path, env: dict[str, str], *, strip: bool = True) -> str:
    res = subprocess.run([str(exe)], cwd=cwd if cwd.is_dir() else cwd.parent, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"{exe} exited {res.returncode}\n{res.stderr}")
    return res.stdout.strip() if strip else res.stdout


class TestW1HotPathStructure(unittest.TestCase):
    def test_emit_llvm_and_emit_cbpir_disable_lru_eviction(self) -> None:
        qbuild = (REPO_ROOT / "compiler" / "kova_query_build.kova").read_text(encoding="utf-8")
        self.assertIn('if need_objects || emit_llvm || !str_eq(emit_cbpir_path, "")', qbuild)

    def test_dag_detaches_transferable_attrs_and_reclaims_hir(self) -> None:
        qdag = (REPO_ROOT / "compiler" / "kova_query_dag.kova").read_text(encoding="utf-8")
        self.assertIn("exported_attrs: Option[DomainMap[String, String]]", qdag)
        self.assertIn("fe_out.exported_attrs = detached_opt", qdag)
        # Ensure `dag_hir_needed_by_downstream` no longer retains full HIRs purely for attrs
        idx = qdag.index("fn dag_hir_needed_by_downstream(")
        body = qdag[idx : idx + 1500]
        self.assertNotIn("hir_attr_is_transferable_from_upstream(ak)", body)

    def test_cache_hydrates_with_shared_fs_and_lazy_bpir(self) -> None:
        qcache = (REPO_ROOT / "compiler" / "kova_query_cache.kova").read_text(encoding="utf-8")
        self.assertIn("pub fn hydrate_db_from_cache_ex(", qcache)
        self.assertIn("lazy_bpir: bool", qcache)
        self.assertIn("hydrate_pkg_from_cache_fs(fs, db, pid, lazy_bpir)", qcache)

    def test_pre_dag_final_bin_key_and_experimental_short_circuit(self) -> None:
        qbuild = (REPO_ROOT / "compiler" / "kova_query_build.kova").read_text(encoding="utf-8")
        self.assertIn("fn qbuild_final_bin_graph_key_fast(", qbuild)
        self.assertIn("if experimental.len() > 0 {", qbuild)
        self.assertIn("fn qbuild_reach_plan_try_fastpath(", qbuild)
        self.assertIn("fn qbuild_cbpir_reach_sig(", qbuild)


class TestW1HotPathEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova()

    def _base_env(self, cache_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "KOVA_NO_CACHE", "KEEL_NO_CACHE", "KOVA_NOOP_FASTPATH",
            "KEEL_LOCAL_CACHE_DIR", "KEEL_FRONTEND_CACHE", "KEEL_CGU_CACHE", "KOVA_RT_LIB",
        ):
            env.pop(key, None)
        env["LC_ALL"] = "C"
        env["KEEL_CACHE_DIR"] = str(cache_dir)
        env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
        return env

    def test_reach_plan_leaf_edit_and_new_dead_callee_soundness(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w1-reach-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "up").mkdir(parents=True)
            (proj / "src" / "leaf").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "w1proj", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "up" / "up.kova").write_text(
                "package w1proj.up\n"
                "pub enum Kind { Zero, Pos }\n"
                "pub fn live_fn(x: i64) -> i64 { return x + 10 }\n"
                "pub fn initially_dead_fn(x: i64) -> i64 { return x * 100 + 7 }\n",
                encoding="utf-8",
            )
            leaf_path = proj / "src" / "leaf" / "leaf.kova"
            leaf_path.write_text(
                "package w1proj.leaf\n"
                "import up\n"
                "fn secret() -> i64 { return 3 }\n"
                "pub fn run_leaf(x: i64) -> i64 { return live_fn(x) + secret() }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package w1proj.app\n"
                "import leaf\n"
                "fn main() -> i64 { println(run_leaf(5)); return 0 }\n",
                encoding="utf-8",
            )

            exe = base / "app"
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "18")
            plans = list((cache / "m22-reach-plan").rglob("*.v3"))
            self.assertGreaterEqual(len(plans), 1, "expected reachability plan snapshot")

            # 1. Pure constant edit in private leaf function -> MUST HIT reachability plan fastpath
            leaf_path.write_text(
                "package w1proj.leaf\n"
                "import up\n"
                "fn secret() -> i64 { return 9 }\n"
                "pub fn run_leaf(x: i64) -> i64 { return live_fn(x) + secret() }\n",
                encoding="utf-8",
            )
            _, err_hit = run_build_with_stderr(self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1"))
            self.assertIn("[reach-plan] hit=1", err_hit)
            self.assertEqual(run_exe(exe, proj, env), "24")

            # 2. Private body edit that calls a PREVIOUSLY DEAD upstream function MUST
            #    invalidate reach_sig (NO reach-plan hit), re-run full reachability, and link cleanly!
            leaf_path.write_text(
                "package w1proj.leaf\n"
                "import up\n"
                "fn secret() -> i64 { return initially_dead_fn(2) }\n"
                "pub fn run_leaf(x: i64) -> i64 { return live_fn(x) + secret() }\n",
                encoding="utf-8",
            )
            _, err_miss = run_build_with_stderr(self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1"))
            self.assertNotIn("[reach-plan] hit=1", err_miss)
            self.assertEqual(run_exe(exe, proj, env), "222")

            # 3. Corrupt reachability plan snapshot -> fail closed and rebuild cleanly
            for p in (cache / "m22-reach-plan").rglob("*.v3"):
                raw = bytearray(p.read_bytes())
                raw[len(raw) // 2] ^= 0xFF
                p.write_bytes(raw)
            leaf_path.write_text(
                "package w1proj.leaf\n"
                "import up\n"
                "fn secret() -> i64 { return initially_dead_fn(3) }\n"
                "pub fn run_leaf(x: i64) -> i64 { return live_fn(x) + secret() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "322")

            # 4. Delete a cached .o file -> fail closed and rebuild cleanly
            objs = list((cache / "m22-obj").rglob("*.o"))
            self.assertGreaterEqual(len(objs), 1)
            objs[0].unlink()
            leaf_path.write_text(
                "package w1proj.leaf\n"
                "import up\n"
                "fn secret() -> i64 { return initially_dead_fn(4) }\n"
                "pub fn run_leaf(x: i64) -> i64 { return live_fn(x) + secret() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "422")

    def test_reach_plan_successive_dirty_packages_preserve_allowed_bits(self) -> None:
        """P0 #2 regression: editing pkg A then pkg B must preserve B's allowed_bits."""
        with tempfile.TemporaryDirectory(prefix="w1-succ-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "pkga").mkdir(parents=True)
            (proj / "src" / "pkgb").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "w1succ", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            a_path = proj / "src" / "pkga" / "pkga.kova"
            b_path = proj / "src" / "pkgb" / "pkgb.kova"
            a_path.write_text(
                "package w1succ.pkga\n"
                "fn a_helper() -> i64 { return 10 }\n"
                "pub fn get_a() -> i64 { return a_helper() }\n",
                encoding="utf-8",
            )
            b_path.write_text(
                "package w1succ.pkgb\n"
                "fn b_helper() -> i64 { return 20 }\n"
                "pub fn get_b() -> i64 { return b_helper() }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package w1succ.app\n"
                "import pkga\n"
                "import pkgb\n"
                "fn main() -> i64 { println(get_a() + get_b()); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / "app"
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "30")

            # Edit pkg A -> reach-plan hit (and re-saves plan!)
            a_path.write_text(
                "package w1succ.pkga\n"
                "fn a_helper() -> i64 { return 100 }\n"
                "pub fn get_a() -> i64 { return a_helper() }\n",
                encoding="utf-8",
            )
            _, err_a = run_build_with_stderr(self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1"))
            self.assertIn("[reach-plan] hit=1", err_a)
            self.assertEqual(run_exe(exe, proj, env), "120")

            # THEN edit pkg B -> MUST STILL hit reach-plan and preserve BOTH A and B!
            b_path.write_text(
                "package w1succ.pkgb\n"
                "fn b_helper() -> i64 { return 200 }\n"
                "pub fn get_b() -> i64 { return b_helper() }\n",
                encoding="utf-8",
            )
            _, err_b = run_build_with_stderr(self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1"))
            self.assertIn("[reach-plan] hit=1", err_b)
            self.assertEqual(run_exe(exe, proj, env), "300")

    def test_reach_plan_tampered_object_rejected_and_rebuilt(self) -> None:
        """P0 #3 regression: in-place modified clean .o must be rejected, invalidated, and rebuilt."""
        with tempfile.TemporaryDirectory(prefix="w1-tamper-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "up").mkdir(parents=True)
            (proj / "src" / "leaf").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "w1tamp", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "up" / "up.kova").write_text(
                "package w1tamp.up\n"
                "pub fn base_val() -> i64 { return 40 }\n",
                encoding="utf-8",
            )
            leaf_path = proj / "src" / "leaf" / "leaf.kova"
            leaf_path.write_text(
                "package w1tamp.leaf\n"
                "import up\n"
                "fn delta() -> i64 { return 2 }\n"
                "pub fn compute() -> i64 { return base_val() + delta() }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package w1tamp.app\n"
                "import leaf\n"
                "fn main() -> i64 { println(compute()); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / "app"
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "42")

            # Overwrite every cached .o in place preserving exact inode, size, and mtime_ns.
            objs = list((cache / "m22-obj").rglob("*.o"))
            self.assertGreaterEqual(len(objs), 1)
            for obj in objs:
                st = obj.stat()
                os.chmod(obj, st.st_mode | 0o200)
                corrupt = (b"X" * st.st_size) if st.st_size > 0 else b"X"
                with obj.open("r+b") as f:
                    f.seek(0)
                    f.write(corrupt)
                os.utime(obj, ns=(st.st_atime_ns, st.st_mtime_ns))

            # Edit leaf so Tier-A final-bin CAS misses and reach-plan validates clean .o files.
            leaf_path.write_text(
                "package w1tamp.leaf\n"
                "import up\n"
                "fn delta() -> i64 { return 7 }\n"
                "pub fn compute() -> i64 { return base_val() + delta() }\n",
                encoding="utf-8",
            )
            _, err = run_build_with_stderr(self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1"))
            self.assertNotIn("[reach-plan] hit=1", err)
            # Both clean packages (`up` and `app`) had tampered .o files and MUST be invalidated and re-emitted.
            self.assertIn("kova cgu emit pkg=w1tamp.up", err)
            self.assertIn("kova cgu emit pkg=w1tamp.app", err)
            self.assertIn("kova cgu emit pkg=w1tamp.leaf", err)
            self.assertEqual(run_exe(exe, proj, env), "47")

    def test_reach_plan_miss_corrupt_lazy_bpir_recovers(self) -> None:
        """P1 #7 regression: corrupt lazy .bpir on reach-plan miss must recover cleanly."""
        with tempfile.TemporaryDirectory(prefix="w1-bpir-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "up").mkdir(parents=True)
            (proj / "src" / "leaf").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "w1bpir", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "up" / "up.kova").write_text(
                "package w1bpir.up\n"
                "pub fn live_v() -> i64 { return 10 }\n"
                "pub fn dead_v() -> i64 { return 90 }\n",
                encoding="utf-8",
            )
            leaf_path = proj / "src" / "leaf" / "leaf.kova"
            leaf_path.write_text(
                "package w1bpir.leaf\n"
                "import up\n"
                "fn extra() -> i64 { return 5 }\n"
                "pub fn total() -> i64 { return live_v() + extra() }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package w1bpir.app\n"
                "import leaf\n"
                "fn main() -> i64 { println(total()); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / "app"
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "15")

            # Corrupt ALL cached .bpir files (clean dependency `up` stays lazy under existing reach plan).
            bpirs = list(cache.rglob("*.bpir"))
            self.assertGreaterEqual(len(bpirs), 2)
            for bp in bpirs:
                bp.write_bytes(b"CORRUPT_BPIR_PAYLOAD")

            # Force reach-plan miss by calling previously dead `dead_v()`.
            leaf_path.write_text(
                "package w1bpir.leaf\n"
                "import up\n"
                "fn extra() -> i64 { return dead_v() }\n"
                "pub fn total() -> i64 { return live_v() + extra() }\n",
                encoding="utf-8",
            )
            _, err = run_build_with_stderr(self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1"))
            self.assertNotIn("[reach-plan] hit=1", err)
            self.assertEqual(run_exe(exe, proj, env), "100")

    def test_b10_20pkg_parity_and_worktree2_pre_dag_restore(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w1-b10-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            graph = generators.package_graph(20)
            leaf = generators.leaf_packages(graph)[-1]
            ws = generators.write_workspace("keel", base / "wt1", graph)
            expected_orig = generators.expected_checksum(graph)
            expected_edited = generators.expected_checksum(graph, edited_leaf=leaf)
            expected_root = generators.expected_checksum(graph, edited_leaf=leaf, edited_root=True)

            out1 = base / "app1"
            run_build(self.kova, ws.root, out1, env)
            self.assertEqual(generators.verify_checksum(run_exe(out1, ws.root, env, strip=False), expected_orig, "cold"), expected_orig)

            # Leaf edit via reachability plan fastpath
            generators.edit_leaf_body(ws, leaf)
            run_build(self.kova, ws.root, out1, env)
            self.assertEqual(generators.verify_checksum(run_exe(out1, ws.root, env, strip=False), expected_edited, "leaf"), expected_edited)

            # Root interface edit invalidates cleanly
            generators.edit_root_interface(ws)
            run_build(self.kova, ws.root, out1, env)
            self.assertEqual(generators.verify_checksum(run_exe(out1, ws.root, env, strip=False), expected_root, "root"), expected_root)

            # Worktree2 cold hits Pre-DAG Tier A Final-Binary CAS restore
            wt2 = shutil.copytree(ws.root, base / "wt2", ignore=shutil.ignore_patterns(".kova-cache"))
            out2 = base / "app2"
            t2 = run_build(self.kova, wt2, out2, env)
            self.assertEqual(t2.get("noop_fastpath"), True)
            self.assertEqual(t2.get("noop_restored"), True)
            self.assertEqual(t2.get("cgu_misses"), 0)
            self.assertLess(t2.get("llvm_lower_us", 0), 50_000)
            self.assertEqual(t2.get("lld_link_us"), 0)
            self.assertEqual(sha256_file(out1), sha256_file(out2))
            self.assertEqual(generators.verify_checksum(run_exe(out2, wt2, env, strip=False), expected_root, "wt2"), expected_root)

    def test_verify_cache_env_and_graph_cache_invalidation_soundness(self) -> None:
        """Track N2 regression: KOVA_VERIFY_CACHE=1 verifies clean .o files and graph cache invalidates on new files/imports."""
        with tempfile.TemporaryDirectory(prefix="n2-gcache-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "a").mkdir(parents=True)
            (proj / "src" / "b").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "n2gc", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            a_path = proj / "src" / "a" / "a.kova"
            b_path = proj / "src" / "b" / "b.kova"
            a_path.write_text(
                "package n2gc.a\n"
                "pub fn val_a() -> i64 { return 11 }\n",
                encoding="utf-8",
            )
            b_path.write_text(
                "package n2gc.b\n"
                "pub fn val_b() -> i64 { return 22 }\n",
                encoding="utf-8",
            )
            main_path = proj / "src" / "main.kova"
            main_path.write_text(
                "package n2gc.app\n"
                "import a\n"
                "fn main() -> i64 { println(val_a()); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / ("app.exe" if sys.platform == "win32" else "app")
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "11")
            if sys.platform != "win32":
                gcache = list((cache / "m22-graph-cache").rglob("*.v1"))
                self.assertGreaterEqual(len(gcache), 1, "expected workspace graph cache snapshot")

            # 1. Under KOVA_VERIFY_CACHE=1, stat-only graph-cache & reach-plan shortcuts are bypassed so objects are verified/recomputed cleanly
            a_path.write_text(
                "package n2gc.a\n"
                "pub fn val_a() -> i64 { return 15 }\n",
                encoding="utf-8",
            )
            _, err_v = run_build_with_stderr(
                self.kova, proj, exe, dict(env, KOVA_CGU_TIMINGS="1", KOVA_VERIFY_CACHE="1")
            )
            if sys.platform != "win32":
                self.assertNotIn("[reach-plan] hit=1", err_v)
            self.assertEqual(run_exe(exe, proj, env), "15")

            # 2. Adding a new import in main.kova MUST invalidate graph cache & reach-plan cleanly
            main_path.write_text(
                "package n2gc.app\n"
                "import a\n"
                "import b\n"
                "fn main() -> i64 { println(val_a() + val_b()); return 0 }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "37")

            # 3. Adding a new sibling .kova file in package dir MUST invalidate dir stamp in graph cache
            (proj / "src" / "a" / "extra.kova").write_text(
                "package n2gc.a\n"
                "pub fn val_a_extra() -> i64 { return 5 }\n",
                encoding="utf-8",
            )
            main_path.write_text(
                "package n2gc.app\n"
                "import a\n"
                "import b\n"
                "fn main() -> i64 { println(val_a() + val_b() + val_a_extra()); return 0 }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "42")

    def test_graph_cache_green_generic_template_provider_soundness(self) -> None:
        """P0-1 regression: green upstream generic template provider must materialize for downstream template instantiation."""
        with tempfile.TemporaryDirectory(prefix="n2-tmpl-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "gen").mkdir(parents=True)
            (proj / "src" / "leaf").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "n2tmpl", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "gen" / "gen.kova").write_text(
                "package n2tmpl.gen\n"
                "pub fn pick_first[T](a: T, _b: T) -> T { return a }\n",
                encoding="utf-8",
            )
            leaf_path = proj / "src" / "leaf" / "leaf.kova"
            leaf_path.write_text(
                "package n2tmpl.leaf\n"
                "import gen\n"
                "pub fn run_leaf() -> i64 { return pick_first[i64](19, 99) }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package n2tmpl.app\n"
                "import leaf\n"
                "fn main() -> i64 { println(run_leaf()); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / ("app.exe" if sys.platform == "win32" else "app")
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "19")

            # Edit leaf body so `gen` stays green in cache while `leaf` re-instantiates `pick_first[i64]`
            # and also instantiates a new type specialization `pick_first[i32]`.
            leaf_path.write_text(
                "package n2tmpl.leaf\n"
                "import gen\n"
                "pub fn run_leaf() -> i64 {\n"
                "    let x: i32 = pick_first[i32](7, 0)\n"
                "    return pick_first[i64](35, 1) + builtin.to[i64](x)\n"
                "}\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "42")

    def test_graph_cache_corrupt_and_cyclic_recovers_cleanly(self) -> None:
        """P0-3 regression: corrupt or cyclic m22-graph-cache/*.v1 must fail closed without polluting QueryDb."""
        import struct

        def fnv64_bytes(buf: bytes) -> int:
            h = 0xcbf29ce484222325
            for b in buf:
                h ^= b
                h = (h * 0x100000001b3) & 0xffffffffffffffff
            return h

        with tempfile.TemporaryDirectory(prefix="n2-gccyc-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            (proj / "src" / "up").mkdir(parents=True)
            (proj / "src" / "leaf").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "n2cyc", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "up" / "up.kova").write_text(
                "package n2cyc.up\n"
                "pub fn base_v() -> i64 { return 30 }\n",
                encoding="utf-8",
            )
            leaf_path = proj / "src" / "leaf" / "leaf.kova"
            leaf_path.write_text(
                "package n2cyc.leaf\n"
                "import up\n"
                "pub fn calc() -> i64 { return base_v() + 5 }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package n2cyc.app\n"
                "import leaf\n"
                "fn main() -> i64 { println(calc()); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / ("app.exe" if sys.platform == "win32" else "app")
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "35")

            gfiles = list((cache / "m22-graph-cache").rglob("*.v1"))
            if sys.platform != "win32":
                self.assertGreaterEqual(len(gfiles), 1)
            # 1. Corrupt bytes -> fail closed & rebuild
            for gf in gfiles:
                raw = bytearray(gf.read_bytes())
                raw[len(raw) // 2] ^= 0x5A
                gf.write_bytes(raw)
            leaf_path.write_text(
                "package n2cyc.leaf\n"
                "import up\n"
                "pub fn calc() -> i64 { return base_v() + 10 }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "40")

            # 2. Rewrite valid-checksum graph cache to inject a self-cycle on `n2cyc.up` -> must fail closed before mutating QueryDb!
            gfiles = list((cache / "m22-graph-cache").rglob("*.v1"))
            for gf in gfiles:
                raw = gf.read_bytes()
                payload = bytearray(raw[:-8])
                # Patch the trailing pkgs section: locate `n2cyc.up` dep count = 0 and inject a self-dep `n2cyc.up`.
                marker = struct.pack("<I", len(b"n2cyc.up")) + b"n2cyc.up"
                pos = payload.rfind(marker)
                if pos >= 0:
                    # Skip pkg_name + file_indices
                    q = pos + len(marker)
                    fn_cnt = struct.unpack_from("<I", payload, q)[0]
                    q += 4 + 4 * fn_cnt
                    # Replace dep_count (0) with 1 and append marker (`n2cyc.up`)
                    dep_cnt = struct.unpack_from("<I", payload, q)[0]
                    if dep_cnt == 0:
                        patched = bytes(payload[:q]) + struct.pack("<I", 1) + marker + bytes(payload[q + 4:])
                        gf.write_bytes(patched + struct.pack("<Q", fnv64_bytes(patched)))
            leaf_path.write_text(
                "package n2cyc.leaf\n"
                "import up\n"
                "pub fn calc() -> i64 { return base_v() + 12 }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "42")


if __name__ == "__main__":
    unittest.main()
