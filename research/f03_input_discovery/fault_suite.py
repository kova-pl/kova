#!/usr/bin/env python3
"""Deterministic 8-fault injection suite for KOV-351 (F-03) input discovery.

Verifies every candidate against the conservative full-content-hash oracle (Candidate A)
across both real local Git multi-worktrees and simulated network filesystems. Any single
false cache hit (stale digest after a real mutation) vetoes that trust assumption.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any

from research.f03_input_discovery.snapshot_engine import (
    FilesystemCapabilityProfile,
    InputDiscoveryWorkspaceState,
    LOCAL_POSIX_PROFILE,
    SIMULATED_NETWORK_FS_PROFILE,
    WatcherEventState,
    run_discovery_candidate,
)


CANDIDATES_UNDER_FAULT_TEST = (
    "A_full_content_hash",
    "B_controlled_snapshot_event_gen",
    "C_git_object_bridge_verified",
    "D_batch_dir_scan_guarded_index",
    "X_unverified_stat_mtime_only",
)


def _init_git_worktree_fixture(base_dir: Path) -> tuple[Path, Path, list[str]]:
    """Create a real primary Git repo + linked secondary git worktree."""
    wt_primary = base_dir / "wt_primary"
    wt_secondary = base_dir / "wt_secondary"
    (wt_primary / "src").mkdir(parents=True, exist_ok=True)
    (wt_primary / "pkg_net").mkdir(parents=True, exist_ok=True)
    (wt_primary / "optional_overrides").mkdir(parents=True, exist_ok=True)

    (wt_primary / "src" / "main.kova").write_text(
        "package app\nfn compute() -> i64 { return 1001 }\n", encoding="utf-8"
    )
    (wt_primary / "src" / "v1_impl.kova").write_text(
        "package app\nfn impl_val() -> i64 { return 11 }\n", encoding="utf-8"
    )
    (wt_primary / "src" / "v2_impl.kova").write_text(
        "package app\nfn impl_val() -> i64 { return 22 }\n", encoding="utf-8"
    )
    os.symlink("v1_impl.kova", wt_primary / "src" / "active_link.kova")
    (wt_primary / "pkg_net" / "client.kova").write_text(
        "package pkg_net\npub fn timeout_ms() -> i64 { return 250 }\n", encoding="utf-8"
    )

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Kovar F03",
        "GIT_AUTHOR_EMAIL": "f03@kovar.local",
        "GIT_COMMITTER_NAME": "Kovar F03",
        "GIT_COMMITTER_EMAIL": "f03@kovar.local",
    }
    subprocess.run(["git", "init", "-q"], cwd=wt_primary, env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=wt_primary, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=wt_primary, env=git_env, check=True)
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "wt-two", str(wt_secondary)],
        cwd=wt_primary,
        env=git_env,
        check=True,
    )
    # Backdate initial files slightly so baseline is outside racy window before fault injection.
    old_ns = time.time_ns() - 5_000_000_000
    for root_dir in (wt_primary, wt_secondary):
        for rel in ("src/main.kova", "src/v1_impl.kova", "src/v2_impl.kova", "pkg_net/client.kova"):
            os.utime(root_dir / rel, ns=(old_ns, old_ns))

    search_dirs = ["src", "pkg_net", "optional_overrides"]
    return wt_primary, wt_secondary, search_dirs


def _run_single_fault_case(
    fault_id: str,
    candidate_id: str,
    fs_profile: FilesystemCapabilityProfile,
    scratch_root: Path,
) -> dict[str, Any]:
    case_dir = scratch_root / f"{fault_id}_{candidate_id}_{fs_profile.profile_id}"
    if case_dir.exists():
        shutil.rmtree(case_dir)
    wt_primary, _wt_secondary, search_dirs = _init_git_worktree_fixture(case_dir)
    cand_state = InputDiscoveryWorkspaceState(case_dir / "cand_state")
    oracle_state = InputDiscoveryWorkspaceState(case_dir / "oracle_state")
    watcher = WatcherEventState(generation=1)

    # Warm initial scan before fault injection.
    pre_cand = run_discovery_candidate(
        candidate_id,
        worktree_root=wt_primary,
        search_dirs=search_dirs,
        state=cand_state,
        fs_profile=fs_profile,
        watcher=watcher,
    )
    pre_oracle = run_discovery_candidate(
        "A_full_content_hash",
        worktree_root=wt_primary,
        search_dirs=search_dirs,
        state=oracle_state,
        fs_profile=fs_profile,
    )
    assert pre_cand.input_tree_digest == pre_oracle.input_tree_digest

    mid_hook = None
    target_main = wt_primary / "src" / "main.kova"
    orig_st = os.lstat(target_main)

    if fault_id == "FI-01_same_size_same_mtime_overwrite":
        # Overwrite with exact same byte length (48 bytes) and restore exact mtime_ns!
        mutated_text = "package app\nfn compute() -> i64 { return 9999 }\n"
        assert len(mutated_text) == orig_st.st_size
        with target_main.open("r+b") as fh:
            fh.write(mutated_text.encode("utf-8"))
        os.utime(target_main, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        watcher.generation += 1
        watcher.dirty_rel_paths.add("src/main.kova")
        if candidate_id == "X_unverified_stat_mtime_only":
            # Simulate stat-index consultation even when watcher notifies path.
            pass

    elif fault_id == "FI-02_concurrent_edit_during_read":
        # Trigger mutation first so candidate must read file, then mutate again mid-read!
        target_main.write_text("package app\nfn compute() -> i64 { return 20020 }\n", encoding="utf-8")
        watcher.generation += 1
        watcher.dirty_rel_paths.add("src/main.kova")

        def _mutate_mid_read(p: Path) -> None:
            if p.name == "main.kova":
                p.write_text("package app\nfn compute() -> i64 { return 300300 }\n", encoding="utf-8")

        mid_hook = _mutate_mid_read

    elif fault_id == "FI-03_atomic_rename_replacement":
        tmp_rep = wt_primary / "src" / ".main.kova.swp"
        tmp_rep.write_text("package app\nfn compute() -> i64 { return 4004 }\n", encoding="utf-8")
        os.replace(tmp_rep, target_main)
        watcher.generation += 1
        watcher.dirty_rel_paths.add("src/main.kova")

    elif fault_id == "FI-04_watcher_queue_overflow":
        # File changes with same mtime_ns AND watcher drops path due to queue overflow!
        mutated_text = "package app\nfn compute() -> i64 { return 5555 }\n"
        with target_main.open("r+b") as fh:
            fh.write(mutated_text.encode("utf-8"))
        os.utime(target_main, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        watcher.overflowed = True
        # Note: watcher.generation stays 1 and dirty_rel_paths stays empty on dropped overflow!

    elif fault_id == "FI-05_delete_and_recreate":
        target_main.unlink()
        target_main.write_text("package app\nfn compute() -> i64 { return 60606 }\n", encoding="utf-8")
        watcher.generation += 1
        watcher.dirty_rel_paths.add("src/main.kova")

    elif fault_id == "FI-06_symlink_target_redirect":
        link_path = wt_primary / "src" / "active_link.kova"
        link_path.unlink()
        os.symlink("v2_impl.kova", link_path)
        watcher.generation += 1
        watcher.dirty_rel_paths.add("src/active_link.kova")

    elif fault_id == "FI-07_case_and_unicode_nfc_nfd_collision":
        # Create both case-variant and NFD-normalized filenames in src/.
        (wt_primary / "src" / "Main.kova").write_text("// case variant\n", encoding="utf-8")
        nfc_name = "cafe\u0301.kova"  # NFD decomposed e + combining acute
        (wt_primary / "src" / "caf\u00e9.kova").write_text("// NFC\n", encoding="utf-8")
        (wt_primary / "src" / nfc_name).write_text("// NFD\n", encoding="utf-8")
        watcher.generation += 1
        watcher.dirty_dirs.add("src")

    elif fault_id == "FI-08_negative_lookup_missing_file_appears":
        # Previously empty optional_overrides/ gains a file that shadows/alters resolution!
        (wt_primary / "optional_overrides" / "override_cfg.kova").write_text(
            "package overrides\npub const OVERRIDE: i64 = 1\n", encoding="utf-8"
        )
        watcher.generation += 1
        watcher.dirty_dirs.add("optional_overrides")

    else:
        raise ValueError(f"Unknown fault_id {fault_id}")

    post_cand = run_discovery_candidate(
        candidate_id,
        worktree_root=wt_primary,
        search_dirs=search_dirs,
        state=cand_state,
        fs_profile=fs_profile,
        watcher=watcher,
        mid_read_hook=mid_hook,
    )
    post_oracle = run_discovery_candidate(
        "A_full_content_hash",
        worktree_root=wt_primary,
        search_dirs=search_dirs,
        state=oracle_state,
        fs_profile=fs_profile,
    )

    matches_oracle = post_cand.input_tree_digest == post_oracle.input_tree_digest
    false_cache_hit = post_cand.input_tree_digest == pre_cand.input_tree_digest and (
        post_oracle.input_tree_digest != pre_oracle.input_tree_digest
    )

    shutil.rmtree(case_dir, ignore_errors=True)
    return {
        "fault_id": fault_id,
        "candidate_id": candidate_id,
        "fs_profile": fs_profile.profile_id,
        "matches_full_hash_oracle": matches_oracle,
        "false_cache_hit": false_cache_hit,
        "fallback_to_full_hash": post_cand.metrics.fallback_to_full_hash,
        "diagnostics": post_cand.metrics.diagnostics,
    }


ALL_EIGHT_FAULTS = (
    "FI-01_same_size_same_mtime_overwrite",
    "FI-02_concurrent_edit_during_read",
    "FI-03_atomic_rename_replacement",
    "FI-04_watcher_queue_overflow",
    "FI-05_delete_and_recreate",
    "FI-06_symlink_target_redirect",
    "FI-07_case_and_unicode_nfc_nfd_collision",
    "FI-08_negative_lookup_missing_file_appears",
)


def run_full_fault_suite(scratch_base: Path | None = None) -> dict[str, Any]:
    """Execute all 8 fault classes across candidates and filesystem profiles."""
    own_tmp = False
    if scratch_base is None:
        scratch_base = Path(tempfile.mkdtemp(prefix="kovar_f03_faults_"))
        own_tmp = True
    else:
        scratch_base.mkdir(parents=True, exist_ok=True)

    try:
        results: list[dict[str, Any]] = []
        vetoed_candidates: dict[str, list[str]] = {}
        for fs_prof in (LOCAL_POSIX_PROFILE, SIMULATED_NETWORK_FS_PROFILE):
            for cand in CANDIDATES_UNDER_FAULT_TEST:
                for fault in ALL_EIGHT_FAULTS:
                    outcome = _run_single_fault_case(fault, cand, fs_prof, scratch_base)
                    results.append(outcome)
                    if not outcome["matches_full_hash_oracle"] or outcome["false_cache_hit"]:
                        vetoed_candidates.setdefault(cand, []).append(
                            f"{fs_prof.profile_id}:{fault}"
                        )

        # Also verify external symlink escape is deterministically rejected.
        esc_dir = scratch_base / "escape_check"
        wt_p, _, s_dirs = _init_git_worktree_fixture(esc_dir)
        outside = scratch_base / "outside_secret.kova"
        outside.write_text("// outside\n", encoding="utf-8")
        os.symlink(str(outside), wt_p / "src" / "escaped.kova")
        escape_blocked = False
        try:
            run_discovery_candidate(
                "D_batch_dir_scan_guarded_index",
                worktree_root=wt_p,
                search_dirs=s_dirs,
                state=InputDiscoveryWorkspaceState(esc_dir / "st"),
            )
        except ValueError as exc:
            escape_blocked = "symlink_escape_outside_worktree" in str(exc)
        shutil.rmtree(esc_dir, ignore_errors=True)

        return {
            "total_fault_runs": len(results),
            "vetoed_candidates": vetoed_candidates,
            "passing_candidates": [
                c for c in CANDIDATES_UNDER_FAULT_TEST if c not in vetoed_candidates
            ],
            "external_symlink_escape_blocked": escape_blocked,
            "case_results": results,
        }
    finally:
        if own_tmp:
            shutil.rmtree(scratch_base, ignore_errors=True)
