#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Acceptance tests for KOV-333 action input fingerprint & cross-worktree path contract."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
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

            key_a, _ = compute_action_key(env_a)
            key_b, _ = compute_action_key(env_b)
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
            key_before, _ = compute_action_key(env_before)
            cas.commit_verified(
                query_identity=compute_query_identity("app.web", "wasm32", "release", "emit_esm"),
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
            diff = explain_miss(env_before, env_after)
            self.assertFalse(diff["hit"])
            self.assertIn("source_inputs", diff["changed_domains"])
            self.assertIn("negative_lookups", diff["changed_domains"])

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

    def test_pure_kova_hygiene_and_zero_cxx_overlap(self) -> None:
        kova_src = (REPO_ROOT / "compiler" / "build_action_fingerprint.kova").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\+\+|\borelse\b|catch\s*\||::|\bgen\b", kova_src))
        diff_files = subprocess.check_output(
            ["git", "diff", "--name-only", "origin/main"],
            cwd=REPO_ROOT,
            text=True,
        ).splitlines()
        for f in diff_files:
            self.assertIsNone(re.search(r"\.(c|cc|cpp|cxx|h|hpp|mm)$|CMakeLists\.txt$", f))
            self.assertNotIn(
                f,
                {
                    "compiler/kinds.keel",
                    "compiler/lexer.keel",
                    "compiler/parser.keel",
                    "compiler/fmt_rules.keel",
                    "tests/stage1_conformance/syntax_unification_retired_diagnostics_test.keel",
                },
            )


if __name__ == "__main__":
    unittest.main()
