"""Source-contract and CLI regression tests for 0.5.2 Audit Lane 2 (F-S4, F-S7, A1, A2, A3)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ.get("KOVA_BIN", "/tmp/bld-052-query-cache/kova"))


def _fn_body(src: str, header: str, limit: int = 8000) -> str:
    idx = src.index(header)
    return src[idx : idx + limit]


class AuditQueryCacheContractsTest(unittest.TestCase):
    def test_fs4_noop_manifest_policy_and_identity_contracts(self) -> None:
        qbuild = (REPO_ROOT / "compiler/kova_query_build.kova").read_text(encoding="utf-8")
        qmodel = (REPO_ROOT / "compiler/kova_query_model.kova").read_text(encoding="utf-8")
        self.assertIn("pub fn query_semantic_policy_fingerprint(", qmodel)
        self.assertIn("pub fn query_stat_format_identity(", qmodel)
        noop_key = _fn_body(qbuild, "fn qbuild_noop_manifest_key(")
        self.assertIn("KOVA_ASPECT_MODE", noop_key)
        self.assertIn("query_semantic_policy_fingerprint(", noop_key)
        self.assertIn("query_stat_format_identity(exe_st)", noop_key)
        self.assertIn("query_stat_format_identity(bundle_st)", noop_key)
        try_noop = _fn_body(qbuild, "fn qbuild_try_noop_fastpath(")
        self.assertIn("QBUILD_NOOP_ID_MAGIC", try_noop)
        self.assertIn("query_stat_same_identity(out_st, stored_out_st)", try_noop)
        self.assertIn("query_stat_same_identity(fst, stored_fst)", try_noop)
        self.assertIn("if !id_ok || fst.mtime_ns >= racy_cutoff", try_noop)

    def test_fs7_daemon_active_reachability_contracts(self) -> None:
        daemon = (REPO_ROOT / "compiler/driver_daemon_query.kova").read_text(encoding="utf-8")
        dag = (REPO_ROOT / "compiler/kova_query_dag.kova").read_text(encoding="utf-8")
        self.assertIn("fn daemon_query_detect_cycle_active(", daemon)
        self.assertIn("exec_opts.has_active_filter = true", daemon)
        self.assertIn("exec_opts.active_roots = active_roots", daemon)
        self.assertIn("fn dag_compute_active_mask(", dag)
        self.assertIn("if !active_mask.index_get(i)", dag)

    def test_a1_a2_a3_contracts(self) -> None:
        dag = (REPO_ROOT / "compiler/kova_query_dag.kova").read_text(encoding="utf-8")
        qmodel = (REPO_ROOT / "compiler/kova_query_model.kova").read_text(encoding="utf-8")
        daemon = (REPO_ROOT / "compiler/driver_daemon_query.kova").read_text(encoding="utf-8")
        # A1: direct-dep green fast path + indexed fallback, no nested linear scan.
        self.assertIn("fn dag_pkg_is_green_direct_fast(", dag)
        self.assertIn("fn dag_collect_upstream_epoch(", dag)
        self.assertNotIn("query_upstream_packages(db, rec.pkg_id)", dag)
        # A2: owner-qualified scanner + O(B) map diff.
        self.assertIn("pub fn query_scan_qualified_body_hashes_into(", qmodel)
        self.assertNotIn("fn query_body_hash_at(", qmodel)
        self.assertIn("query_scan_qualified_body_hashes_into(ft.content, ft.path, qualified_bodies)", dag)
        # A3: lazy Option[TypedHir] + bounded worker arenas tracked in retirement check.
        self.assertIn("new_hir: Option[TypedHir]", dag)
        self.assertIn("new_hir: None,", dag)
        self.assertNotIn("new_hir: TypedHir.new(\"\")", dag)
        self.assertIn("ArenaMgr.try_create(worker_budget)", daemon)
        self.assertNotIn("ArenaMgr.try_unbounded()", daemon)
        self.assertIn("daemon_worker_arenas_used(ws.state)", daemon)
        self.assertIn(r'\"worker_arena_bytes_used\"', daemon)

    @unittest.skipUnless(KOVA.is_file(), "built kova binary unavailable")
    def test_fs4_cli_noop_cache_invalidates_on_aspect_and_preserved_mtime_edit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-fs4-cli-", dir="/tmp") as tmp:
            root = Path(tmp)
            src = root / "main.kova"
            out = root / "app"
            cache = root / "cache"
            code_v1 = "package main\nfn main() -> i64 { return 11 }\n"
            code_v2 = "package main\nfn main() -> i64 { return 22 }\n"
            self.assertEqual(len(code_v1), len(code_v2))
            src.write_text(code_v1, encoding="utf-8")

            env_base = dict(
                os.environ,
                KOVA_CACHE_DIR=str(cache),
                KOVA_STD_DIR=str(REPO_ROOT / "std"),
                KOVA_SOURCE_ROOT=str(REPO_ROOT),
            )
            env_base.pop("KOVA_ASPECT_MODE", None)

            r1 = subprocess.run(
                [str(KOVA), "build", str(src), "--opt=0", "-o", str(out)],
                cwd=root, env=env_base, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            run1 = subprocess.run([str(out)], timeout=30)
            self.assertEqual(run1.returncode, 11)

            # Equal-size in-place edit preserving original mtime (ctime still advances on POSIX).
            orig_st = src.stat()
            with open(src, "r+b") as fh:
                fh.seek(0)
                fh.write(code_v2.encode("utf-8"))
                fh.flush()
            os.utime(src, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            r2 = subprocess.run(
                [str(KOVA), "build", str(src), "--opt=0", "-o", str(out)],
                cwd=root, env=env_base, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            run2 = subprocess.run([str(out)], timeout=30)
            self.assertEqual(run2.returncode, 22, "preserved-mtime equal-size edit bypassed no-op cache")

            # Aspect-mode change must miss no-op fastpath.
            env_aspect = dict(env_base, KOVA_ASPECT_MODE="strict")
            r3 = subprocess.run(
                [str(KOVA), "build", str(src), "--opt=0", "-o", str(out), "--timings", "--format=json"],
                cwd=root, env=env_aspect, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
            self.assertIn('"noop_fastpath":false', r3.stdout)


if __name__ == "__main__":
    unittest.main()
