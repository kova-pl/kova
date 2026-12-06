#!/usr/bin/env python3
"""Loose CAS, batched loose CAS, sealed uncompressed .kpack, and chunk-compressed .kpack engines for F-05.

Anchors on Kovar's GlobalCacheLayout (include/keel/build/global_cache.hpp:40-46) where
build metadata (.bmeta, .ac, .cgu manifests: 512 B - 4 KiB) and compiled objects
(.o, .dwo: 32 KiB - 192 KiB) coexist across multiple developer/CI worktrees.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
from typing import Any
import zlib


KPACK_MAGIC = b"KPK1"
KIDX_MAGIC = b"KIX1"


@dataclass(frozen=True)
class ArtifactSample:
    logical_name: str
    kind: str  # "bmeta" | "cgu_index" | "object_o" | "debug_dwo"
    needs_os_filepath_for_linker: bool
    payload: bytes
    sha256_hex: str


@dataclass
class CasOpTelemetry:
    logical_bytes_written: int = 0
    logical_bytes_read: int = 0
    allocated_disk_bytes: int = 0
    inode_count: int = 0
    lookup_count: int = 0
    materialized_worktree_files: int = 0
    pack_seal_ms: float = 0.0
    gc_sweep_ms: float = 0.0


def make_artifact_sample(logical_name: str, kind: str, payload: bytes) -> ArtifactSample:
    needs_path = kind in {"object_o", "debug_dwo"}
    return ArtifactSample(
        logical_name=logical_name,
        kind=kind,
        needs_os_filepath_for_linker=needs_path,
        payload=payload,
        sha256_hex=hashlib.sha256(payload).hexdigest(),
    )


def measure_tree_disk_and_inodes(*roots: Path) -> tuple[int, int]:
    """Deduplicate hardlinked (st_dev, st_ino) across CAS and multiple worktrees."""
    seen: set[tuple[int, int]] = set()
    alloc_bytes = 0
    for root in roots:
        if not root.exists():
            continue
        for r_str, _dirs, files in os.walk(root):
            for fname in files:
                fp = Path(r_str) / fname
                try:
                    st = os.lstat(fp)
                except FileNotFoundError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key not in seen:
                    seen.add(key)
                    alloc_bytes += st.st_blocks * 512
    return alloc_bytes, len(seen)


class BaseCasStore:
    """Common interface for loose and packed CAS stores."""

    candidate_id: str = "base"

    def __init__(self, cas_root: Path) -> None:
        self.cas_root = cas_root
        self.cas_root.mkdir(parents=True, exist_ok=True)
        self.telemetry = CasOpTelemetry()

    def put_batch(self, items: list[ArtifactSample]) -> None:
        raise NotImplementedError

    def seal_cold_packs_if_supported(self) -> None:
        """Compact eligible blobs into read-only .kpack segments when enabled."""

    def read_blob(self, digest: str) -> bytes | None:
        raise NotImplementedError

    def materialize_to_worktree(self, items: list[ArtifactSample], worktree_out: Path) -> dict[str, bytes]:
        """Materialize linker-required files (.o/.dwo) to worktree_out and load in-memory metadata (.bmeta)."""
        raise NotImplementedError

    def gc_unreferenced(self, live_digests: set[str]) -> int:
        raise NotImplementedError


class LooseCasHardlinkStore(BaseCasStore):
    """Candidate A: Existing Kovar loose CAS (cas/<2>/<digest>) + hardlink worktree materialization."""

    candidate_id = "A_loose_cas_hardlink"

    def _blob_path(self, digest: str) -> Path:
        shard = self.cas_root / "cas" / digest[:2]
        shard.mkdir(parents=True, exist_ok=True)
        return shard / digest

    def put_batch(self, items: list[ArtifactSample]) -> None:
        for item in items:
            dest = self._blob_path(item.sha256_hex)
            if not dest.exists():
                tmp = dest.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_bytes(item.payload)
                os.chmod(tmp, 0o444)
                os.replace(tmp, dest)
                self.telemetry.logical_bytes_written += len(item.payload)

    def read_blob(self, digest: str) -> bytes | None:
        self.telemetry.lookup_count += 1
        p = self.cas_root / "cas" / digest[:2] / digest
        if not p.is_file():
            return None
        raw = p.read_bytes()
        self.telemetry.logical_bytes_read += len(raw)
        if hashlib.sha256(raw).hexdigest() != digest:
            return None
        return raw

    def materialize_to_worktree(self, items: list[ArtifactSample], worktree_out: Path) -> dict[str, bytes]:
        worktree_out.mkdir(parents=True, exist_ok=True)
        in_memory_meta: dict[str, bytes] = {}
        for item in items:
            if item.needs_os_filepath_for_linker:
                src = self._blob_path(item.sha256_hex)
                if not src.is_file():
                    raise FileNotFoundError(f"Missing loose CAS blob {item.sha256_hex}")
                dst = worktree_out / item.logical_name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    os.chmod(dst, 0o644)
                    dst.unlink()
                os.link(src, dst)
                self.telemetry.materialized_worktree_files += 1
            else:
                data = self.read_blob(item.sha256_hex)
                if data is None:
                    raise ValueError(f"Corrupt or missing metadata blob {item.sha256_hex}")
                in_memory_meta[item.logical_name] = data
        return in_memory_meta

    def gc_unreferenced(self, live_digests: set[str]) -> int:
        swept = 0
        cas_sub = self.cas_root / "cas"
        if not cas_sub.exists():
            return 0
        for bf in cas_sub.rglob("*"):
            if bf.is_file() and not bf.name.endswith(".tmp") and bf.name not in live_digests:
                os.chmod(bf, 0o644)
                bf.unlink(missing_ok=True)
                swept += 1
        return swept


class LooseBatchPrefetchCasStore(LooseCasHardlinkStore):
    """Candidate D (Ablation): Loose CAS + sorted shard batch read without .kpack container."""

    candidate_id = "D_loose_batch_read"

    def materialize_to_worktree(self, items: list[ArtifactSample], worktree_out: Path) -> dict[str, bytes]:
        worktree_out.mkdir(parents=True, exist_ok=True)
        in_memory_meta: dict[str, bytes] = {}
        # Sort by shard prefix to improve directory locality before reading/linking.
        for item in sorted(items, key=lambda x: x.sha256_hex[:2]):
            if item.needs_os_filepath_for_linker:
                src = self._blob_path(item.sha256_hex)
                dst = worktree_out / item.logical_name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    os.chmod(dst, 0o644)
                    dst.unlink()
                os.link(src, dst)
                self.telemetry.materialized_worktree_files += 1
            else:
                data = self.read_blob(item.sha256_hex)
                if data is None:
                    raise ValueError(f"Missing blob {item.sha256_hex}")
                in_memory_meta[item.logical_name] = data
        return in_memory_meta


class SealedPackCasStore(BaseCasStore):
    """Candidates B & C: Hybrid Packed CAS (.kpack + binary .kidx) for non-linker-path or all blobs.

    Modes:
      - compress=False, pack_linker_objects=False -> B_hybrid_pack_meta_loose_obj
      - compress=True,  pack_linker_objects=False -> C_hybrid_zpack_meta_loose_obj
      - compress=True,  pack_linker_objects=True  -> E_full_zpack_all_blobs (forces copy-out for .o!)
    """

    def __init__(
        self,
        cas_root: Path,
        *,
        candidate_id: str,
        compress: bool,
        pack_linker_objects: bool,
    ) -> None:
        super().__init__(cas_root)
        self.candidate_id = candidate_id
        self.compress = compress
        self.pack_linker_objects = pack_linker_objects
        self.loose_dir = cas_root / "loose"
        self.packs_dir = cas_root / "packs"
        self.loose_dir.mkdir(parents=True, exist_ok=True)
        self.packs_dir.mkdir(parents=True, exist_ok=True)
        self._staging_digests: dict[str, Path] = {}
        self._pack_seq = 0
        # In-memory cached index tables keyed by pack_id: (sorted_digests, entries_list)
        self._loaded_indexes: dict[str, tuple[list[bytes], list[tuple[int, int, int, int]]]] = {}

    def _loose_path(self, digest: str) -> Path:
        shard = self.loose_dir / digest[:2]
        shard.mkdir(parents=True, exist_ok=True)
        return shard / digest

    def put_batch(self, items: list[ArtifactSample]) -> None:
        for item in items:
            # Hot writes land in loose staging first (zero online pack-rewrite stall!).
            lp = self._loose_path(item.sha256_hex)
            if not lp.exists() and self._locate_in_packs(item.sha256_hex) is None:
                tmp = lp.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_bytes(item.payload)
                os.chmod(tmp, 0o444)
                os.replace(tmp, lp)
                self.telemetry.logical_bytes_written += len(item.payload)
                if self.pack_linker_objects or not item.needs_os_filepath_for_linker:
                    self._staging_digests[item.sha256_hex] = lp

    def seal_cold_packs_if_supported(self) -> None:
        if not self._staging_digests:
            return
        self._pack_seq += 1
        pack_id = f"pack_{self._pack_seq:04d}"
        pack_path = self.packs_dir / f"{pack_id}.kpack"
        idx_path = self.packs_dir / f"{pack_id}.kidx"

        # Sort by digest so binary index supports O(log N) binary search!
        sorted_hex = sorted(self._staging_digests.keys())
        pack_tmp = pack_path.with_suffix(".tmp")
        idx_records: list[tuple[bytes, int, int, int, int]] = []

        with pack_tmp.open("wb") as pfh:
            pfh.write(KPACK_MAGIC + struct.pack("<I", 1 if self.compress else 0))
            offset = 8
            for d_hex in sorted_hex:
                lp = self._staging_digests[d_hex]
                if not lp.is_file():
                    continue
                raw = lp.read_bytes()
                stored = zlib.compress(raw, level=3) if self.compress else raw
                crc = zlib.crc32(stored) & 0xFFFFFFFF
                pfh.write(stored)
                idx_records.append((bytes.fromhex(d_hex), offset, len(stored), len(raw), crc))
                offset += len(stored)
                self.telemetry.logical_bytes_written += len(stored)

        os.chmod(pack_tmp, 0o444)
        os.replace(pack_tmp, pack_path)

        # Binary .kidx format: KIX1 (4B) + count (u32) + count * (32B sha256 + u64 off + u32 stored_len + u32 raw_len + u32 crc32)
        idx_tmp = idx_path.with_suffix(".tmp")
        with idx_tmp.open("wb") as ifh:
            ifh.write(KIDX_MAGIC + struct.pack("<I", len(idx_records)))
            for d_bin, off, s_len, r_len, crc in idx_records:
                ifh.write(d_bin + struct.pack("<QIII", off, s_len, r_len, crc))
        os.chmod(idx_tmp, 0o444)
        os.replace(idx_tmp, idx_path)

        # Remove packed staging loose files now that immutable .kpack + .kidx are published.
        for d_hex in sorted_hex:
            lp = self._staging_digests[d_hex]
            if lp.is_file():
                os.chmod(lp, 0o644)
                lp.unlink(missing_ok=True)
        self._staging_digests.clear()
        self._load_index_file(pack_id, idx_path)

    def _load_index_file(self, pack_id: str, idx_path: Path) -> bool:
        raw = idx_path.read_bytes()
        if len(raw) < 8 or raw[:4] != KIDX_MAGIC:
            return False
        (count,) = struct.unpack("<I", raw[4:8])
        rec_size = 32 + 20
        if len(raw) != 8 + count * rec_size:
            return False
        digests: list[bytes] = []
        meta: list[tuple[int, int, int, int]] = []
        pos = 8
        for _ in range(count):
            d_bin = raw[pos : pos + 32]
            off, s_len, r_len, crc = struct.unpack("<QIII", raw[pos + 32 : pos + 52])
            digests.append(d_bin)
            meta.append((off, s_len, r_len, crc))
            pos += rec_size
        self._loaded_indexes[pack_id] = (digests, meta)
        return True

    def _locate_in_packs(self, digest_hex: str) -> tuple[Path, int, int, int, int] | None:
        target = bytes.fromhex(digest_hex)
        for idx_path in sorted(self.packs_dir.glob("*.kidx")):
            pack_id = idx_path.stem
            if pack_id not in self._loaded_indexes:
                if not self._load_index_file(pack_id, idx_path):
                    continue
            digests, meta = self._loaded_indexes[pack_id]
            pos = bisect.bisect_left(digests, target)
            if pos < len(digests) and digests[pos] == target:
                pack_path = self.packs_dir / f"{pack_id}.kpack"
                if pack_path.is_file():
                    off, s_len, r_len, crc = meta[pos]
                    return pack_path, off, s_len, r_len, crc
        return None

    def read_blob(self, digest: str) -> bytes | None:
        self.telemetry.lookup_count += 1
        lp = self.loose_dir / digest[:2] / digest
        if lp.is_file():
            raw = lp.read_bytes()
            self.telemetry.logical_bytes_read += len(raw)
            return raw if hashlib.sha256(raw).hexdigest() == digest else None

        loc = self._locate_in_packs(digest)
        if loc is None:
            return None
        pack_path, off, s_len, r_len, crc = loc
        with pack_path.open("rb") as pfh:
            pfh.seek(off)
            stored = pfh.read(s_len)
        self.telemetry.logical_bytes_read += len(stored)
        if len(stored) != s_len or (zlib.crc32(stored) & 0xFFFFFFFF) != crc:
            return None
        try:
            raw = zlib.decompress(stored) if self.compress else stored
        except zlib.error:
            return None
        if len(raw) != r_len or hashlib.sha256(raw).hexdigest() != digest:
            return None
        return raw

    def materialize_to_worktree(self, items: list[ArtifactSample], worktree_out: Path) -> dict[str, bytes]:
        worktree_out.mkdir(parents=True, exist_ok=True)
        in_memory_meta: dict[str, bytes] = {}
        for item in items:
            if item.needs_os_filepath_for_linker:
                lp = self.loose_dir / item.sha256_hex[:2] / item.sha256_hex
                dst = worktree_out / item.logical_name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    os.chmod(dst, 0o644)
                    dst.unlink()
                if lp.is_file():
                    # Hybrid mode: linker objects remain hardlinkable zero-copy!
                    os.link(lp, dst)
                else:
                    # Full-pack mode: must unpack & copy bytes out to give LLD a real file path!
                    raw = self.read_blob(item.sha256_hex)
                    if raw is None:
                        raise ValueError(f"Corrupt or missing packed object {item.sha256_hex}")
                    dst.write_bytes(raw)
                    self.telemetry.logical_bytes_written += len(raw)
                self.telemetry.materialized_worktree_files += 1
            else:
                data = self.read_blob(item.sha256_hex)
                if data is None:
                    raise ValueError(f"Corrupt or missing packed metadata {item.sha256_hex}")
                in_memory_meta[item.logical_name] = data
        return in_memory_meta

    def gc_unreferenced(self, live_digests: set[str]) -> int:
        swept = 0
        # 1. Sweep unreferenced loose blobs.
        for bf in self.loose_dir.rglob("*"):
            if bf.is_file() and not bf.name.endswith(".tmp") and bf.name not in live_digests:
                os.chmod(bf, 0o644)
                bf.unlink(missing_ok=True)
                swept += 1

        # 2. Repack or drop sealed packs whose live ratio == 0; repack partially dead packs safely via new pack_id!
        for idx_path in list(self.packs_dir.glob("*.kidx")):
            pack_id = idx_path.stem
            if pack_id not in self._loaded_indexes:
                if not self._load_index_file(pack_id, idx_path):
                    continue
            digests, _meta = self._loaded_indexes[pack_id]
            hex_list = [d.hex() for d in digests]
            live_in_pack = [h for h in hex_list if h in live_digests]
            pack_path = self.packs_dir / f"{pack_id}.kpack"
            if not live_in_pack:
                for p in (idx_path, pack_path):
                    if p.exists():
                        os.chmod(p, 0o644)
                        p.unlink(missing_ok=True)
                self._loaded_indexes.pop(pack_id, None)
                swept += len(hex_list)
            elif len(live_in_pack) * 2 < len(hex_list):
                # Re-stage surviving blobs and retire dead >50% pack atomically.
                for h in live_in_pack:
                    raw = self.read_blob(h)
                    if raw is not None:
                        lp = self._loose_path(h)
                        lp.write_bytes(raw)
                        os.chmod(lp, 0o444)
                        self._staging_digests[h] = lp
                for p in (idx_path, pack_path):
                    if p.exists():
                        os.chmod(p, 0o644)
                        p.unlink(missing_ok=True)
                self._loaded_indexes.pop(pack_id, None)
                swept += len(hex_list) - len(live_in_pack)
                self.seal_cold_packs_if_supported()
        return swept


class AsyncGcZPackCasStore(SealedPackCasStore):
    """Candidate F (r2 incremental fixture): Zero-stall loose hot build path + offline GC zpack compaction.

    Hot `put_batch` writes loose read-only blobs and skips synchronous `seal_cold_packs_if_supported()`
    on the build critical path (eliminating the +35%~+72% online pack seal latency penalty), while
    `gc_unreferenced()` seals surviving cold metadata blobs into frame-compressed `.kpack + .kidx`.
    """

    def __init__(self, cas_root: Path) -> None:
        super().__init__(
            cas_root,
            candidate_id="F_hybrid_async_gc_zpack",
            compress=True,
            pack_linker_objects=False,
        )

    def seal_cold_packs_if_supported(self) -> None:
        # No-op on the hot build critical path! Compaction is deferred to offline GC sweep.
        return

    def gc_unreferenced(self, live_digests: set[str]) -> int:
        # Remove dead staging digests before sealing surviving cold metadata into .kpack
        for d_hex in list(self._staging_digests.keys()):
            if d_hex not in live_digests:
                self._staging_digests.pop(d_hex, None)
        swept = super().gc_unreferenced(live_digests)
        super().seal_cold_packs_if_supported()
        return swept


def create_cas_store(candidate_id: str, cas_root: Path) -> BaseCasStore:
    if candidate_id == "A_loose_cas_hardlink":
        return LooseCasHardlinkStore(cas_root)
    if candidate_id == "B_hybrid_pack_meta_loose_obj":
        return SealedPackCasStore(
            cas_root,
            candidate_id=candidate_id,
            compress=False,
            pack_linker_objects=False,
        )
    if candidate_id == "C_hybrid_zpack_meta_loose_obj":
        return SealedPackCasStore(
            cas_root,
            candidate_id=candidate_id,
            compress=True,
            pack_linker_objects=False,
        )
    if candidate_id == "D_loose_batch_read":
        return LooseBatchPrefetchCasStore(cas_root)
    if candidate_id == "E_full_zpack_all_blobs":
        return SealedPackCasStore(
            cas_root,
            candidate_id=candidate_id,
            compress=True,
            pack_linker_objects=True,
        )
    if candidate_id == "F_hybrid_async_gc_zpack":
        return AsyncGcZPackCasStore(cas_root)
    raise ValueError(f"Unknown F-05 candidate_id '{candidate_id}'")
