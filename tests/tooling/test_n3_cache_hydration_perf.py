#!/usr/bin/env python3
"""Regression, soundness, and V2 KQX2 wiring tests for Track N3 cache hydration:
- KQEX v15 retirement (`KQEX_VERSION = 16`, `R07 kqex_v15 == 0`)
- Live V2 `stage1.v2.query.kqex2` + `stage1.v2.query.query_db` integration
- Compact KQX2-framed Workspace Hydration Index (`kq_index.v2`) + single-pass epoch BFS
- Parallel `native_workers()` `.exports` decode + header-only hydration
- Fail-closed soundness on corrupt `.exports`, missing `.bpir`/`.exports`, corrupt `kq_index.v2`,
  `root_interface_edit` invalidation, and effect-changing body edits
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
B10_DIR = REPO_ROOT / "benchmarks" / "b10_monorepo_incremental"
sys.path.insert(0, str(B10_DIR))
import generators  # type: ignore  # noqa: E402


def find_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    candidates = [Path(env_bin)] if env_bin else [
        REPO_ROOT / "build" / ("kova" + EXE_SUFFIX),
        REPO_ROOT / "build" / "Release" / ("kova" + EXE_SUFFIX),
        REPO_ROOT / "build" / "Debug" / ("kova" + EXE_SUFFIX),
    ]
    for cand in candidates:
        if cand.is_file() and (os.name == "nt" or os.access(cand, os.X_OK)):
            return cand.resolve()
    raise FileNotFoundError(f"kova binary not found (tried {candidates})")


def parse_timings(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "total_wall_us" in data:
            return data
    raise AssertionError(f"no JSON timings record in stdout:\n{stdout}")


def run_build(kova: Path, src: Path, out: Path, env: dict[str, str], extra: list[str] | None = None) -> tuple[dict, str]:
    cmd = [str(kova), "build", str(src), "-o", str(out), "--timings", "--format=json", *(extra or [])]
    res = subprocess.run(
        cmd,
        cwd=src if src.is_dir() else src.parent,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        raise AssertionError(
            f"command failed ({res.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{res.stdout[-2000:]}\nstderr:\n{res.stderr[-2000:]}"
        )
    return parse_timings(res.stdout), res.stderr


def run_exe(exe: Path, cwd: Path, env: dict[str, str], *, strip: bool = True) -> str:
    res = subprocess.run(
        [str(exe)],
        cwd=cwd if cwd.is_dir() else cwd.parent,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        raise AssertionError(f"{exe} exited {res.returncode}\n{res.stderr}")
    return res.stdout.strip() if strip else res.stdout


class TestN3CacheHydrationStructure(unittest.TestCase):
    def test_v2_wiring_and_kqex_v15_retired(self) -> None:
        qcache = (REPO_ROOT / "compiler" / "kova_query_cache.kova").read_text(encoding="utf-8")
        qfacade = (REPO_ROOT / "compiler" / "kova_query.kova").read_text(encoding="utf-8")
        self.assertIn("pub const KQEX_VERSION: u16 = 16", qcache)
        self.assertNotIn("KQEX_VERSION: u16 = 15", qcache)
        self.assertIn("import stage1.v2.query.kqex2.{", qcache)
        self.assertIn("import stage1.v2.query.query_db.{", qcache)
        self.assertIn("import stage1.v2.query.kqex2.{", qfacade)
        self.assertIn("import stage1.v2.query.query_db.{", qfacade)
        self.assertIn("kq_index.v2", qcache)
        self.assertIn("fn kqc_collect_upstream_epoch(", qcache)
        self.assertIn("fn cache_hydrate_worker_loop(", qcache)
        self.assertIn(
            "pub fn hydrate_db_from_cache_ex(cache_dir: String, db: QueryDb, topo_order: DomainVec[u32],\n"
            "                                lazy_bpir: bool) -> Result[i64, String]",
            qcache,
        )


class TestN3CacheHydrationEndToEnd(unittest.TestCase):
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

    def _make_three_pkg_proj(self, proj: Path) -> tuple[Path, Path, Path]:
        (proj / "src" / "root").mkdir(parents=True)
        (proj / "src" / "mid").mkdir(parents=True)
        (proj / "src" / "leaf").mkdir(parents=True)
        (proj / "mod.kova").write_text(
            'Mod { name: "n3proj", version: "0.1.0", paths: ["src"] }\n',
            encoding="utf-8",
        )
        root_p = proj / "src" / "root" / "root.kova"
        mid_p = proj / "src" / "mid" / "mid.kova"
        leaf_p = proj / "src" / "leaf" / "leaf.kova"
        root_p.write_text(
            "package n3proj.root\n"
            "pub struct Pair { pub a: i64, pub b: i64 }\n"
            "pub fn make_pair(x: i64) -> Pair { return Pair { a: x + 1, b: x * 2 } }\n",
            encoding="utf-8",
        )
        mid_p.write_text(
            "package n3proj.mid\n"
            "import root\n"
            "pub fn mid_sum(x: i64) -> i64 { let p = make_pair(x); return p.a + p.b }\n",
            encoding="utf-8",
        )
        leaf_p.write_text(
            "package n3proj.leaf\n"
            "import mid\n"
            "fn bias() -> i64 { return 3 }\n"
            "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
            encoding="utf-8",
        )
        (proj / "src" / "main.kova").write_text(
            "package n3proj.app\n"
            "import leaf\n"
            "fn main() -> i64 { println(leaf_val(10)); return 0 }\n",
            encoding="utf-8",
        )
        return root_p, mid_p, leaf_p

    def test_kq_index_v2_created_and_fail_closed_corruption_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="n3-corrupt-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            _root_p, _mid_p, leaf_p = self._make_three_pkg_proj(proj)
            exe = base / ("app" + EXE_SUFFIX)

            # 1. Cold build populates kq_index.v2 with KQX2-framed records.
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "34")
            idx_files = list(cache.rglob("kq_index.v2"))
            self.assertGreaterEqual(len(idx_files), 1, "expected kq_index.v2 in qdb cache dir")
            self.assertTrue(idx_files[0].read_bytes().startswith(b"KQX2"))

            # 2. Leaf edit hydrates from kq_index.v2 cleanly.
            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { return 7 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            _, err_h = run_build(self.kova, proj, exe, dict(env, KOVA_HYDRATE_TIMINGS="1"))
            self.assertIn("[n3-hydrate]", err_h)
            self.assertEqual(run_exe(exe, proj, env), "38")

            # 3. Corrupt an upstream `.exports` file while kq_index.v2 still lists it ->
            #    must fail closed, cascade-invalidate, recompute cleanly, and produce exact output!
            root_exps = list(cache.rglob("n3proj_root-*.exports"))
            self.assertGreaterEqual(len(root_exps), 1)
            for p in root_exps:
                p.write_bytes(b"CORRUPT_EXPORTS_PAYLOAD_DATA")
            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { return 11 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "42")

            # 4. Delete an upstream `.exports` file while kq_index.v2 still lists it ->
            #    directory snapshot detects absence immediately and rebuilds cleanly.
            for p in cache.rglob("n3proj_mid-*.exports"):
                p.unlink()
            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { return 13 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "44")

            # 5. Corrupt kq_index.v2 -> graceful fallback to `.exports` sidecars.
            for idx_p in cache.rglob("kq_index.v2"):
                idx_p.write_bytes(b"GARBAGE_INDEX_CORRUPT_BYTES")
            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { return 17 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "48")

    def test_effect_changing_body_edit_soundness(self) -> None:
        """Body edit that changes inferred effects (adding IO println) without changing decls must stay sound."""
        with tempfile.TemporaryDirectory(prefix="n3-effect-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            _root_p, _mid_p, leaf_p = self._make_three_pkg_proj(proj)
            exe = base / ("app" + EXE_SUFFIX)

            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "34")

            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { println(\"effect-io\"); return 19 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "effect-io\n50")

    def test_b10_20pkg_cold_leaf_root_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="n3-b10-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            graph = generators.package_graph(20)
            leaf = generators.leaf_packages(graph)[-1]
            ws = generators.write_workspace("keel", base / "wt1", graph)
            expected_orig = generators.expected_checksum(graph)
            expected_leaf = generators.expected_checksum(graph, edited_leaf=leaf)
            expected_root = generators.expected_checksum(graph, edited_leaf=leaf, edited_root=True)

            out = base / ("app" + EXE_SUFFIX)
            run_build(self.kova, ws.root, out, env)
            self.assertEqual(generators.verify_checksum(run_exe(out, ws.root, env, strip=False), expected_orig, "cold"), expected_orig)

            generators.edit_leaf_body(ws, leaf)
            run_build(self.kova, ws.root, out, env)
            self.assertEqual(generators.verify_checksum(run_exe(out, ws.root, env, strip=False), expected_leaf, "leaf"), expected_leaf)

            generators.edit_root_interface(ws)
            run_build(self.kova, ws.root, out, env)
            self.assertEqual(generators.verify_checksum(run_exe(out, ws.root, env, strip=False), expected_root, "root"), expected_root)

    def test_diamond_corruption_cascade_under_lazy_bpir(self) -> None:
        """Corrupting one upstream branch in a diamond under lazy_bpir must cascade cleanly and decode sibling full exports."""
        with tempfile.TemporaryDirectory(prefix="n3-diamond-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            for d in ("root_good", "root_bad", "mid", "leaf"):
                (proj / "src" / d).mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "dia", version: "0.1.0", paths: ["src"] }\n',
                encoding="utf-8",
            )
            (proj / "src" / "root_good" / "root_good.kova").write_text(
                "package dia.root_good\n"
                "pub struct Good { pub x: i64, pub y: i64 }\n"
                "pub fn make_good(v: i64) -> Good { return Good { x: v + 10, y: v * 3 } }\n",
                encoding="utf-8",
            )
            (proj / "src" / "root_bad" / "root_bad.kova").write_text(
                "package dia.root_bad\n"
                "pub fn bad_bias(v: i64) -> i64 { return v + 5 }\n",
                encoding="utf-8",
            )
            (proj / "src" / "mid" / "mid.kova").write_text(
                "package dia.mid\n"
                "import root_good\n"
                "import root_bad\n"
                "pub fn join_val(v: i64) -> i64 { let g = make_good(v); return g.x + g.y + bad_bias(v) }\n",
                encoding="utf-8",
            )
            leaf_p = proj / "src" / "leaf" / "leaf.kova"
            leaf_p.write_text(
                "package dia.leaf\n"
                "import mid\n"
                "pub fn leaf_out(v: i64) -> i64 { return join_val(v) + 1 }\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package dia.app\n"
                "import leaf\n"
                "fn main() -> i64 { println(leaf_out(4)); return 0 }\n",
                encoding="utf-8",
            )
            exe = base / ("dia" + EXE_SUFFIX)
            run_build(self.kova, proj, exe, env)
            # make_good(4) -> (14, 12) => 26; bad_bias(4) -> 9; join=35; leaf=36
            self.assertEqual(run_exe(exe, proj, env), "36")

            # Corrupt `root_bad`'s `.exports` while `root_good` remains valid and `leaf` is edited.
            bad_exps = list(cache.rglob("dia_root_bad-*.exports"))
            self.assertGreaterEqual(len(bad_exps), 1)
            for p in bad_exps:
                p.write_bytes(b"CORRUPT_DIAMOND_BRANCH")
            leaf_p.write_text(
                "package dia.leaf\n"
                "import mid\n"
                "pub fn leaf_out(v: i64) -> i64 { return join_val(v) + 100 }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "135")

    def test_build_and_test_share_kq_index_v2_without_collision(self) -> None:
        """`kova build` and `kova test` sharing the same cache dir must not collide or false-miss in kq_index.v2."""
        with tempfile.TemporaryDirectory(prefix="n3-test-share-") as td:
            base = Path(td)
            cache = base / "cache"
            env = self._base_env(cache)
            proj = base / "proj"
            _root_p, _mid_p, leaf_p = self._make_three_pkg_proj(proj)
            (proj / "src" / "leaf" / "leaf_test.kova").write_text(
                "package n3proj.leaf\n"
                "test \"leaf sum\" { assert(leaf_val(10) == 34) }\n",
                encoding="utf-8",
            )
            exe = base / ("app" + EXE_SUFFIX)
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "34")

            # Run `kova test` against the same cache dir — non-test deps hit kq_index.v2 cleanly.
            res = subprocess.run(
                [str(self.kova), "test", str(proj)],
                cwd=str(proj),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            self.assertEqual(res.returncode, 0, f"kova test failed:\n{res.stdout}\n{res.stderr}")

            # Edit leaf and rebuild normal binary — must still produce updated output without test-stem collision.
            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { return 9 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "40")

    def test_durable_fsync_mode_roundtrip(self) -> None:
        """KEEL_CAS_DURABLE_FSYNC=1 must flush via fsync atomic path and re-hydrate cleanly."""
        with tempfile.TemporaryDirectory(prefix="n3-fsync-") as td:
            base = Path(td)
            cache = base / "cache"
            env = dict(self._base_env(cache), KEEL_CAS_DURABLE_FSYNC="1")
            proj = base / "proj"
            _root_p, _mid_p, leaf_p = self._make_three_pkg_proj(proj)
            exe = base / ("app" + EXE_SUFFIX)

            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "34")

            leaf_p.write_text(
                "package n3proj.leaf\n"
                "import mid\n"
                "fn bias() -> i64 { return 21 }\n"
                "pub fn leaf_val(x: i64) -> i64 { return mid_sum(x) + bias() }\n",
                encoding="utf-8",
            )
            run_build(self.kova, proj, exe, env)
            self.assertEqual(run_exe(exe, proj, env), "52")

    def test_v2_kqex2_and_query_db_v2_bridge_live(self) -> None:
        """Compile and run a harness calling cache_encode_pkg_kqex2_index, cache_open_pkg_kqex2_view, and cache_v2_record_hydrated_stamps."""
        harness = r'''
import stage1.kova_hir_pool.{PkgExports, ExportedType, ExportedFunc}
import stage1.kova_query_cache.{
    KQEX_VERSION,
    cache_encode_pkg_kqex2_index,
    cache_open_pkg_kqex2_view,
    cache_v2_record_hydrated_stamps,
}
import stage1.kova_query_model.{QueryDb}
import stage1.storage.vec.{DomainVec}
import stage1.v2.query.kqex2.{KQX_NS_DECL, SourceAuthority}

fn main() -> i64 {
    if KQEX_VERSION != 16 {
        println("FAIL: expected KQEX_VERSION=16")
        return 1
    }
    let mut exp = PkgExports.new("demo.v2pkg")
    defer exp.destroy()
    exp.types.push(ExportedType {
        pkg_name: "demo.v2pkg", name: "Widget", kind: 0, cbpir_flags: 0,
        align: 8, sema_flags: 1, type_param_count: 0,
        field_start: 0, field_len: 0, variant_start: 0, variant_len: 0,
        checked_head_start: 0, checked_head_len: 0,
    })
    exp.funcs.push(ExportedFunc {
        pkg_name: "demo.v2pkg", name: "make_widget", owner_type: "",
        param_start: 0, param_len: 0, ret_key: "i64",
        cbpir_flags: 0, effect_flags: 0, effects_of_mask: 0, type_param_count: 0,
        bound_start: 0, bound_len: 0, template_off: 0, template_len: 0,
    })
    exp.exports_digest = exp.compute_digest()

    let blob = cache_encode_pkg_kqex2_index(exp, 0x1111, 0x2222, 0x3333) catch err {
        println("FAIL encode: " + err)
        return 2
    }
    defer blob.drop()

    let mut view = cache_open_pkg_kqex2_view(blob, 7) catch err {
        println("FAIL open: " + err)
        return 3
    }
    match view.authority {
        SourceAuthority.Untrusted => {},
        _ => {
            println("FAIL: authority must be Untrusted")
            return 4
        },
    }
    let ns: [1]u8 = [KQX_NS_DECL]
    let rng = match view.lookup_name(ns[..], "Widget".as_bytes()) {
        Ok(r) => r,
        Err(_) => {
            println("FAIL: Widget lookup returned Err")
            return 5
        },
    }
    if rng.count != 1 {
        println("FAIL: expected Widget lookup hit")
        return 5
    }
    let rng_fn = match view.lookup_name(ns[..], "make_widget".as_bytes()) {
        Ok(r) => r,
        Err(_) => {
            println("FAIL: make_widget lookup returned Err")
            return 6
        },
    }
    if rng_fn.count != 1 {
        println("FAIL: expected make_widget lookup hit")
        return 6
    }

    // Corrupt a byte inside the blob and verify fail-closed rejection
    let _ = blob.set(16, (blob.at(16) ?? 0) ^ 0xff)
    match cache_open_pkg_kqex2_view(blob, 7) {
        Ok(_) => {
            println("FAIL: corrupt kqex2 blob was accepted")
            return 7
        },
        Err(_) => {},
    }

    let db = QueryDb.new()
    defer db.destroy()
    let pids = DomainVec[u32].new()
    defer pids.drop()
    let qv2_count = cache_v2_record_hydrated_stamps(db, pids)
    if qv2_count != 0 {
        println("FAIL: expected 0 nodes")
        return 8
    }
    println("n3_v2_bridge_ok")
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="n3-v2-bridge-") as td:
            base = Path(td)
            src = base / "bridge_test.kova"
            out = base / ("bridge_test" + EXE_SUFFIX)
            src.write_text(harness, encoding="utf-8")
            env = dict(os.environ)
            env["KOVA_NO_CACHE"] = "1"
            res = subprocess.run(
                [str(self.kova), "build", str(src), "-o", str(out)],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            self.assertEqual(res.returncode, 0, f"bridge build failed:\n{res.stdout}\n{res.stderr}")
            run = subprocess.run(
                [str(out)],
                cwd=str(base),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(run.returncode, 0, f"bridge run failed:\n{run.stdout}\n{run.stderr}")
            self.assertIn("n3_v2_bridge_ok", run.stdout)


if __name__ == "__main__":
    unittest.main()
