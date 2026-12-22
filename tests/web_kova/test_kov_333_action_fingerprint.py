#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Acceptance tests for KOV-333 action input fingerprint & cross-worktree path contract."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "build_fingerprint"))

from kova_action_fingerprint import (  # noqa: E402
    ActionFingerprintError,
    SharedBuildCasActionCache,
    capture_consistent_file_snapshot,
    compute_action_key,
    compute_query_identity,
    explain_miss,
    record_module_search_with_negatives,
    remap_anchored_to_worktree,
)


def _make_base_envelope(roots: dict[str, pathlib.Path], src_file: pathlib.Path, embed_file: pathlib.Path, search_dirs: list[pathlib.Path]) -> dict:
    mod_snap, negatives = record_module_search_with_negatives("util/helper.kova", search_dirs, roots)
    src_snap = capture_consistent_file_snapshot(src_file, roots)
    emb_snap = capture_consistent_file_snapshot(embed_file, roots)
    return {
        "compiler_toolchain_digest": "kova-stage2-sha256:88aa11",
        "target_abi_cpu": "wasm32-unknown-unknown:mvp+bulk-memory:abi-v1",
        "runtime_profile": "web-portable-v1",
        "effective_flags": ["-O2", "--edition=2026"],
        "checks_debug_instrumentation": {"overflow_checks": True, "debug_info": "line-tables", "coverage": False},
        "generators": ["kova-web-esm-gen@v1"],
        "source_inputs": [src_snap, mod_snap],
        "comptime_files": [emb_snap],
        "upstream_public_bmeta": ["std.core:bmeta:9911aa", "std.collections:bmeta:7722bb"],
        "instantiated_generics_impls": ["Vec[i64]#impl_v1"],
        "type_layout_facts": "ptr=32;i64_align=8;option_niche=true",
        "negative_lookups": negatives,
    }


class TestKov333ActionFingerprint(unittest.TestCase):
    def _setup_worktree(self, base: pathlib.Path, name: str) -> tuple[pathlib.Path, dict[str, pathlib.Path]]:
        wt = base / name
        (wt / "src").mkdir(parents=True)
        (wt / "override_search").mkdir(parents=True)
        (wt / "fallback_search" / "util").mkdir(parents=True)
        (wt / "assets").mkdir(parents=True)
        (wt / "src" / "main.kova").write_text('pub fn banner() -> String { return "src/main.kova" }\n', encoding="utf-8")
        (wt / "fallback_search" / "util" / "helper.kova").write_text("pub fn add1(x: i64) -> i64 { return x + 1 }\n", encoding="utf-8")
        (wt / "assets" / "version.txt").write_text("v0.5.1\n", encoding="utf-8")
        # Add an unrelated scratch file in one worktree only to prove raw workspace snapshot is NOT hashed
        if name == "wt_beta":
            (wt / "UNRELATED_NOTES.txt").write_text("only in beta worktree\n", encoding="utf-8")
        roots = {
            "$WORKSPACE_ROOT": wt,
            "$SYSROOT": base / "shared_sysroot",
            "$DEP_ROOT": base / "shared_deps",
        }
        return wt, roots

    def test_cross_worktree_cache_hit_and_diagnostic_remapping(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            cas = SharedBuildCasActionCache(base / "shared_cas")

            wt_a, roots_a = self._setup_worktree(base, "wt_alpha")
            wt_b, roots_b = self._setup_worktree(base, "wt_beta")

            env_a = _make_base_envelope(
                roots_a,
                wt_a / "src" / "main.kova",
                wt_a / "assets" / "version.txt",
                [wt_a / "override_search", wt_a / "fallback_search"],
            )
            env_b = _make_base_envelope(
                roots_b,
                wt_b / "src" / "main.kova",
                wt_b / "assets" / "version.txt",
                [wt_b / "override_search", wt_b / "fallback_search"],
            )

            qid_a = compute_query_identity("app.web", "wasm32", "release", "emit_esm")
            qid_b = compute_query_identity("app.web", "wasm32", "release", "emit_esm")
            self.assertEqual(qid_a, qid_b)

            key_a, _ = compute_action_key(env_a, query_identity=qid_a)
            key_b, _ = compute_action_key(env_b, query_identity=qid_b)
            self.assertEqual(key_a, key_b)

            self.assertIsNone(cas.lookup(key_a, roots_a))
            committed = cas.commit_verified(
                query_identity=qid_a,
                raw_envelope=env_a,
                tracked_files_pre_sha={
                    wt_a / "src" / "main.kova": env_a["source_inputs"][0]["sha256"],
                },
                artifact_bytes=b"export function banner(){return 'src/main.kova';}\n",
                observable_literals=["src/main.kova", "v0.5.1"],
                diagnostics=[
                    {
                        "code": "KW_INFO_001",
                        "anchored_file": "$WORKSPACE_ROOT/src/main.kova",
                        "line": 1,
                        "col": 8,
                    }
                ],
                sourcemap={"version": 3, "anchoredSources": ["$WORKSPACE_ROOT/src/main.kova"]},
            )
            self.assertFalse(committed["hit"])
            self.assertEqual(committed["action_key"], key_a)

            # Worktree B hits shared CAS directly despite living at a different absolute path and having extra unrelated files!
            hit_b = cas.lookup(key_b, roots_b)
            self.assertIsNotNone(hit_b)
            assert hit_b is not None
            self.assertTrue(hit_b["hit"])
            self.assertEqual(hit_b["observable_literals"], ["src/main.kova", "v0.5.1"])
            self.assertEqual(
                hit_b["diagnostics"][0]["resolved_file"],
                str((wt_b / "src" / "main.kova").resolve()),
            )
            self.assertEqual(
                hit_b["sourcemap"]["resolvedSources"],
                [str((wt_b / "src" / "main.kova").resolve())],
            )

    def test_negative_lookup_shadowing_invalidates_and_explains_miss(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-neg-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            cas = SharedBuildCasActionCache(base / "shared_cas")
            wt, roots = self._setup_worktree(base, "wt_alpha")

            env_before = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )
            qid = compute_query_identity("app.web", "wasm32", "release", "emit_esm")
            key_before, _ = compute_action_key(env_before, query_identity=qid)
            cas.commit_verified(
                query_identity=qid,
                raw_envelope=env_before,
                tracked_files_pre_sha={},
                artifact_bytes=b"v1",
                observable_literals=[],
                diagnostics=[],
                sourcemap={"version": 3, "anchoredSources": []},
            )

            # Create shadowing file in earlier search directory `override_search/util/helper.kova`
            (wt / "override_search" / "util").mkdir(parents=True)
            (wt / "override_search" / "util" / "helper.kova").write_text(
                "pub fn add1(x: i64) -> i64 { return x + 100 }\n",
                encoding="utf-8",
            )
            # Old action key lookup must also self-invalidate via negative lookup check
            self.assertIsNone(cas.lookup(key_before, roots))

            env_after = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )
            diff = explain_miss(env_before, env_after, prev_query_identity=qid, curr_query_identity=qid)
            self.assertFalse(diff["hit"])
            self.assertIn("source_inputs", diff["changed_domains"])
            self.assertIn("negative_lookups", diff["changed_domains"])

    def test_lookup_rejects_tampered_negative_lookups_metadata(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-tampered-neg-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            cas = SharedBuildCasActionCache(base / "shared_cas")
            wt, roots = self._setup_worktree(base, "wt_alpha")
            env = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )
            qid = compute_query_identity("app.web", "wasm32", "release", "emit_esm")
            committed = cas.commit_verified(
                query_identity=qid,
                raw_envelope=env,
                tracked_files_pre_sha={},
                artifact_bytes=b"v1",
                observable_literals=[],
                diagnostics=[],
                sourcemap={"version": 3, "anchoredSources": []},
            )

            meta_path = cas.actions_dir / f"{committed['action_key'].split(':', 1)[1]}.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["canonical_envelope"]["negative_lookups"] = []
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            self.assertIsNone(cas.lookup(committed["action_key"], roots))

    def test_rejects_raw_cwd_global_snapshot_and_edit_race(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-guard-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            cas = SharedBuildCasActionCache(base / "shared_cas")
            wt, roots = self._setup_worktree(base, "wt_alpha")
            env = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )

            with self.assertRaises(ActionFingerprintError) as ctx1:
                compute_action_key({**env, "cwd": str(wt)})
            self.assertEqual(ctx1.exception.code, "KBC1_FORBIDDEN_RAW_CWD")

            with self.assertRaises(ActionFingerprintError) as ctx2:
                compute_action_key({**env, "workspace_snapshot_id": "snap-999"})
            self.assertEqual(ctx2.exception.code, "KBC1_FORBIDDEN_GLOBAL_SNAPSHOT")

            # Simulate mid-action concurrent edit race before CAS commit
            src_file = wt / "src" / "main.kova"
            pre_sha = env["source_inputs"][0]["sha256"]
            src_file.write_text('pub fn banner() -> String { return "mutated-mid-build" }\n', encoding="utf-8")
            with self.assertRaises(ActionFingerprintError) as ctx3:
                cas.commit_verified(
                    query_identity="qid:" + "0" * 64,
                    raw_envelope=env,
                    tracked_files_pre_sha={src_file: pre_sha},
                    artifact_bytes=b"torn",
                    observable_literals=[],
                    diagnostics=[],
                    sourcemap={"version": 3, "anchoredSources": []},
                )
            self.assertEqual(ctx3.exception.code, "KBC1_EDIT_RACE_DETECTED")
            self.assertEqual(list(cas.actions_dir.glob("*.json")), [])

    def test_query_identity_isolates_action_keys_and_cas_entries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-qid-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            cas = SharedBuildCasActionCache(base / "shared_cas")
            wt, roots = self._setup_worktree(base, "wt_alpha")
            env = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )

            qid_esm = compute_query_identity("app.web", "wasm32", "release", "emit_esm")
            qid_dts = compute_query_identity("app.web", "wasm32", "release", "emit_dts")
            qid_pkg = compute_query_identity("app.admin", "wasm32", "release", "emit_esm")
            qid_tgt = compute_query_identity("app.web", "x86_64-unknown-linux-gnu", "release", "emit_esm")
            qid_prof = compute_query_identity("app.web", "wasm32", "debug", "emit_esm")

            key_esm, can_esm = compute_action_key(env, query_identity=qid_esm)
            key_dts, _ = compute_action_key(env, query_identity=qid_dts)
            key_pkg, _ = compute_action_key(env, query_identity=qid_pkg)
            key_tgt, _ = compute_action_key(env, query_identity=qid_tgt)
            key_prof, _ = compute_action_key(env, query_identity=qid_prof)

            self.assertEqual(can_esm["query_identity"], qid_esm)
            self.assertEqual(len({key_esm, key_dts, key_pkg, key_tgt, key_prof}), 5)

            # Normalized query_identity matches regardless of surrounding whitespace or uppercase hex/prefix
            noisy_qid = f"  QID:{qid_esm.split(':', 1)[1].upper()}  "
            key_noisy, _ = compute_action_key(env, query_identity=noisy_qid)
            key_in_env, _ = compute_action_key({**env, "query_identity": noisy_qid})
            self.assertEqual(key_esm, key_noisy)
            self.assertEqual(key_esm, key_in_env)

            # Conflicting envelope vs argument query_identity is rejected
            with self.assertRaises(ActionFingerprintError) as conflict_ctx:
                compute_action_key({**env, "query_identity": qid_esm}, query_identity=qid_dts)
            self.assertEqual(conflict_ctx.exception.code, "KBC1_QUERY_IDENTITY_MISMATCH")

            # Identical envelope with different query_kind must not collide in BuildCas
            cas.commit_verified(
                query_identity=qid_esm,
                raw_envelope=env,
                tracked_files_pre_sha={},
                artifact_bytes=b"export const kind = 'esm';\n",
                observable_literals=["esm"],
                diagnostics=[],
                sourcemap={"version": 3, "anchoredSources": []},
            )
            cas.commit_verified(
                query_identity=qid_dts,
                raw_envelope=env,
                tracked_files_pre_sha={},
                artifact_bytes=b"export declare const kind: 'dts';\n",
                observable_literals=["dts"],
                diagnostics=[],
                sourcemap={"version": 3, "anchoredSources": []},
            )

            hit_esm = cas.lookup(key_esm, roots)
            hit_dts = cas.lookup(key_dts, roots)
            self.assertIsNotNone(hit_esm)
            self.assertIsNotNone(hit_dts)
            assert hit_esm is not None and hit_dts is not None
            self.assertEqual(hit_esm["artifact_bytes"], b"export const kind = 'esm';\n")
            self.assertEqual(hit_dts["artifact_bytes"], b"export declare const kind: 'dts';\n")
            self.assertIsNone(cas.lookup(key_esm, roots, query_identity=qid_dts))

            diff = explain_miss(env, env, prev_query_identity=qid_esm, curr_query_identity=qid_dts)
            self.assertFalse(diff["hit"])
            self.assertEqual(diff["changed_domains"], ["query_identity"])

    def test_lookup_detects_corrupted_cas_blob_bit_flip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-bitflip-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            cas = SharedBuildCasActionCache(base / "shared_cas")
            wt, roots = self._setup_worktree(base, "wt_alpha")
            env = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )
            qid = compute_query_identity("app.web", "wasm32", "release", "emit_esm")
            committed = cas.commit_verified(
                query_identity=qid,
                raw_envelope=env,
                tracked_files_pre_sha={},
                artifact_bytes=b"export const ok = 42;\n",
                observable_literals=["42"],
                diagnostics=[],
                sourcemap={"version": 3, "anchoredSources": []},
            )
            action_key = committed["action_key"]
            self.assertIsNotNone(cas.lookup(action_key, roots))

            # Flip a single bit in the stored CAS blob
            blob_hex = committed["content_digest"].split(":", 1)[1]
            blob_path = cas.blobs_dir / blob_hex
            raw = bytearray(blob_path.read_bytes())
            raw[0] ^= 0x01
            blob_path.write_bytes(bytes(raw))

            self.assertIsNone(cas.lookup(action_key, roots))

    def test_rejects_absolute_rel_traversal_and_symlink_escape_uniformly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov333-pathsec-") as tmp:
            base = pathlib.Path(tmp)
            (base / "shared_sysroot").mkdir()
            (base / "shared_deps").mkdir()
            outside = base / "outside_secret.txt"
            outside.write_text("top-secret\n", encoding="utf-8")
            cas = SharedBuildCasActionCache(base / "shared_cas")
            wt, roots = self._setup_worktree(base, "wt_alpha")
            env = _make_base_envelope(
                roots,
                wt / "src" / "main.kova",
                wt / "assets" / "version.txt",
                [wt / "override_search", wt / "fallback_search"],
            )
            qid = compute_query_identity("app.web", "wasm32", "release", "emit_esm")

            # 1. remap_anchored_to_worktree rejects absolute rel, .. traversal, and unanchored absolute paths
            for bad_path, expected_code in (
                ("$WORKSPACE_ROOT//etc/passwd", "KBC1_INVALID_ANCHORED_PATH"),
                ("$WORKSPACE_ROOT/../outside_secret.txt", "KBC1_PATH_TRAVERSAL"),
                ("$WORKSPACE_ROOT/src/../../outside_secret.txt", "KBC1_PATH_TRAVERSAL"),
                ("/etc/passwd", "KBC1_UNANCHORED_ABS_PATH"),
                ("relative/without/anchor.kova", "KBC1_UNANCHORED_ABS_PATH"),
            ):
                with self.assertRaises(ActionFingerprintError) as ctx:
                    remap_anchored_to_worktree(bad_path, roots)
                self.assertEqual(ctx.exception.code, expected_code, msg=f"failed for {bad_path}")

            # 2. Symlink inside worktree escaping base_root is blocked by resolved.is_relative_to(base_root)
            escape_link = wt / "src" / "escape_link.kova"
            try:
                os.symlink(outside, escape_link)
            except OSError as exc:
                self.skipTest(f"symlink creation is unavailable: {exc}")
            with self.assertRaises(ActionFingerprintError) as sym_ctx:
                remap_anchored_to_worktree("$WORKSPACE_ROOT/src/escape_link.kova", roots)
            self.assertEqual(sym_ctx.exception.code, "KBC1_PATH_TRAVERSAL")

            # 3. Same security rules apply to envelope anchored paths (source_inputs, comptime_files, negative_lookups)
            for domain in ("source_inputs", "comptime_files", "negative_lookups"):
                for bad_path, expected_code in (
                    ("$WORKSPACE_ROOT//etc/passwd", "KBC1_INVALID_ANCHORED_PATH"),
                    ("$WORKSPACE_ROOT/../outside_secret.txt", "KBC1_PATH_TRAVERSAL"),
                    ("/etc/passwd", "KBC1_UNANCHORED_ABS_PATH"),
                ):
                    mutated_env = {**env, domain: [{"anchored_path": bad_path, "status": "ABSENT"}]}
                    with self.assertRaises(ActionFingerprintError) as env_ctx:
                        compute_action_key(mutated_env, query_identity=qid)
                    self.assertEqual(env_ctx.exception.code, expected_code, msg=f"failed for {domain}:{bad_path}")

            # 4. Same security rules apply to diagnostics and sourcemap on commit_verified
            for bad_path, expected_code in (
                ("$WORKSPACE_ROOT//etc/passwd", "KBC1_INVALID_ANCHORED_PATH"),
                ("$WORKSPACE_ROOT/../outside_secret.txt", "KBC1_PATH_TRAVERSAL"),
                ("/etc/passwd", "KBC1_UNANCHORED_ABS_PATH"),
            ):
                with self.assertRaises(ActionFingerprintError) as diag_ctx:
                    cas.commit_verified(
                        query_identity=qid,
                        raw_envelope=env,
                        tracked_files_pre_sha={},
                        artifact_bytes=b"bad",
                        observable_literals=[],
                        diagnostics=[{"code": "KW_ERR", "anchored_file": bad_path, "line": 1, "col": 1}],
                        sourcemap={"version": 3, "anchoredSources": []},
                    )
                self.assertEqual(diag_ctx.exception.code, expected_code, msg=f"diag failed for {bad_path}")

                with self.assertRaises(ActionFingerprintError) as smap_ctx:
                    cas.commit_verified(
                        query_identity=qid,
                        raw_envelope=env,
                        tracked_files_pre_sha={},
                        artifact_bytes=b"bad",
                        observable_literals=[],
                        diagnostics=[],
                        sourcemap={"version": 3, "anchoredSources": [bad_path]},
                    )
                self.assertEqual(smap_ctx.exception.code, expected_code, msg=f"sourcemap failed for {bad_path}")

            # 5. Tampered CAS metadata on disk with traversal in diagnostics/sourcemap is also rejected on lookup
            committed = cas.commit_verified(
                query_identity=qid,
                raw_envelope=env,
                tracked_files_pre_sha={},
                artifact_bytes=b"clean",
                observable_literals=[],
                diagnostics=[{"code": "KW_INFO", "anchored_file": "$WORKSPACE_ROOT/src/main.kova", "line": 1, "col": 1}],
                sourcemap={"version": 3, "anchoredSources": ["$WORKSPACE_ROOT/src/main.kova"]},
            )
            meta_path = cas.actions_dir / f"{committed['action_key'].split(':', 1)[1]}.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["diagnostics"][0]["anchored_file"] = "$WORKSPACE_ROOT/../outside_secret.txt"
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            with self.assertRaises(ActionFingerprintError) as tampered_ctx:
                cas.lookup(committed["action_key"], roots)
            self.assertEqual(tampered_ctx.exception.code, "KBC1_PATH_TRAVERSAL")


if __name__ == "__main__":
    unittest.main()
