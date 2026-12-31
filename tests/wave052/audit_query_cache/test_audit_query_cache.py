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
        self.assertIn("if rem_after_fcnt < 40 || file_cnt < 0 || file_cnt > (rem_after_fcnt - 40) / 60 { return None }", try_noop)
        link_match = _fn_body(qbuild, "fn qbuild_link_matches_cached(")
        self.assertIn('link_fp + "|idv1|" + query_stat_format_identity(out_st)', link_match)
        self.assertIn("query_stat_has_trusted_identity(out_st)", link_match)
        reg = _fn_body(qbuild, "fn qbuild_register_file_from_disk(")
        self.assertIn("query_stat_same_identity(st, st_after)", reg)
        self.assertIn("str_len(raw) == st_after.size", reg)
        self.assertIn("entry.has_identity = true", reg)
        self.assertIn("fn qbuild_atomic_install_output(", qbuild)
        self.assertIn("fn qbuild_output_lock_acquire(out_abs: String) -> Result[QbuildOutputLock, String]", qbuild)
        self.assertIn('keel_rt_host_realpath("/tmp")', qbuild)
        self.assertIn('keel_rt_host_realpath("C:\\\\ProgramData")', qbuild)
        self.assertIn('"kova-pub-locks"', qbuild)
        self.assertIn("fn qbuild_try_noop_fastpath_locked(", qbuild)
        self.assertNotIn('".kova-pub-"', qbuild)
        self.assertIn("Some(verified_out_st)", qbuild)
        self.assertIn("lil_write_release_sidecar_for(tmp_out, output)", qbuild)
        self.assertNotIn("lil_write_release_sidecar(output)", qbuild)
        self.assertIn("fn qbuild_install_staged_sidecar(", qbuild)
        self.assertIn("-> Result[void, String]", qbuild)
        lll = (REPO_ROOT / "compiler/llvm_lower_link.kova").read_text(encoding="utf-8")
        self.assertIn("pub fn lil_write_release_sidecar_for(", lll)
        self.assertIn("pub fn lil_release_sidecar_commands_for(", lll)

    def test_fs7_daemon_active_reachability_contracts(self) -> None:
        daemon = (REPO_ROOT / "compiler/driver_daemon_query.kova").read_text(encoding="utf-8")
        dag = (REPO_ROOT / "compiler/kova_query_dag.kova").read_text(encoding="utf-8")
        self.assertIn("fn daemon_query_detect_cycle_active(", daemon)
        self.assertIn("daemon_query_compute_reachable_records(proposed, proposed_roots)", daemon)
        self.assertIn("scan_validate_header_graph(files_to_check, active_proposed, active_names)", daemon)
        self.assertIn("total_pkgs: discovered.len()", daemon)
        self.assertIn("exec_opts.has_active_filter = true", daemon)
        self.assertIn("exec_opts.active_roots = active_roots", daemon)
        self.assertIn("fn dag_compute_active_mask(", dag)
        self.assertIn("if !active_mask.index_get(i)", dag)

    def test_a1_a2_a3_contracts(self) -> None:
        dag = (REPO_ROOT / "compiler/kova_query_dag.kova").read_text(encoding="utf-8")
        qmodel = (REPO_ROOT / "compiler/kova_query_model.kova").read_text(encoding="utf-8")
        daemon = (REPO_ROOT / "compiler/driver_daemon_query.kova").read_text(encoding="utf-8")
        # A1: direct-dep green fast path with generation check + indexed fallback, no nested linear scan.
        self.assertIn("fn dag_pkg_is_green_direct_fast(", dag)
        self.assertIn("d_in.prev_exports_revision > inp.prev_verified_at || d_in.prev_verified_at > inp.prev_verified_at", dag)
        self.assertIn("fn dag_collect_upstream_epoch(", dag)
        self.assertNotIn("query_upstream_packages(db, rec.pkg_id)", dag)
        # A2: owner-qualified scanner + O(B) map diff + cold-CLI body_only_candidate telemetry.
        self.assertIn("pub fn query_scan_qualified_body_hashes_into(", qmodel)
        self.assertNotIn("fn query_body_hash_at(", qmodel)
        self.assertIn("query_scan_qualified_body_hashes_into(ft.content, ft.path, qualified_bodies)", dag)
        self.assertIn("let body_only_with_exports = inp.had_prev_exports &&", dag)
        self.assertIn("cache_identity_upstreams_match(", dag)
        # A3: lazy Option[TypedHir] + bounded worker arenas with per-slot headroom tracking.
        self.assertIn("new_hir: Option[TypedHir]", dag)
        self.assertIn("new_hir: None,", dag)
        self.assertNotIn("new_hir: TypedHir.new(\"\")", dag)
        self.assertIn("ArenaMgr.try_create(worker_budget)", daemon)
        self.assertNotIn("ArenaMgr.try_unbounded()", daemon)
        self.assertIn("const DAEMON_WORKER_MIN_SLOT_BYTES: i64 = 2147483648", daemon)
        self.assertIn("const DAEMON_WORKER_MIN_HEADROOM_BYTES: i64 = 536870912", daemon)
        self.assertIn("fn daemon_worker_slot_needs_retire(", daemon)
        self.assertIn("daemon_worker_arenas_any_low_headroom(ws.state)", daemon)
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

            # Confirm second identical build actually writes and hits the no-op manifest (with post-rename ctime).
            r1b = subprocess.run(
                [str(KOVA), "build", str(src), "--opt=0", "-o", str(out), "--timings", "--format=json"],
                cwd=root, env=env_base, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(r1b.returncode, 0, r1b.stdout + r1b.stderr)
            self.assertIn('"noop_fastpath":true', r1b.stdout)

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

            # Secondary link cache: equal-size preserved-mtime tampering of the output binary
            # must fail BOTH primary no-op manifest AND secondary link cache and actually relink!
            out_st = out.stat()
            orig_out_bytes = out.read_bytes()
            tampered = bytearray(orig_out_bytes)
            tampered[0] = (tampered[0] ^ 0xFF) & 0xFF
            with open(out, "r+b") as fh:
                fh.seek(0)
                fh.write(tampered)
                fh.flush()
            os.utime(out, ns=(out_st.st_atime_ns, out_st.st_mtime_ns))
            r4 = subprocess.run(
                [str(KOVA), "build", str(src), "--opt=0", "-o", str(out)],
                cwd=root, env=env_aspect, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
            run4 = subprocess.run([str(out)], timeout=30)
            self.assertEqual(run4.returncode, 22, "tampered output binary bypassed secondary link cache")

            # Malformed no-op manifest with REAL output size/mtime (so execution reaches
            # the `file_cnt` allocation-bound guard at line 2750+) and huge file_count must
            # fail closed (cache miss, zero trap).
            noop_dir = cache / "m22-noop"
            self.assertTrue(noop_dir.is_dir(), "expected m22-noop cache dir to exist")
            mfs = list(noop_dir.glob("*.mf"))
            self.assertGreater(len(mfs), 0, "expected at least one .mf manifest")
            real_out_st = out.stat()
            for mf in mfs:
                buf = bytearray(64)
                buf[0:4] = (0x464E514B).to_bytes(4, "little")  # KQNF
                buf[4:8] = (3).to_bytes(4, "little")           # version
                buf[8:16] = real_out_st.st_size.to_bytes(8, "little")
                buf[16:24] = real_out_st.st_mtime_ns.to_bytes(8, "little")
                buf[40:44] = (0).to_bytes(4, "little")         # dir_cnt
                buf[44:48] = (0x7FFFFFFF).to_bytes(4, "little")  # bogus file_cnt
                # Compute matching FNV prefix checksum
                h = 0xCBF29CE484222325
                prime = 0x00000100000001B3
                mask = (1 << 64) - 1
                payload = bytes(buf[:56])
                for i in range(8):
                    h = ((h ^ ((len(payload) >> (i * 8)) & 0xFF)) * prime) & mask
                for b in payload:
                    h = ((h ^ b) * prime) & mask
                buf[56:64] = h.to_bytes(8, "little")
                mf.write_bytes(bytes(buf))
            r5 = subprocess.run(
                [str(KOVA), "build", str(src), "--opt=0", "-o", str(out), "--timings", "--format=json"],
                cwd=root, env=env_aspect, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(r5.returncode, 0, r5.stdout + r5.stderr)
            self.assertIn('"noop_fastpath":false', r5.stdout)

    @unittest.skipUnless(KOVA.is_file(), "built kova binary unavailable")
    def test_a2_two_pkg_cold_cli_body_edit_respects_upstream_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-a2-2pkg-", dir="/tmp") as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (root / "mod.kova").write_text('Mod { name: "a2_2pkg", paths: ["src"] }\n', encoding="utf-8")
            dep = src / "dep.kova"
            main = src / "main.kova"
            out = root / "app"
            cache = root / "cache"
            dep.write_text("package dep\npub fn dep_val() -> i64 { return 10 }\n", encoding="utf-8")
            main.write_text(
                "package main\nimport dep\n"
                "fn changed(x: i64) -> i64 { return x + 1 }\n"
                "fn main() -> i64 { return dep_val() + changed(0) }\n",
                encoding="utf-8",
            )
            env = dict(
                os.environ,
                KEEL_FRONTEND_CACHE="1",
                KEEL_CGU_CACHE="1",
                KEEL_NOOP_FASTPATH="0",
                KOVA_CACHE_DIR=str(cache),
                KOVA_STD_DIR=str(REPO_ROOT / "std"),
                KOVA_SOURCE_ROOT=str(REPO_ROOT),
                KOVA_BACKEND_RSP="/tmp/kova-052-fresh/keel_backend_libs.rsp",
                KOVA_RT_LIB="/tmp/kova-052-fresh/libkova_rt.a",
            )
            import json
            b1 = subprocess.run(
                [str(KOVA), "build", str(main), "--opt=0", "-o", str(out), "--timings", "--format=json"],
                cwd=root, env=env, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(b1.returncode, 0, b1.stdout + b1.stderr)

            # Edit only one function body in `main` while `dep` stays unchanged -> rechecked_fns == 1.
            main.write_text(
                "package main\nimport dep\n"
                "fn changed(x: i64) -> i64 { return x + 2 }\n"
                "fn main() -> i64 { return dep_val() + changed(0) }\n",
                encoding="utf-8",
            )
            b2 = subprocess.run(
                [str(KOVA), "build", str(main), "--opt=0", "-o", str(out), "--timings", "--format=json"],
                cwd=root, env=env, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(b2.returncode, 0, b2.stdout + b2.stderr)
            rep2 = json.loads(b2.stdout.splitlines()[-1])
            self.assertEqual(rep2.get("rechecked_fns"), 1, b2.stdout + b2.stderr)

            # Now edit `dep`'s exported signature AND one body in `main` -> must NOT report selective body-only (0).
            dep.write_text(
                "package dep\npub fn dep_val() -> i64 { return 10 }\npub fn dep_extra() -> i64 { return 20 }\n",
                encoding="utf-8",
            )
            main.write_text(
                "package main\nimport dep\n"
                "fn changed(x: i64) -> i64 { return x + 3 }\n"
                "fn main() -> i64 { return dep_val() + changed(0) }\n",
                encoding="utf-8",
            )
            b3 = subprocess.run(
                [str(KOVA), "build", str(main), "--opt=0", "-o", str(out), "--timings", "--format=json"],
                cwd=root, env=env, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(b3.returncode, 0, b3.stdout + b3.stderr)
            rep3 = json.loads(b3.stdout.splitlines()[-1])
            self.assertEqual(rep3.get("rechecked_fns"), 0, b3.stdout + b3.stderr)

    @unittest.skipUnless(KOVA.is_file(), "built kova binary unavailable")
    def test_fs7_active_cycle_reports_two_pkgs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-fs7-cyc-", dir="/tmp") as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (root / "mod.kova").write_text('Mod { name: "fs7_cyc", paths: ["src"] }\n', encoding="utf-8")
            (src / "a.kova").write_text("package a\nimport b\npub fn fa() -> i64 { return fb() }\n", encoding="utf-8")
            (src / "b.kova").write_text("package b\nimport a\npub fn fb() -> i64 { return fa() }\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
            env.update(
                KOVA_SOURCE_ROOT=str(REPO_ROOT),
                KEEL_SOURCE_ROOT=str(REPO_ROOT),
                KEEL_INSTALLED_ROOT=str(REPO_ROOT),
                KOVA_STD_DIR=str(REPO_ROOT / "std"),
                KOVA_QUERY_CHECK="1",
                KOVA_BACKEND_RSP="/tmp/kova-052-fresh/keel_backend_libs.rsp",
                KOVA_RT_LIB="/tmp/kova-052-fresh/libkova_rt.a",
            )
            r = subprocess.run(
                [str(KOVA), "check", str(src / "a.kova"), "--json"],
                cwd=root, env=env, text=True, capture_output=True, timeout=30,
            )
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("E0152", r.stdout + r.stderr)
            import json
            data = json.loads(r.stdout)
            self.assertEqual(data["total_pkgs"], 2, r.stdout)


if __name__ == "__main__":
    unittest.main()
