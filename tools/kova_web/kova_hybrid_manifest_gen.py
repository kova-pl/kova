#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Self-describing JS/Wasm hybrid manifest generator & worktree fingerprint binder (KOV-699 / Web C5)."""

from __future__ import annotations

import gzip
import base64
import hashlib
import json
import pathlib
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "build_fingerprint"))

from kova_action_fingerprint import capture_consistent_file_snapshot, compute_action_key  # noqa: E402


class HybridManifestBuildError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _gzip_len(b: bytes) -> int:
    return len(gzip.compress(b, compresslevel=9, mtime=0))


def build_hybrid_manifest(
    *,
    worktree_root: pathlib.Path,
    artifacts_dir: pathlib.Path,
    partitions_cfg: list[dict[str, Any]],
    handlers_cfg: dict[str, dict[str, str]],
    state_schema_hash: str,
    profile_id: str = "web-portable-v1",
    abi_bridge_version: int = 1,
) -> dict[str, Any]:
    roots = {"$WORKSPACE_ROOT": worktree_root, "$GEN_OUT_ROOT": artifacts_dir}
    source_snaps = []
    partitions_out: dict[str, dict[str, Any]] = {}
    kind_by_id = {p["partition_id"]: p["kind"] for p in partitions_cfg}

    for p in sorted(partitions_cfg, key=lambda item: item["partition_id"]):
        pid = p["partition_id"]
        rel_path = p["asset_rel_path"]
        full_path = artifacts_dir / rel_path
        if not full_path.is_file():
            raise HybridManifestBuildError("KWC5_MISSING_CHUNK_FILE", f"missing chunk file {rel_path}")

        if p["preload_tier"] == "boot":
            for dep_id in p.get("depends_on", []):
                if kind_by_id.get(dep_id) == "wasm_compute":
                    raise HybridManifestBuildError(
                        "KWC5_BOOT_DEPENDS_ON_WASM",
                        f"boot partition '{pid}' cannot depend on wasm_compute '{dep_id}'",
                    )
        if p.get("fallback_js_partition") and not p.get("fallback_verified_equivalent", False):
            raise HybridManifestBuildError(
                "KWC5_UNVERIFIED_FALLBACK",
                f"partition '{pid}' declares fallback_js_partition without fallback_verified_equivalent=True",
            )

        raw = full_path.read_bytes()
        sha = _sha256_bytes(raw)
        snapshot = capture_consistent_file_snapshot(full_path, roots)
        if snapshot["sha256"] != sha:
            raise HybridManifestBuildError("KWC5_EDIT_RACE", f"chunk changed while building manifest: {rel_path}")
        source_snaps.append(snapshot)
        partitions_out[pid] = {
            "partition_id": pid,
            "kind": p["kind"],
            "preload_tier": p["preload_tier"],
            "asset_rel_path": rel_path,
            "sha256": sha,
            "integrity": "sha256-" + base64.b64encode(bytes.fromhex(sha)).decode("ascii"),
            "size_bytes": len(raw),
            "gzip_bytes": _gzip_len(raw),
            "depends_on": list(p.get("depends_on", [])),
            "exports": sorted(p.get("exports", [])),
            "fallback_js_partition": p.get("fallback_js_partition", ""),
            "fallback_verified_equivalent": bool(p.get("fallback_verified_equivalent", False)),
        }

    for hid, binding in sorted(handlers_cfg.items()):
        target_part = partitions_out.get(binding["partition_id"])
        if target_part is None:
            raise HybridManifestBuildError("KWC5_HANDLER_UNKNOWN_PARTITION", f"handler '{hid}' -> unknown partition")
        if binding["export_name"] not in target_part["exports"]:
            raise HybridManifestBuildError(
                "KWC5_HANDLER_MISSING_EXPORT",
                f"handler '{hid}' export '{binding['export_name']}' missing in '{binding['partition_id']}'",
            )

    action_key, _ = compute_action_key(
        {
            "compiler_toolchain_digest": "kova-web-c5-v1",
            "target_abi_cpu": f"{profile_id}:abi-v{abi_bridge_version}",
            "runtime_profile": profile_id,
            "effective_flags": ["--hybrid-manifest=v1"],
            "checks_debug_instrumentation": {"integrity_sha256": True},
            "generators": {
                "manifest": "kova_hybrid_manifest_gen@v1",
                "partitions": partitions_out,
                "handlers": handlers_cfg,
            },
            "source_inputs": source_snaps,
            "comptime_files": [],
            "upstream_public_bmeta": [],
            "instantiated_generics_impls": [],
            "type_layout_facts": f"state_schema={state_schema_hash}",
            "negative_lookups": [],
        }
    )
    build_id = "bld-" + action_key.split(":", 1)[1][:16]
    return {
        "schema": "kova-web-manifest.v1",
        "build_id": build_id,
        "action_key": action_key,
        "profile_id": profile_id,
        "abi_bridge_version": abi_bridge_version,
        "state_schema_hash": state_schema_hash,
        "partitions": partitions_out,
        "handlers": dict(sorted(handlers_cfg.items())),
    }
