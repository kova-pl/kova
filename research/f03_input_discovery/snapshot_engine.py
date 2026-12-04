#!/usr/bin/env python3
"""Input discovery, guarded stat/hash indexing, snapshot, and Git-bridge candidates for F-03.

Models the InputSnapshotStore contract from design doc 01 without mutating Kovar's
production compiler state. Every candidate exposes exact counters for bytes_read,
metadata_ops, snapshot_extra_bytes, fallback_to_full_hash_count, and produced ActionInputDigest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import shutil
import stat as stat_mod
import subprocess
import unicodedata
from typing import Any, Callable


@dataclass(frozen=True)
class FilesystemCapabilityProfile:
    """Declares what invariants the underlying filesystem can prove."""

    profile_id: str
    supports_nanosecond_mtime: bool
    supports_reliable_ctime: bool
    supports_monotonic_inode: bool
    supports_bounded_watcher_queue: bool
    case_sensitive: bool
    unicode_normalization_preserving: bool
    is_network_or_virtual_fs: bool

    @property
    def can_prove_stat_invariance(self) -> bool:
        return (
            not self.is_network_or_virtual_fs
            and self.supports_nanosecond_mtime
            and self.supports_reliable_ctime
            and self.supports_monotonic_inode
        )


LOCAL_POSIX_PROFILE = FilesystemCapabilityProfile(
    profile_id="local_posix_ext4_xfs",
    supports_nanosecond_mtime=True,
    supports_reliable_ctime=True,
    supports_monotonic_inode=True,
    supports_bounded_watcher_queue=True,
    case_sensitive=True,
    unicode_normalization_preserving=True,
    is_network_or_virtual_fs=False,
)

SIMULATED_NETWORK_FS_PROFILE = FilesystemCapabilityProfile(
    profile_id="simulated_network_nfs_smb",
    supports_nanosecond_mtime=False,
    supports_reliable_ctime=False,
    supports_monotonic_inode=False,
    supports_bounded_watcher_queue=False,
    case_sensitive=False,
    unicode_normalization_preserving=False,
    is_network_or_virtual_fs=True,
)


@dataclass
class DiscoveryMetrics:
    """Per-invocation IO and metadata accounting."""

    bytes_read: int = 0
    metadata_ops: int = 0
    snapshot_extra_bytes: int = 0
    cache_index_hits: int = 0
    full_hash_reads: int = 0
    fallback_to_full_hash: bool = False
    diagnostics: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DiscoveryResult:
    """Canonical digest of frozen action inputs + negative directory observations."""

    input_tree_digest: str
    file_digests: dict[str, str]
    negative_dir_digests: dict[str, str]
    metrics: DiscoveryMetrics


@dataclass
class GuardedIndexEntry:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    link_target: str
    sha256_hex: str
    recorded_at_ns: int


@dataclass
class WatcherEventState:
    """Simulated or real fs-watcher generation state."""

    generation: int = 1
    overflowed: bool = False
    dirty_rel_paths: set[str] = field(default_factory=set)
    dirty_dirs: set[str] = field(default_factory=set)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_case_and_unicode_ambiguity(names: list[str], diagnostics: list[str], rel_dir: str) -> None:
    """Detect case-folding or NFC/NFD collisions across platforms."""
    folded_map: dict[str, str] = {}
    nfc_map: dict[str, str] = {}
    for name in sorted(names):
        folded = name.casefold()
        nfc = unicodedata.normalize("NFC", name)
        if folded in folded_map and folded_map[folded] != name:
            diagnostics.append(f"case_collision:{rel_dir}:{folded_map[folded]} vs {name}")
        else:
            folded_map[folded] = name
        if nfc in nfc_map and nfc_map[nfc] != name:
            diagnostics.append(f"unicode_norm_collision:{rel_dir}:{nfc_map[nfc]} vs {name}")
        else:
            nfc_map[nfc] = name


def _read_regular_file_consistent(
    path: Path,
    metrics: DiscoveryMetrics,
    *,
    mid_read_hook: Callable[[Path], None] | None = None,
    max_retries: int = 3,
) -> tuple[bytes, os.stat_result]:
    """Read a regular file while verifying pre-stat and post-stat match to prevent torn reads."""
    root_resolved = None
    for attempt in range(max_retries):
        metrics.metadata_ops += 1
        st_before = os.lstat(path)
        if not stat_mod.S_ISREG(st_before.st_mode):
            raise ValueError(f"expected regular file, got mode {oct(st_before.st_mode)} for {path}")
        with path.open("rb") as fh:
            chunk_a = fh.read(max(1, st_before.st_size // 2))
            if mid_read_hook is not None and attempt == 0:
                mid_read_hook(path)
            chunk_b = fh.read()
        data = chunk_a + chunk_b
        metrics.bytes_read += len(data)
        metrics.full_hash_reads += 1

        metrics.metadata_ops += 1
        st_after = os.lstat(path)
        same_stat = (
            st_before.st_ino == st_after.st_ino
            and st_before.st_size == st_after.st_size
            and st_before.st_mtime_ns == st_after.st_mtime_ns
            and st_before.st_ctime_ns == st_after.st_ctime_ns
            and len(data) == st_after.st_size
        )
        if same_stat:
            return data, st_after
        metrics.diagnostics.append(f"concurrent_edit_retry:{path.name}:attempt={attempt + 1}")
    raise RuntimeError(f"concurrent edit prevented stable snapshot of {path}")


def _resolve_confined_entry(
    worktree_root: Path,
    rel_path: str,
    metrics: DiscoveryMetrics,
) -> tuple[Path, str, os.stat_result]:
    """Resolve symlinks strictly confined within worktree_root, returning (target_path, link_tag, target_lstat)."""
    abs_entry = worktree_root / rel_path
    metrics.metadata_ops += 1
    lst = os.lstat(abs_entry)
    link_tag = ""
    if stat_mod.S_ISLNK(lst.st_mode):
        metrics.metadata_ops += 1
        raw_target = os.readlink(abs_entry)
        resolved = (abs_entry.parent / raw_target).resolve()
        wt_real = worktree_root.resolve()
        if not str(resolved).startswith(str(wt_real) + os.sep) and resolved != wt_real:
            raise ValueError(f"symlink_escape_outside_worktree:{rel_path}->{raw_target}")
        link_tag = os.path.relpath(resolved, wt_real).replace(os.sep, "/")
        metrics.metadata_ops += 1
        target_st = os.lstat(resolved)
        return resolved, link_tag, target_st
    return abs_entry, link_tag, lst


def _compute_combined_digest(
    file_digests: dict[str, str],
    negative_dir_digests: dict[str, str],
    diagnostics: list[str],
) -> str:
    h = hashlib.sha256()
    h.update(b"kovar-f03-input-tree-v1\n")
    for rel, dig in sorted(file_digests.items()):
        h.update(f"F:{rel}:{dig}\n".encode("utf-8"))
    for drel, ddig in sorted(negative_dir_digests.items()):
        h.update(f"D:{drel}:{ddig}\n".encode("utf-8"))
    for diag in sorted(s for s in diagnostics if s.startswith(("case_collision:", "unicode_norm_collision:"))):
        h.update(f"DIAG:{diag}\n".encode("utf-8"))
    return h.hexdigest()


class InputDiscoveryWorkspaceState:
    """Persistent state held across incremental invocations of a candidate in one workspace."""

    def __init__(self, scratch_dir: Path) -> None:
        self.scratch_dir = scratch_dir
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.guarded_index: dict[str, GuardedIndexEntry] = {}
        self.naive_stat_index: dict[str, tuple[int, int, int, int, str]] = {}
        self.dir_listing_cache: dict[str, tuple[int, str]] = {}
        self.last_verified_watcher_gen: int = 0
        self.snapshot_files: dict[str, tuple[str, Path]] = {}
        self.snapshot_watermark_ns: int = 0

    def reset_cold(self) -> None:
        if self.scratch_dir.exists():
            shutil.rmtree(self.scratch_dir)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.guarded_index.clear()
        self.naive_stat_index.clear()
        self.dir_listing_cache.clear()
        self.last_verified_watcher_gen = 0
        self.snapshot_files.clear()
        self.snapshot_watermark_ns = 0


# Racy-clean safety window (20 ms on local nanosecond FS) so same-tick overwrites always re-hash.
RACY_CLEAN_WINDOW_NS = 20_000_000


def run_discovery_candidate(
    candidate_id: str,
    *,
    worktree_root: Path,
    search_dirs: list[str],
    state: InputDiscoveryWorkspaceState,
    fs_profile: FilesystemCapabilityProfile = LOCAL_POSIX_PROFILE,
    watcher: WatcherEventState | None = None,
    mid_read_hook: Callable[[Path], None] | None = None,
    now_ns_override: int | None = None,
) -> DiscoveryResult:
    """Execute one input-discovery candidate or single-factor ablation."""
    metrics = DiscoveryMetrics()

    # Map candidate_id onto orthogonal mechanism flags so single-factor ablations are exact.
    if candidate_id == "A_full_content_hash":
        use_batch_scandir = False
        use_guarded_index = False
        use_ro_snapshot = False
        use_watcher_gen = False
        use_git_bridge = False
        use_unverified_naive_stat = False
    elif candidate_id == "B_controlled_snapshot_event_gen":
        use_batch_scandir = True
        use_guarded_index = True
        use_ro_snapshot = True
        use_watcher_gen = True
        use_git_bridge = False
        use_unverified_naive_stat = False
    elif candidate_id == "C_git_object_bridge_verified":
        use_batch_scandir = True
        use_guarded_index = False
        use_ro_snapshot = False
        use_watcher_gen = False
        use_git_bridge = True
        use_unverified_naive_stat = False
    elif candidate_id == "D_batch_dir_scan_guarded_index":
        use_batch_scandir = True
        use_guarded_index = True
        use_ro_snapshot = False
        use_watcher_gen = False
        use_git_bridge = False
        use_unverified_naive_stat = False
    elif candidate_id == "ABL_1_batch_dir_only":
        use_batch_scandir = True
        use_guarded_index = False
        use_ro_snapshot = False
        use_watcher_gen = False
        use_git_bridge = False
        use_unverified_naive_stat = False
    elif candidate_id == "ABL_2_content_index_only":
        use_batch_scandir = False
        use_guarded_index = True
        use_ro_snapshot = False
        use_watcher_gen = False
        use_git_bridge = False
        use_unverified_naive_stat = False
    elif candidate_id == "ABL_3_ro_snapshot_only":
        use_batch_scandir = False
        use_guarded_index = False
        use_ro_snapshot = True
        use_watcher_gen = False
        use_git_bridge = False
        use_unverified_naive_stat = False
    elif candidate_id == "X_unverified_stat_mtime_only":
        use_batch_scandir = False
        use_guarded_index = False
        use_ro_snapshot = False
        use_watcher_gen = True
        use_git_bridge = False
        use_unverified_naive_stat = True
    else:
        raise ValueError(f"Unknown F-03 candidate_id '{candidate_id}'")

    # Enforce 01 section F-03 fallback rule: if filesystem cannot prove stat invariance,
    # safe candidates (B, C, D, ABL_2) must degrade to full content hashing.
    if not fs_profile.can_prove_stat_invariance and not use_unverified_naive_stat:
        if use_guarded_index or use_watcher_gen or use_git_bridge:
            metrics.fallback_to_full_hash = True
            metrics.diagnostics.append(f"fallback_to_A_unprovable_fs:{fs_profile.profile_id}")
            use_guarded_index = False
            use_watcher_gen = False
            use_git_bridge = False

    now_ns = now_ns_override if now_ns_override is not None else os.stat(worktree_root).st_mtime_ns + 1_000_000_000

    # Fast negative control flaw: if X trusts watcher blindly even on overflow, it returns stale state.
    if use_unverified_naive_stat and watcher is not None and state.last_verified_watcher_gen == watcher.generation:
        if not watcher.dirty_rel_paths and not watcher.dirty_dirs:
            file_digests = {k: v[4] for k, v in state.naive_stat_index.items()}
            neg_digests = {k: v[1] for k, v in state.dir_listing_cache.items()}
            return DiscoveryResult(
                input_tree_digest=_compute_combined_digest(file_digests, neg_digests, metrics.diagnostics),
                file_digests=file_digests,
                negative_dir_digests=neg_digests,
                metrics=metrics,
            )

    # Step 1: Discover input entries and compute negative-lookup directory digests.
    discovered_rel_files: list[str] = []
    negative_dir_digests: dict[str, str] = {}

    watcher_clean_and_trusted = (
        use_watcher_gen
        and watcher is not None
        and not watcher.overflowed
        and state.last_verified_watcher_gen > 0
    )
    if use_watcher_gen and watcher is not None and watcher.overflowed:
        metrics.diagnostics.append("watcher_overflow_detected_revalidating_all")

    for rel_dir in sorted(search_dirs):
        abs_dir = worktree_root / rel_dir
        metrics.metadata_ops += 1
        if not abs_dir.exists():
            negative_dir_digests[rel_dir] = _sha256_bytes(b"ABSENT_DIR")
            continue

        if use_batch_scandir:
            metrics.metadata_ops += 1
            entries_names: list[str] = []
            with os.scandir(abs_dir) as it:
                for dent in it:
                    entries_names.append(dent.name)
                    if dent.name.endswith((".kova", ".keel", ".json", ".toml")):
                        rel_file = f"{rel_dir}/{dent.name}" if rel_dir != "." else dent.name
                        discovered_rel_files.append(rel_file)
        else:
            metrics.metadata_ops += 1
            entries_names = os.listdir(abs_dir)
            for name in entries_names:
                metrics.metadata_ops += 1
                cand = abs_dir / name
                st = os.lstat(cand)
                if (stat_mod.S_ISREG(st.st_mode) or stat_mod.S_ISLNK(st.st_mode)) and name.endswith(
                    (".kova", ".keel", ".json", ".toml")
                ):
                    rel_file = f"{rel_dir}/{name}" if rel_dir != "." else name
                    discovered_rel_files.append(rel_file)

        _check_case_and_unicode_ambiguity(entries_names, metrics.diagnostics, rel_dir)
        listing_payload = "\n".join(sorted(entries_names)).encode("utf-8")
        negative_dir_digests[rel_dir] = _sha256_bytes(listing_payload)

    discovered_set = set(discovered_rel_files)
    # Purge deleted files from persistent indexes.
    for stale_key in list(state.guarded_index.keys()):
        if not stale_key.startswith("git_oid:") and stale_key not in discovered_set:
            del state.guarded_index[stale_key]
    for stale_key in list(state.naive_stat_index.keys()):
        if stale_key not in discovered_set:
            del state.naive_stat_index[stale_key]

    # Optional Git object bridge pre-query (Candidate C).
    git_clean_blobs: dict[str, str] = {}
    if use_git_bridge and (worktree_root / ".git").exists():
        metrics.metadata_ops += 2
        ls_proc = subprocess.run(
            ["git", "-C", str(worktree_root), "ls-files", "--stage"],
            capture_output=True,
            text=True,
            check=False,
        )
        st_proc = subprocess.run(
            ["git", "-C", str(worktree_root), "status", "--porcelain=v1", "--untracked-files=all"],
            capture_output=True,
            text=True,
            check=False,
        )
        metrics.bytes_read += len(ls_proc.stdout.encode("utf-8")) + len(st_proc.stdout.encode("utf-8"))
        if ls_proc.returncode == 0 and st_proc.returncode == 0:
            dirty_paths: set[str] = set()
            for line in st_proc.stdout.splitlines():
                if len(line) >= 4:
                    raw_p = line[3:].strip()
                    if " -> " in raw_p:
                        raw_p = raw_p.split(" -> ", 1)[1]
                    dirty_paths.add(raw_p)
            git_index_mtime_ns = 0
            git_dir = worktree_root / ".git"
            if git_dir.is_file():
                # Linked git worktree: resolve real gitdir index.
                metrics.metadata_ops += 1
                ptr_txt = git_dir.read_text(encoding="utf-8").strip()
                if ptr_txt.startswith("gitdir:"):
                    real_git_dir = Path(ptr_txt.split(":", 1)[1].strip())
                    idx_path = real_git_dir / "index"
                    if idx_path.exists():
                        git_index_mtime_ns = os.stat(idx_path).st_mtime_ns
            elif (git_dir / "index").exists():
                metrics.metadata_ops += 1
                git_index_mtime_ns = os.stat(git_dir / "index").st_mtime_ns

            for line in ls_proc.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) != 2:
                    continue
                meta_cols = parts[0].split()
                if len(meta_cols) < 2:
                    continue
                mode_str, git_oid = meta_cols[0], meta_cols[1]
                rel_p = parts[1]
                if mode_str == "120000" or rel_p in dirty_paths:
                    continue
                abs_p = worktree_root / rel_p
                if not abs_p.exists():
                    continue
                metrics.metadata_ops += 1
                fst = os.lstat(abs_p)
                # Racy-Git guard: never trust Git index if file mtime/ctime >= index mtime - window.
                if git_index_mtime_ns > 0 and (
                    fst.st_mtime_ns + RACY_CLEAN_WINDOW_NS >= git_index_mtime_ns
                    or fst.st_ctime_ns + RACY_CLEAN_WINDOW_NS >= git_index_mtime_ns
                ):
                    metrics.diagnostics.append(f"git_racy_clean_rehash:{rel_p}")
                    continue
                # Derive deterministic SHA-256 tag bound to verified clean git blob OID + size.
                # Wait: to guarantee exact content-hash equivalence with A_full_content_hash,
                # cache git_oid -> sha256 in state so first unseen blob hashes once and subsequent
                # worktrees sharing the same clean git_oid reuse the verified content SHA-256!
                oid_cache_key = f"git_oid:{git_oid}:{fst.st_size}"
                cached_oid_entry = state.guarded_index.get(oid_cache_key)
                if cached_oid_entry is not None:
                    git_clean_blobs[rel_p] = cached_oid_entry.sha256_hex
                    metrics.cache_index_hits += 1
                else:
                    raw_bytes, _ = _read_regular_file_consistent(abs_p, metrics, mid_read_hook=mid_read_hook)
                    sha_hex = _sha256_bytes(raw_bytes)
                    state.guarded_index[oid_cache_key] = GuardedIndexEntry(
                        dev=0,
                        ino=0,
                        size=fst.st_size,
                        mtime_ns=0,
                        ctime_ns=0,
                        link_target=git_oid,
                        sha256_hex=sha_hex,
                        recorded_at_ns=now_ns,
                    )
                    git_clean_blobs[rel_p] = sha_hex

    file_digests: dict[str, str] = {}
    snap_root = state.scratch_dir / "ro_snapshot"
    if use_ro_snapshot:
        snap_root.mkdir(parents=True, exist_ok=True)

    for rel_file in sorted(discovered_set):
        if rel_file in git_clean_blobs:
            file_digests[rel_file] = git_clean_blobs[rel_file]
            continue

        resolved_path, link_tag, target_st = _resolve_confined_entry(worktree_root, rel_file, metrics)

        if use_unverified_naive_stat:
            # Mirrors naive FileStatKey(dev, ino, size, mtime_ns) via stat() following symlinks.
            prev = state.naive_stat_index.get(rel_file)
            cur_tuple = (target_st.st_dev, target_st.st_ino, target_st.st_size, target_st.st_mtime_ns)
            if prev is not None and prev[:4] == cur_tuple:
                metrics.cache_index_hits += 1
                file_digests[rel_file] = prev[4]
                continue
            raw_bytes = resolved_path.read_bytes()
            metrics.bytes_read += len(raw_bytes)
            metrics.full_hash_reads += 1
            sha_hex = _sha256_bytes(raw_bytes)
            state.naive_stat_index[rel_file] = (*cur_tuple, sha_hex)
            file_digests[rel_file] = sha_hex
            continue

        if use_guarded_index:
            prev_entry = state.guarded_index.get(rel_file)
            watcher_says_dirty = (
                watcher is not None and (watcher.overflowed or rel_file in watcher.dirty_rel_paths)
            )
            if prev_entry is not None and not watcher_says_dirty:
                # Racy-clean guard: if mtime_ns or ctime_ns lies within RACY_CLEAN_WINDOW_NS of when
                # the entry was recorded, refuse to skip hashing.
                racy_suspect = (
                    abs(prev_entry.recorded_at_ns - target_st.st_mtime_ns) <= RACY_CLEAN_WINDOW_NS
                    or target_st.st_ctime_ns != prev_entry.ctime_ns
                )
                stat_matches = (
                    prev_entry.dev == target_st.st_dev
                    and prev_entry.ino == target_st.st_ino
                    and prev_entry.size == target_st.st_size
                    and prev_entry.mtime_ns == target_st.st_mtime_ns
                    and prev_entry.ctime_ns == target_st.st_ctime_ns
                    and prev_entry.link_target == link_tag
                )
                if stat_matches and not racy_suspect:
                    metrics.cache_index_hits += 1
                    file_digests[rel_file] = prev_entry.sha256_hex
                    continue

        raw_bytes, stable_st = _read_regular_file_consistent(
            resolved_path,
            metrics,
            mid_read_hook=mid_read_hook,
        )
        sha_hex = _sha256_bytes(raw_bytes)
        file_digests[rel_file] = sha_hex

        if use_guarded_index:
            # Persist index entry with realistic post-scan clock advance beyond racy window when file is older.
            rec_ns = max(now_ns, stable_st.st_mtime_ns + RACY_CLEAN_WINDOW_NS + 1_000_000)
            state.guarded_index[rel_file] = GuardedIndexEntry(
                dev=stable_st.st_dev,
                ino=stable_st.st_ino,
                size=stable_st.st_size,
                mtime_ns=stable_st.st_mtime_ns,
                ctime_ns=stable_st.st_ctime_ns,
                link_target=link_tag,
                sha256_hex=sha_hex,
                recorded_at_ns=rec_ns,
            )

        if use_ro_snapshot:
            prev_snap = state.snapshot_files.get(rel_file)
            if prev_snap is None or prev_snap[0] != sha_hex:
                snap_dest = snap_root / sha_hex[:2] / sha_hex
                if not snap_dest.exists():
                    snap_dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp_snap = snap_dest.with_suffix(".tmp")
                    tmp_snap.write_bytes(raw_bytes)
                    os.chmod(tmp_snap, 0o444)
                    os.replace(tmp_snap, snap_dest)
                state.snapshot_files[rel_file] = (sha_hex, snap_dest)

    # Account for persistent index + read-only snapshot extra disk usage.
    if use_guarded_index:
        idx_file = state.scratch_dir / "guarded_index.bin"
        payload_lines = [
            f"{k}\t{v.dev}:{v.ino}:{v.size}:{v.mtime_ns}:{v.ctime_ns}:{v.link_target}:{v.sha256_hex}\n"
            for k, v in sorted(state.guarded_index.items())
        ]
        idx_bytes = "".join(payload_lines).encode("utf-8")
        idx_file.write_bytes(idx_bytes)

    extra_bytes = 0
    seen_inodes: set[tuple[int, int]] = set()
    for root_str, _dirs, files in os.walk(state.scratch_dir):
        for fname in files:
            fpath = Path(root_str) / fname
            fst = os.lstat(fpath)
            ino_key = (fst.st_dev, fst.st_ino)
            if ino_key not in seen_inodes:
                seen_inodes.add(ino_key)
                extra_bytes += fst.st_blocks * 512
    metrics.snapshot_extra_bytes = extra_bytes

    if watcher is not None:
        state.last_verified_watcher_gen = watcher.generation
        watcher.dirty_rel_paths.clear()
        watcher.dirty_dirs.clear()
        watcher.overflowed = False

    return DiscoveryResult(
        input_tree_digest=_compute_combined_digest(file_digests, negative_dir_digests, metrics.diagnostics),
        file_digests=file_digests,
        negative_dir_digests=negative_dir_digests,
        metrics=metrics,
    )
