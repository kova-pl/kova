#!/usr/bin/env python3
"""Minimal lookup/publish/lease/GC adapter contract and A/B/C storage implementations for F-04.

Implements:
  - A_loose_index_recoverable: Checksummed per-key loose AC files (existing Kovar layout) +
    lightweight recoverable commit journal & generation fence.
  - B_sealed_segment_tx_log: Append-only CRC32 transaction journal + sealed read-only segments +
    compacted snapshot index.
  - C_local_sqlite_wal: Local SQLite3 WAL database (strictly blocked on network filesystems).
  - X_uncoordinated_loose_no_fence: Diagnostic negative baseline without fencing or commit journal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
import zlib


KILL_AFTER_MANIFEST_WRITTEN = "KP1_AFTER_MANIFEST_WRITTEN"
KILL_AT_FENCING_REJECTED = "KP2_AT_FENCING_REJECTED"
KILL_AFTER_COMMIT_JOURNAL = "KP3_AFTER_COMMIT_JOURNAL_PERSISTED"
KILL_AFTER_AC_VISIBLE = "KP4_AFTER_AC_VISIBLE_BEFORE_LEASE_RELEASE"


class SimulatedKillPointCrash(RuntimeError):
    """Raised deterministically when a test injects a process crash at a specific commit stage."""


class StaleFenceRejectedError(RuntimeError):
    """Raised when a stale or GC-retired producer lease attempts to publish."""


@dataclass(frozen=True)
class LeaseToken:
    action_key: str
    producer_id: str
    lease_id: int
    fence_token: int
    epoch_generation: int
    expires_at_ms: int


@dataclass(frozen=True)
class ActionEntry:
    action_key: str
    manifest_digest: str
    blob_digests: tuple[str, ...]
    fence_token: int
    epoch_generation: int


@dataclass
class AdapterMetrics:
    lookup_calls: int = 0
    lookup_hits: int = 0
    publish_commits: int = 0
    fencing_rejections: int = 0
    lock_wait_ns: int = 0
    os_read_bytes: int = 0
    os_write_bytes: int = 0
    journal_or_wal_bytes: int = 0
    recovery_ms: float = 0.0
    orphan_manifests_quarantined: int = 0


def _crc32_hex(payload: bytes) -> str:
    return f"{zlib.crc32(payload) & 0xFFFFFFFF:08x}"


def _fsync_file_and_dir(path: Path, sync_enabled: bool) -> None:
    if not sync_enabled:
        return
    with path.open("rb") as fh:
        os.fsync(fh.fileno())
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class FileFlockGuard:
    """POSIX flock wrapper recording exact lock-wait nanoseconds."""

    def __init__(self, lock_path: Path, metrics: AdapterMetrics) -> None:
        self.lock_path = lock_path
        self.metrics = metrics
        self.fd: int = -1

    def __enter__(self) -> FileFlockGuard:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        t0 = time.perf_counter_ns()
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.metrics.lock_wait_ns += time.perf_counter_ns() - t0
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.fd >= 0:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = -1


class BaseCacheIndexAdapter:
    """Abstract contract shared by Candidates A, B, C, and negative control X."""

    adapter_id: str = "base"

    def __init__(self, root_dir: Path, *, fsync_commits: bool = True, is_network_fs: bool = False) -> None:
        self.root_dir = root_dir
        self.fsync_commits = fsync_commits
        self.is_network_fs = is_network_fs
        self.cas_dir = root_dir / "cas"
        self.staging_dir = root_dir / "staging_manifests"
        self.cas_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.metrics = AdapterMetrics()

    def write_cas_blob(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        shard = self.cas_dir / digest[:2]
        shard.mkdir(parents=True, exist_ok=True)
        blob_path = shard / digest
        if not blob_path.exists():
            tmp = shard / f"{digest}.{os.getpid()}.{time.perf_counter_ns()}.tmp"
            tmp.write_bytes(content)
            os.chmod(tmp, 0o444)
            os.replace(tmp, blob_path)
            self.metrics.os_write_bytes += len(content)
        return digest

    def has_cas_blob(self, digest: str) -> bool:
        return (self.cas_dir / digest[:2] / digest).is_file()

    def lookup(self, action_key: str) -> ActionEntry | None:
        raise NotImplementedError

    def acquire_lease(
        self,
        action_key: str,
        producer_id: str,
        now_ms: int,
        ttl_ms: int = 30_000,
    ) -> LeaseToken:
        raise NotImplementedError

    def publish(
        self,
        lease: LeaseToken,
        manifest_digest: str,
        blob_digests: list[str],
        now_ms: int,
        *,
        kill_point: str | None = None,
    ) -> ActionEntry:
        raise NotImplementedError

    def recover(self) -> dict[str, int]:
        raise NotImplementedError

    def retire_and_gc(self, now_ms: int) -> dict[str, int]:
        raise NotImplementedError

    def storage_footprint_bytes(self) -> dict[str, int]:
        total_alloc = 0
        journal_alloc = 0
        for r_str, _dirs, files in os.walk(self.root_dir):
            for f_name in files:
                fp = Path(r_str) / f_name
                try:
                    st = os.lstat(fp)
                except FileNotFoundError:
                    continue
                alloc = st.st_blocks * 512
                total_alloc += alloc
                if any(tag in f_name for tag in ("journal", "-wal", "-shm", ".log")):
                    journal_alloc += alloc
        self.metrics.journal_or_wal_bytes = journal_alloc
        return {"total_allocated_bytes": total_alloc, "journal_or_wal_bytes": journal_alloc}


class LooseRecoverableIndexAdapter(BaseCacheIndexAdapter):
    """Candidate A: Existing loose checksummed AC layout + recoverable commit journal & fence."""

    adapter_id = "A_loose_index_recoverable"

    def __init__(self, root_dir: Path, *, fsync_commits: bool = True, is_network_fs: bool = False) -> None:
        super().__init__(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
        self.ac_dir = root_dir / "ac"
        self.ac_dir.mkdir(parents=True, exist_ok=True)
        self.lock_file = root_dir / "locks" / "meta.lock"
        self.state_file = root_dir / "meta_state.json"
        self.journal_file = root_dir / "commit_journal.log"
        if not self.state_file.exists():
            self._save_meta_state(
                {
                    "next_fence": 1,
                    "current_generation": 1,
                    "retired_generation": 0,
                    "key_fences": {},
                    "active_leases": {},
                }
            )

    def _load_meta_state(self) -> dict[str, Any]:
        raw = self.state_file.read_bytes()
        self.metrics.os_read_bytes += len(raw)
        return json.loads(raw.decode("utf-8"))

    def _save_meta_state(self, state: dict[str, Any]) -> None:
        raw = (json.dumps(state, sort_keys=True) + "\n").encode("utf-8")
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_bytes(raw)
        _fsync_file_and_dir(tmp, self.fsync_commits)
        os.replace(tmp, self.state_file)
        self.metrics.os_write_bytes += len(raw)

    def _ac_path(self, action_key: str) -> Path:
        shard = self.ac_dir / action_key[:2]
        shard.mkdir(parents=True, exist_ok=True)
        return shard / f"{action_key}.ac"

    def _write_ac_file(self, entry: ActionEntry) -> None:
        body = json.dumps(
            {
                "action_key": entry.action_key,
                "manifest_digest": entry.manifest_digest,
                "blob_digests": list(entry.blob_digests),
                "fence_token": entry.fence_token,
                "epoch_generation": entry.epoch_generation,
            },
            sort_keys=True,
        ).encode("utf-8")
        framed = _crc32_hex(body).encode("ascii") + b"\n" + body
        dest = self._ac_path(entry.action_key)
        tmp = dest.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(framed)
        os.chmod(tmp, 0o444)
        _fsync_file_and_dir(tmp, self.fsync_commits)
        if dest.exists():
            os.chmod(dest, 0o644)
        os.replace(tmp, dest)
        self.metrics.os_write_bytes += len(framed)

    def lookup(self, action_key: str) -> ActionEntry | None:
        self.metrics.lookup_calls += 1
        path = self.ac_dir / action_key[:2] / f"{action_key}.ac"
        if not path.is_file():
            return None
        raw = path.read_bytes()
        self.metrics.os_read_bytes += len(raw)
        nl = raw.find(b"\n")
        if nl != 8:
            return None
        crc_expected = raw[:8].decode("ascii", errors="replace")
        body = raw[9:]
        if _crc32_hex(body) != crc_expected:
            return None
        obj = json.loads(body.decode("utf-8"))
        for b_dig in obj["blob_digests"]:
            if not self.has_cas_blob(b_dig):
                return None
        self.metrics.lookup_hits += 1
        return ActionEntry(
            action_key=obj["action_key"],
            manifest_digest=obj["manifest_digest"],
            blob_digests=tuple(obj["blob_digests"]),
            fence_token=int(obj["fence_token"]),
            epoch_generation=int(obj["epoch_generation"]),
        )

    def acquire_lease(
        self,
        action_key: str,
        producer_id: str,
        now_ms: int,
        ttl_ms: int = 30_000,
    ) -> LeaseToken:
        with FileFlockGuard(self.lock_file, self.metrics):
            st = self._load_meta_state()
            fence = int(st["next_fence"])
            st["next_fence"] = fence + 1
            gen = int(st["current_generation"])
            lease_id = fence
            st["key_fences"][action_key] = fence
            st["active_leases"][str(lease_id)] = {
                "action_key": action_key,
                "producer_id": producer_id,
                "fence_token": fence,
                "epoch_generation": gen,
                "expires_at_ms": now_ms + ttl_ms,
            }
            self._save_meta_state(st)
            return LeaseToken(
                action_key=action_key,
                producer_id=producer_id,
                lease_id=lease_id,
                fence_token=fence,
                epoch_generation=gen,
                expires_at_ms=now_ms + ttl_ms,
            )

    def publish(
        self,
        lease: LeaseToken,
        manifest_digest: str,
        blob_digests: list[str],
        now_ms: int,
        *,
        kill_point: str | None = None,
    ) -> ActionEntry:
        # Stage 1: Write staged manifest outside visible AC index.
        staged_manifest = self.staging_dir / f"{lease.action_key}.{lease.fence_token}.manifest.json"
        m_bytes = json.dumps(
            {
                "action_key": lease.action_key,
                "manifest_digest": manifest_digest,
                "blob_digests": blob_digests,
                "fence_token": lease.fence_token,
                "epoch_generation": lease.epoch_generation,
            },
            sort_keys=True,
        ).encode("utf-8")
        staged_manifest.write_bytes(m_bytes)
        self.metrics.os_write_bytes += len(m_bytes)

        if kill_point == KILL_AFTER_MANIFEST_WRITTEN:
            raise SimulatedKillPointCrash("Killed after staging manifest before commit journal")

        with FileFlockGuard(self.lock_file, self.metrics):
            st = self._load_meta_state()
            latest_key_fence = int(st["key_fences"].get(lease.action_key, 0))
            retired_gen = int(st["retired_generation"])
            lease_rec = st["active_leases"].get(str(lease.lease_id))

            # Enforce generation retirement + active lease + monotonic fence (never file existence alone).
            if (
                lease_rec is None
                or lease.epoch_generation <= retired_gen
                or lease.expires_at_ms < now_ms
                or lease.fence_token < latest_key_fence
            ):
                self.metrics.fencing_rejections += 1
                staged_manifest.unlink(missing_ok=True)
                if kill_point == KILL_AT_FENCING_REJECTED:
                    raise SimulatedKillPointCrash("Killed immediately at fencing rejection")
                raise StaleFenceRejectedError(
                    f"Rejected stale/expired lease fence={lease.fence_token} gen={lease.epoch_generation} retired={retired_gen}"
                )

            for b_dig in blob_digests:
                if not self.has_cas_blob(b_dig):
                    self.metrics.fencing_rejections += 1
                    staged_manifest.unlink(missing_ok=True)
                    raise StaleFenceRejectedError(f"Missing verified CAS blob {b_dig}")

            # Append trusted commit record to commit_journal.log BEFORE making AC visible.
            j_obj = {
                "op": "COMMIT_AC",
                "action_key": lease.action_key,
                "manifest_digest": manifest_digest,
                "blob_digests": blob_digests,
                "fence_token": lease.fence_token,
                "epoch_generation": lease.epoch_generation,
            }
            j_body = json.dumps(j_obj, sort_keys=True).encode("utf-8")
            j_line = _crc32_hex(j_body).encode("ascii") + b"\t" + j_body + b"\n"
            with self.journal_file.open("ab") as jfh:
                jfh.write(j_line)
                jfh.flush()
                if self.fsync_commits:
                    os.fsync(jfh.fileno())
            self.metrics.os_write_bytes += len(j_line)

            if kill_point == KILL_AFTER_COMMIT_JOURNAL:
                raise SimulatedKillPointCrash("Killed after commit journal persisted, before AC visible")

            entry = ActionEntry(
                action_key=lease.action_key,
                manifest_digest=manifest_digest,
                blob_digests=tuple(blob_digests),
                fence_token=lease.fence_token,
                epoch_generation=lease.epoch_generation,
            )
            self._write_ac_file(entry)
            staged_manifest.unlink(missing_ok=True)

            if kill_point == KILL_AFTER_AC_VISIBLE:
                raise SimulatedKillPointCrash("Killed after AC visible before lease cleanup")

            st["active_leases"].pop(str(lease.lease_id), None)
            self._save_meta_state(st)
            self.metrics.publish_commits += 1
            return entry

    def recover(self) -> dict[str, int]:
        t0 = time.perf_counter_ns()
        replayed = 0
        quarantined = 0
        with FileFlockGuard(self.lock_file, self.metrics):
            st = self._load_meta_state()
            retired_gen = int(st["retired_generation"])
            # 1. Quarantine and purge any orphan staged manifests — NEVER resurrect them!
            for orphan in list(self.staging_dir.glob("*.manifest.json")):
                orphan.unlink(missing_ok=True)
                quarantined += 1
                self.metrics.orphan_manifests_quarantined += 1

            # 2. Replay only CRC-valid, non-retired commit_journal records whose blobs exist.
            if self.journal_file.is_file():
                raw_lines = self.journal_file.read_bytes().splitlines()
                self.metrics.os_read_bytes += sum(len(x) + 1 for x in raw_lines)
                for line in raw_lines:
                    if b"\t" not in line:
                        continue
                    crc_part, body = line.split(b"\t", 1)
                    if _crc32_hex(body) != crc_part.decode("ascii", errors="replace"):
                        continue
                    rec = json.loads(body.decode("utf-8"))
                    if rec.get("op") != "COMMIT_AC":
                        continue
                    if int(rec["epoch_generation"]) <= retired_gen:
                        continue
                    if all(self.has_cas_blob(b) for b in rec["blob_digests"]):
                        cur = self.lookup(rec["action_key"])
                        if cur is None or cur.fence_token < int(rec["fence_token"]):
                            self._write_ac_file(
                                ActionEntry(
                                    action_key=rec["action_key"],
                                    manifest_digest=rec["manifest_digest"],
                                    blob_digests=tuple(rec["blob_digests"]),
                                    fence_token=int(rec["fence_token"]),
                                    epoch_generation=int(rec["epoch_generation"]),
                                )
                            )
                            replayed += 1
            st["active_leases"] = {}
            self._save_meta_state(st)
        self.metrics.recovery_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return {"replayed_commits": replayed, "quarantined_orphan_manifests": quarantined}

    def retire_and_gc(self, now_ms: int) -> dict[str, int]:
        with FileFlockGuard(self.lock_file, self.metrics):
            st = self._load_meta_state()
            # Expire timed-out leases and advance generation atomically inside one lock transaction!
            expired_ids = [
                lid for lid, lrec in st["active_leases"].items() if int(lrec["expires_at_ms"]) < now_ms
            ]
            for lid in expired_ids:
                del st["active_leases"][lid]

            if expired_ids or not st["active_leases"]:
                st["retired_generation"] = int(st["current_generation"])
                st["current_generation"] = int(st["current_generation"]) + 1

            # Collect live blob roots from visible AC entries + remaining active non-expired leases.
            live_blobs: set[str] = set()
            for ac_file in self.ac_dir.rglob("*.ac"):
                raw = ac_file.read_bytes()
                nl = raw.find(b"\n")
                if nl == 8 and _crc32_hex(raw[9:]) == raw[:8].decode("ascii", errors="replace"):
                    obj = json.loads(raw[9:].decode("utf-8"))
                    live_blobs.update(obj["blob_digests"])

            swept_blobs = 0
            if not st["active_leases"]:
                for blob_file in self.cas_dir.rglob("*"):
                    if blob_file.is_file() and not blob_file.name.endswith(".tmp"):
                        if blob_file.name not in live_blobs:
                            os.chmod(blob_file, 0o644)
                            blob_file.unlink(missing_ok=True)
                            swept_blobs += 1

            self._save_meta_state(st)
            return {"expired_leases": len(expired_ids), "swept_blobs": swept_blobs}


class SealedSegmentTxLogAdapter(BaseCacheIndexAdapter):
    """Candidate B: Append-only CRC32 tx log + sealed immutable segments + snapshot index."""

    adapter_id = "B_sealed_segment_tx_log"

    def __init__(
        self,
        root_dir: Path,
        *,
        fsync_commits: bool = True,
        is_network_fs: bool = False,
        segment_seal_threshold: int = 32,
    ) -> None:
        super().__init__(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
        self.seg_dir = root_dir / "segments"
        self.seg_dir.mkdir(parents=True, exist_ok=True)
        self.lock_file = root_dir / "locks" / "seg_tx.lock"
        self.tx_log_file = root_dir / "tx_journal.log"
        self.snapshot_file = root_dir / "snapshot_index.json"
        self.segment_seal_threshold = segment_seal_threshold
        if not self.snapshot_file.exists():
            self._write_snapshot(
                {
                    "next_fence": 1,
                    "current_generation": 1,
                    "retired_generation": 0,
                    "key_fences": {},
                    "active_leases": {},
                    "segments": [],
                    "inline_entries": {},
                }
            )

    def _read_snapshot(self) -> dict[str, Any]:
        raw = self.snapshot_file.read_bytes()
        self.metrics.os_read_bytes += len(raw)
        snap = json.loads(raw.decode("utf-8"))
        # Replay tail of tx_journal.log not yet compacted into snapshot.
        if self.tx_log_file.is_file():
            t_bytes = self.tx_log_file.read_bytes()
            self.metrics.os_read_bytes += len(t_bytes)
            for line in t_bytes.splitlines():
                if b"\t" not in line:
                    continue
                crc_s, body = line.split(b"\t", 1)
                if _crc32_hex(body) != crc_s.decode("ascii", errors="replace"):
                    continue
                ev = json.loads(body.decode("utf-8"))
                op = ev["op"]
                if op == "LEASE":
                    snap["next_fence"] = max(int(snap["next_fence"]), int(ev["fence_token"]) + 1)
                    snap["key_fences"][ev["action_key"]] = int(ev["fence_token"])
                    snap["active_leases"][str(ev["lease_id"])] = ev["lease"]
                elif op == "COMMIT":
                    if int(ev["epoch_generation"]) > int(snap["retired_generation"]):
                        snap["inline_entries"][ev["action_key"]] = ev["entry"]
                        snap["active_leases"].pop(str(ev["lease_id"]), None)
        return snap

    def _write_snapshot(self, snap: dict[str, Any]) -> None:
        raw = (json.dumps(snap, sort_keys=True) + "\n").encode("utf-8")
        tmp = self.snapshot_file.with_suffix(".tmp")
        tmp.write_bytes(raw)
        _fsync_file_and_dir(tmp, self.fsync_commits)
        os.replace(tmp, self.snapshot_file)
        self.metrics.os_write_bytes += len(raw)
        if self.tx_log_file.exists():
            self.tx_log_file.write_bytes(b"")

    def _append_tx(self, ev: dict[str, Any]) -> None:
        body = json.dumps(ev, sort_keys=True).encode("utf-8")
        line = _crc32_hex(body).encode("ascii") + b"\t" + body + b"\n"
        with self.tx_log_file.open("ab") as fh:
            fh.write(line)
            fh.flush()
            if self.fsync_commits:
                os.fsync(fh.fileno())
        self.metrics.os_write_bytes += len(line)

    def _maybe_seal_segment(self, snap: dict[str, Any]) -> None:
        if len(snap["inline_entries"]) < self.segment_seal_threshold:
            return
        seg_id = f"seg_{len(snap['segments']):05d}.json"
        seg_path = self.seg_dir / seg_id
        seg_bytes = (json.dumps(snap["inline_entries"], sort_keys=True) + "\n").encode("utf-8")
        tmp = seg_path.with_suffix(".tmp")
        tmp.write_bytes(seg_bytes)
        os.chmod(tmp, 0o444)
        _fsync_file_and_dir(tmp, self.fsync_commits)
        os.replace(tmp, seg_path)
        self.metrics.os_write_bytes += len(seg_bytes)
        snap["segments"].append(seg_id)
        snap["inline_entries"] = {}
        self._write_snapshot(snap)

    def lookup(self, action_key: str) -> ActionEntry | None:
        self.metrics.lookup_calls += 1
        with FileFlockGuard(self.lock_file, self.metrics):
            snap = self._read_snapshot()
            rec = snap["inline_entries"].get(action_key)
            if rec is None:
                for seg_name in reversed(snap["segments"]):
                    seg_raw = (self.seg_dir / seg_name).read_bytes()
                    self.metrics.os_read_bytes += len(seg_raw)
                    seg_map = json.loads(seg_raw.decode("utf-8"))
                    if action_key in seg_map:
                        rec = seg_map[action_key]
                        break
            if rec is None:
                return None
            if not all(self.has_cas_blob(b) for b in rec["blob_digests"]):
                return None
            self.metrics.lookup_hits += 1
            return ActionEntry(
                action_key=rec["action_key"],
                manifest_digest=rec["manifest_digest"],
                blob_digests=tuple(rec["blob_digests"]),
                fence_token=int(rec["fence_token"]),
                epoch_generation=int(rec["epoch_generation"]),
            )

    def acquire_lease(
        self,
        action_key: str,
        producer_id: str,
        now_ms: int,
        ttl_ms: int = 30_000,
    ) -> LeaseToken:
        with FileFlockGuard(self.lock_file, self.metrics):
            snap = self._read_snapshot()
            fence = int(snap["next_fence"])
            gen = int(snap["current_generation"])
            lease_dict = {
                "action_key": action_key,
                "producer_id": producer_id,
                "fence_token": fence,
                "epoch_generation": gen,
                "expires_at_ms": now_ms + ttl_ms,
            }
            self._append_tx(
                {
                    "op": "LEASE",
                    "action_key": action_key,
                    "lease_id": fence,
                    "fence_token": fence,
                    "lease": lease_dict,
                }
            )
            return LeaseToken(
                action_key=action_key,
                producer_id=producer_id,
                lease_id=fence,
                fence_token=fence,
                epoch_generation=gen,
                expires_at_ms=now_ms + ttl_ms,
            )

    def publish(
        self,
        lease: LeaseToken,
        manifest_digest: str,
        blob_digests: list[str],
        now_ms: int,
        *,
        kill_point: str | None = None,
    ) -> ActionEntry:
        staged = self.staging_dir / f"{lease.action_key}.{lease.fence_token}.manifest.json"
        s_bytes = json.dumps({"action_key": lease.action_key, "manifest_digest": manifest_digest}).encode("utf-8")
        staged.write_bytes(s_bytes)
        self.metrics.os_write_bytes += len(s_bytes)

        if kill_point == KILL_AFTER_MANIFEST_WRITTEN:
            raise SimulatedKillPointCrash("Killed after staged manifest in B")

        with FileFlockGuard(self.lock_file, self.metrics):
            snap = self._read_snapshot()
            latest_fence = int(snap["key_fences"].get(lease.action_key, 0))
            retired_gen = int(snap["retired_generation"])
            lease_rec = snap["active_leases"].get(str(lease.lease_id))
            if (
                lease_rec is None
                or lease.epoch_generation <= retired_gen
                or lease.expires_at_ms < now_ms
                or lease.fence_token < latest_fence
                or not all(self.has_cas_blob(b) for b in blob_digests)
            ):
                self.metrics.fencing_rejections += 1
                staged.unlink(missing_ok=True)
                if kill_point == KILL_AT_FENCING_REJECTED:
                    raise SimulatedKillPointCrash("Killed at fencing rejection in B")
                raise StaleFenceRejectedError("Rejected stale/retired publish in B")

            entry_dict = {
                "action_key": lease.action_key,
                "manifest_digest": manifest_digest,
                "blob_digests": blob_digests,
                "fence_token": lease.fence_token,
                "epoch_generation": lease.epoch_generation,
            }
            self._append_tx(
                {
                    "op": "COMMIT",
                    "action_key": lease.action_key,
                    "lease_id": lease.lease_id,
                    "epoch_generation": lease.epoch_generation,
                    "entry": entry_dict,
                }
            )
            staged.unlink(missing_ok=True)
            if kill_point == KILL_AFTER_COMMIT_JOURNAL:
                raise SimulatedKillPointCrash("Killed after tx_journal commit in B")

            snap["inline_entries"][lease.action_key] = entry_dict
            snap["active_leases"].pop(str(lease.lease_id), None)
            self._maybe_seal_segment(snap)
            if kill_point == KILL_AFTER_AC_VISIBLE:
                raise SimulatedKillPointCrash("Killed after segment/snapshot update in B")

            self.metrics.publish_commits += 1
            return ActionEntry(
                action_key=lease.action_key,
                manifest_digest=manifest_digest,
                blob_digests=tuple(blob_digests),
                fence_token=lease.fence_token,
                epoch_generation=lease.epoch_generation,
            )

    def recover(self) -> dict[str, int]:
        t0 = time.perf_counter_ns()
        quarantined = 0
        with FileFlockGuard(self.lock_file, self.metrics):
            for orphan in list(self.staging_dir.glob("*.manifest.json")):
                orphan.unlink(missing_ok=True)
                quarantined += 1
                self.metrics.orphan_manifests_quarantined += 1
            snap = self._read_snapshot()
            snap["active_leases"] = {}
            self._write_snapshot(snap)
        self.metrics.recovery_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return {"replayed_commits": len(snap["inline_entries"]), "quarantined_orphan_manifests": quarantined}

    def retire_and_gc(self, now_ms: int) -> dict[str, int]:
        with FileFlockGuard(self.lock_file, self.metrics):
            snap = self._read_snapshot()
            expired = [
                lid for lid, lrec in snap["active_leases"].items() if int(lrec["expires_at_ms"]) < now_ms
            ]
            for lid in expired:
                del snap["active_leases"][lid]
            if expired or not snap["active_leases"]:
                snap["retired_generation"] = int(snap["current_generation"])
                snap["current_generation"] = int(snap["current_generation"]) + 1

            live_blobs: set[str] = set()
            for rec in snap["inline_entries"].values():
                live_blobs.update(rec["blob_digests"])
            for seg_name in snap["segments"]:
                seg_map = json.loads((self.seg_dir / seg_name).read_text(encoding="utf-8"))
                for rec in seg_map.values():
                    live_blobs.update(rec["blob_digests"])

            swept = 0
            if not snap["active_leases"]:
                for bf in self.cas_dir.rglob("*"):
                    if bf.is_file() and not bf.name.endswith(".tmp") and bf.name not in live_blobs:
                        os.chmod(bf, 0o644)
                        bf.unlink(missing_ok=True)
                        swept += 1

            self._write_snapshot(snap)
            return {"expired_leases": len(expired), "swept_blobs": swept}


class LocalSqliteWalIndexAdapter(BaseCacheIndexAdapter):
    """Candidate C: Local SQLite3 WAL index (explicitly prohibited on network filesystems)."""

    adapter_id = "C_local_sqlite_wal"

    def __init__(self, root_dir: Path, *, fsync_commits: bool = True, is_network_fs: bool = False) -> None:
        if is_network_fs:
            raise ValueError("SQLite WAL mode is strictly prohibited on network/remote filesystems (01 section F-04)")
        super().__init__(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
        self.db_path = root_dir / "cache_index.sqlite3"
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        t0 = time.perf_counter_ns()
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(f"PRAGMA synchronous={'FULL' if self.fsync_commits else 'NORMAL'};")
        conn.execute("PRAGMA busy_timeout=30000;")
        self.metrics.lock_wait_ns += time.perf_counter_ns() - t0
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v INTEGER NOT NULL);"
            )
            conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('next_fence', 1);")
            conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('current_generation', 1);")
            conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('retired_generation', 0);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS key_fences (
                    action_key TEXT PRIMARY KEY,
                    fence_token INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    lease_id INTEGER PRIMARY KEY,
                    action_key TEXT NOT NULL,
                    producer_id TEXT NOT NULL,
                    fence_token INTEGER NOT NULL,
                    epoch_generation INTEGER NOT NULL,
                    expires_at_ms INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ac_entries (
                    action_key TEXT PRIMARY KEY,
                    manifest_digest TEXT NOT NULL,
                    blob_digests_json TEXT NOT NULL,
                    fence_token INTEGER NOT NULL,
                    epoch_generation INTEGER NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")
        finally:
            conn.close()

    def lookup(self, action_key: str) -> ActionEntry | None:
        self.metrics.lookup_calls += 1
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT manifest_digest, blob_digests_json, fence_token, epoch_generation FROM ac_entries WHERE action_key = ?;",
                (action_key,),
            ).fetchone()
            if row is None:
                return None
            blobs = tuple(json.loads(row[1]))
            if not all(self.has_cas_blob(b) for b in blobs):
                return None
            self.metrics.lookup_hits += 1
            self.metrics.os_read_bytes += len(row[0]) + len(row[1]) + 32
            return ActionEntry(
                action_key=action_key,
                manifest_digest=row[0],
                blob_digests=blobs,
                fence_token=int(row[2]),
                epoch_generation=int(row[3]),
            )
        finally:
            conn.close()

    def acquire_lease(
        self,
        action_key: str,
        producer_id: str,
        now_ms: int,
        ttl_ms: int = 30_000,
    ) -> LeaseToken:
        conn = self._connect()
        try:
            t0 = time.perf_counter_ns()
            conn.execute("BEGIN IMMEDIATE;")
            self.metrics.lock_wait_ns += time.perf_counter_ns() - t0
            fence = int(conn.execute("SELECT v FROM meta WHERE k='next_fence';").fetchone()[0])
            gen = int(conn.execute("SELECT v FROM meta WHERE k='current_generation';").fetchone()[0])
            conn.execute("UPDATE meta SET v = ? WHERE k='next_fence';", (fence + 1,))
            conn.execute(
                "INSERT OR REPLACE INTO key_fences(action_key, fence_token) VALUES (?, ?);",
                (action_key, fence),
            )
            conn.execute(
                "INSERT INTO leases(lease_id, action_key, producer_id, fence_token, epoch_generation, expires_at_ms) VALUES (?, ?, ?, ?, ?, ?);",
                (fence, action_key, producer_id, fence, gen, now_ms + ttl_ms),
            )
            conn.execute("COMMIT;")
            self.metrics.os_write_bytes += 128
            return LeaseToken(
                action_key=action_key,
                producer_id=producer_id,
                lease_id=fence,
                fence_token=fence,
                epoch_generation=gen,
                expires_at_ms=now_ms + ttl_ms,
            )
        finally:
            conn.close()

    def publish(
        self,
        lease: LeaseToken,
        manifest_digest: str,
        blob_digests: list[str],
        now_ms: int,
        *,
        kill_point: str | None = None,
    ) -> ActionEntry:
        staged = self.staging_dir / f"{lease.action_key}.{lease.fence_token}.manifest.json"
        staged.write_bytes(b"{}")
        if kill_point == KILL_AFTER_MANIFEST_WRITTEN:
            raise SimulatedKillPointCrash("Killed after staged manifest in SQLite C")

        conn = self._connect()
        try:
            t0 = time.perf_counter_ns()
            conn.execute("BEGIN IMMEDIATE;")
            self.metrics.lock_wait_ns += time.perf_counter_ns() - t0
            retired_gen = int(conn.execute("SELECT v FROM meta WHERE k='retired_generation';").fetchone()[0])
            kf_row = conn.execute(
                "SELECT fence_token FROM key_fences WHERE action_key = ?;", (lease.action_key,)
            ).fetchone()
            latest_fence = int(kf_row[0]) if kf_row else 0
            l_row = conn.execute(
                "SELECT expires_at_ms FROM leases WHERE lease_id = ?;", (lease.lease_id,)
            ).fetchone()
            if (
                l_row is None
                or lease.epoch_generation <= retired_gen
                or int(l_row[0]) < now_ms
                or lease.fence_token < latest_fence
                or not all(self.has_cas_blob(b) for b in blob_digests)
            ):
                conn.execute("ROLLBACK;")
                self.metrics.fencing_rejections += 1
                staged.unlink(missing_ok=True)
                if kill_point == KILL_AT_FENCING_REJECTED:
                    raise SimulatedKillPointCrash("Killed at fencing reject in SQLite C")
                raise StaleFenceRejectedError("Rejected stale/retired publish in SQLite C")

            blobs_json = json.dumps(blob_digests)
            conn.execute(
                "INSERT OR REPLACE INTO ac_entries(action_key, manifest_digest, blob_digests_json, fence_token, epoch_generation) VALUES (?, ?, ?, ?, ?);",
                (lease.action_key, manifest_digest, blobs_json, lease.fence_token, lease.epoch_generation),
            )
            conn.execute("DELETE FROM leases WHERE lease_id = ?;", (lease.lease_id,))
            conn.execute("COMMIT;")
            staged.unlink(missing_ok=True)
            self.metrics.os_write_bytes += len(blobs_json) + len(manifest_digest) + 96
            self.metrics.publish_commits += 1

            if kill_point in {KILL_AFTER_COMMIT_JOURNAL, KILL_AFTER_AC_VISIBLE}:
                raise SimulatedKillPointCrash("Killed immediately after SQLite WAL commit")

            return ActionEntry(
                action_key=lease.action_key,
                manifest_digest=manifest_digest,
                blob_digests=tuple(blob_digests),
                fence_token=lease.fence_token,
                epoch_generation=lease.epoch_generation,
            )
        finally:
            conn.close()

    def recover(self) -> dict[str, int]:
        t0 = time.perf_counter_ns()
        quarantined = 0
        for orphan in list(self.staging_dir.glob("*.manifest.json")):
            orphan.unlink(missing_ok=True)
            quarantined += 1
            self.metrics.orphan_manifests_quarantined += 1
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM leases;")
            cnt = int(conn.execute("SELECT COUNT(*) FROM ac_entries;").fetchone()[0])
            conn.execute("COMMIT;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            conn.close()
        self.metrics.recovery_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        return {"replayed_commits": cnt, "quarantined_orphan_manifests": quarantined}

    def retire_and_gc(self, now_ms: int) -> dict[str, int]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur_expired = conn.execute("DELETE FROM leases WHERE expires_at_ms < ?;", (now_ms,)).rowcount
            rem = int(conn.execute("SELECT COUNT(*) FROM leases;").fetchone()[0])
            if cur_expired > 0 or rem == 0:
                cur_gen = int(conn.execute("SELECT v FROM meta WHERE k='current_generation';").fetchone()[0])
                conn.execute("UPDATE meta SET v = ? WHERE k='retired_generation';", (cur_gen,))
                conn.execute("UPDATE meta SET v = ? WHERE k='current_generation';", (cur_gen + 1,))
            live_blobs: set[str] = set()
            for (b_json,) in conn.execute("SELECT blob_digests_json FROM ac_entries;"):
                live_blobs.update(json.loads(b_json))
            swept = 0
            if rem == 0:
                for bf in self.cas_dir.rglob("*"):
                    if bf.is_file() and not bf.name.endswith(".tmp") and bf.name not in live_blobs:
                        os.chmod(bf, 0o644)
                        bf.unlink(missing_ok=True)
                        swept += 1
            conn.execute("COMMIT;")
            return {"expired_leases": cur_expired, "swept_blobs": swept}
        finally:
            conn.close()


class UncoordinatedLooseNoFenceAdapter(BaseCacheIndexAdapter):
    """Diagnostic negative control X: loose atomic write without fencing token or GC lease generation."""

    adapter_id = "X_uncoordinated_loose_no_fence"

    def __init__(self, root_dir: Path, *, fsync_commits: bool = False, is_network_fs: bool = False) -> None:
        super().__init__(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
        self.ac_dir = root_dir / "ac"
        self.ac_dir.mkdir(parents=True, exist_ok=True)
        self._seq = 0

    def lookup(self, action_key: str) -> ActionEntry | None:
        p = self.ac_dir / f"{action_key}.json"
        if not p.is_file():
            return None
        obj = json.loads(p.read_text(encoding="utf-8"))
        return ActionEntry(
            action_key=action_key,
            manifest_digest=obj["manifest_digest"],
            blob_digests=tuple(obj["blob_digests"]),
            fence_token=obj["fence_token"],
            epoch_generation=1,
        )

    def acquire_lease(
        self,
        action_key: str,
        producer_id: str,
        now_ms: int,
        ttl_ms: int = 30_000,
    ) -> LeaseToken:
        self._seq += 1
        return LeaseToken(
            action_key=action_key,
            producer_id=producer_id,
            lease_id=self._seq,
            fence_token=self._seq,
            epoch_generation=1,
            expires_at_ms=now_ms + ttl_ms,
        )

    def publish(
        self,
        lease: LeaseToken,
        manifest_digest: str,
        blob_digests: list[str],
        now_ms: int,
        *,
        kill_point: str | None = None,
    ) -> ActionEntry:
        # Flaw: blindly writes AC entry without checking generation retirement or monotonic key fence!
        dest = self.ac_dir / f"{lease.action_key}.json"
        dest.write_text(
            json.dumps(
                {
                    "action_key": lease.action_key,
                    "manifest_digest": manifest_digest,
                    "blob_digests": blob_digests,
                    "fence_token": lease.fence_token,
                }
            ),
            encoding="utf-8",
        )
        return ActionEntry(
            action_key=lease.action_key,
            manifest_digest=manifest_digest,
            blob_digests=tuple(blob_digests),
            fence_token=lease.fence_token,
            epoch_generation=1,
        )

    def recover(self) -> dict[str, int]:
        return {"replayed_commits": 0, "quarantined_orphan_manifests": 0}

    def retire_and_gc(self, now_ms: int) -> dict[str, int]:
        live_blobs: set[str] = set()
        for f in self.ac_dir.glob("*.json"):
            live_blobs.update(json.loads(f.read_text(encoding="utf-8"))["blob_digests"])
        swept = 0
        for bf in self.cas_dir.rglob("*"):
            if bf.is_file() and bf.name not in live_blobs:
                os.chmod(bf, 0o644)
                bf.unlink(missing_ok=True)
                swept += 1
        return {"expired_leases": 0, "swept_blobs": swept}


def create_index_adapter(
    adapter_id: str,
    root_dir: Path,
    *,
    fsync_commits: bool = True,
    is_network_fs: bool = False,
) -> BaseCacheIndexAdapter:
    if adapter_id == "A_loose_index_recoverable":
        return LooseRecoverableIndexAdapter(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
    if adapter_id == "B_sealed_segment_tx_log":
        return SealedSegmentTxLogAdapter(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
    if adapter_id == "C_local_sqlite_wal":
        return LocalSqliteWalIndexAdapter(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
    if adapter_id == "X_uncoordinated_loose_no_fence":
        return UncoordinatedLooseNoFenceAdapter(root_dir, fsync_commits=fsync_commits, is_network_fs=is_network_fs)
    raise ValueError(f"Unknown F-04 adapter_id '{adapter_id}'")
