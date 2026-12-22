#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Action input fingerprint, cross-worktree path canonicalizer, edit-race guard,
and shared BuildCas lookup/commit adapter (KOV-333).

verify_cmd: python3 -m unittest tests/web_kova/test_kov_333_action_fingerprint.py && kova test tests/r37_b/f3_f4_f8_ownership_arena.kova
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import time
from typing import Any


ALLOWED_ANCHOR_ROOTS = frozenset({"$WORKSPACE_ROOT", "$SYSROOT", "$DEP_ROOT", "$GEN_OUT_ROOT"})
ANCHORED_PATH_DOMAINS = frozenset({"source_inputs", "comptime_files", "negative_lookups"})

REQUIRED_ENVELOPE_DOMAINS = (
    "compiler_toolchain_digest",
    "target_abi_cpu",
    "runtime_profile",
    "effective_flags",
    "checks_debug_instrumentation",
    "generators",
    "source_inputs",
    "comptime_files",
    "upstream_public_bmeta",
    "instantiated_generics_impls",
    "type_layout_facts",
    "negative_lookups",
)


class ActionFingerprintError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_canonical_json(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return sha256_bytes(encoded)


def normalize_query_identity(query_identity: str) -> str:
    if not isinstance(query_identity, str):
        raise ActionFingerprintError("KBC1_INVALID_QUERY_IDENTITY", "query_identity must be a non-empty string")
    normalized = query_identity.strip()
    if not normalized:
        raise ActionFingerprintError("KBC1_INVALID_QUERY_IDENTITY", "query_identity must be a non-empty string")
    if normalized.lower().startswith("qid:"):
        digest = normalized[4:].strip().lower()
        if not digest:
            raise ActionFingerprintError("KBC1_INVALID_QUERY_IDENTITY", "query_identity digest must not be empty")
        return "qid:" + digest
    return normalized


def validate_anchored_path(anchored: str, *, context: str = "anchored_path") -> tuple[str, pathlib.PurePosixPath]:
    if not isinstance(anchored, str) or not anchored:
        raise ActionFingerprintError("KBC1_INVALID_ANCHORED_PATH", f"invalid anchored path in {context}: {anchored!r}")
    if "\x00" in anchored or "\\" in anchored:
        raise ActionFingerprintError(
            "KBC1_INVALID_ANCHORED_PATH",
            f"illegal character in anchored path ({context}): {anchored!r}",
        )
    matched_anchor: str | None = None
    for anchor_name in ALLOWED_ANCHOR_ROOTS:
        if anchored.startswith(anchor_name + "/"):
            matched_anchor = anchor_name
            break
    if matched_anchor is None:
        raise ActionFingerprintError("KBC1_UNANCHORED_ABS_PATH", f"unanchored path in {context}: {anchored}")

    rel = anchored[len(matched_anchor) + 1 :]
    if not rel:
        raise ActionFingerprintError("KBC1_INVALID_ANCHORED_PATH", f"empty relative path in {context}: {anchored}")
    if (
        rel.startswith("/")
        or pathlib.PurePosixPath(rel).is_absolute()
        or pathlib.Path(rel).is_absolute()
        or pathlib.PureWindowsPath(rel).is_absolute()
    ):
        raise ActionFingerprintError(
            "KBC1_INVALID_ANCHORED_PATH",
            f"absolute relative path forbidden in {context}: {anchored}",
        )
    rel_posix = pathlib.PurePosixPath(rel)
    if ".." in rel.split("/") or ".." in rel_posix.parts or ".." in pathlib.Path(rel).parts:
        raise ActionFingerprintError(
            "KBC1_PATH_TRAVERSAL",
            f"path traversal ('..') forbidden in {context}: {anchored}",
        )
    return matched_anchor, rel_posix


def anchor_path(abs_or_rel: str | pathlib.Path, roots: dict[str, pathlib.Path]) -> str:
    p = pathlib.Path(abs_or_rel).resolve()
    for anchor_name in ("$WORKSPACE_ROOT", "$DEP_ROOT", "$SYSROOT", "$GEN_OUT_ROOT"):
        root_dir = roots.get(anchor_name)
        if root_dir is None:
            continue
        resolved_root = pathlib.Path(root_dir).resolve()
        try:
            rel = p.relative_to(resolved_root)
            return f"{anchor_name}/{rel.as_posix()}"
        except ValueError:
            continue
    raise ActionFingerprintError(
        "KBC1_UNANCHORED_ABS_PATH",
        f"path '{p}' is outside declared logical roots {sorted(roots.keys())}",
    )


def remap_anchored_to_worktree(anchored: str, roots: dict[str, pathlib.Path]) -> str:
    anchor_name, rel_posix = validate_anchored_path(anchored, context="remap_anchored_to_worktree")
    if anchor_name not in roots:
        raise ActionFingerprintError("KBC1_MISSING_ROOT_BINDING", f"missing binding for {anchor_name}")
    base_root = pathlib.Path(roots[anchor_name]).resolve()
    candidate = base_root.joinpath(*rel_posix.parts)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_root):
        raise ActionFingerprintError(
            "KBC1_PATH_TRAVERSAL",
            f"remapped path '{resolved}' escapes root {anchor_name} ('{base_root}')",
        )
    return str(resolved)


def compute_query_identity(package_id: str, target_triple: str, build_profile: str, query_kind: str) -> str:
    payload = {
        "package_id": package_id,
        "target_triple": target_triple,
        "build_profile": build_profile,
        "query_kind": query_kind,
    }
    return "qid:" + sha256_canonical_json(payload)


def compute_content_digest(artifact_bytes: bytes) -> str:
    return "sha256:" + sha256_bytes(artifact_bytes)


def capture_consistent_file_snapshot(
    file_path: pathlib.Path,
    roots: dict[str, pathlib.Path],
    snapshot_start_ns: int | None = None,
    mtime_granularity_ns: int = 1_000_000_000,
) -> dict[str, Any]:
    now_ns = time.time_ns() if snapshot_start_ns is None else snapshot_start_ns
    before = file_path.stat()
    raw1 = file_path.read_bytes()
    after = file_path.stat()
    racily_clean = after.st_mtime_ns >= (now_ns - mtime_granularity_ns)
    changed = (
        before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ino != after.st_ino
    )
    if (changed or racily_clean) and raw1 != file_path.read_bytes():
        raise ActionFingerprintError(
            "KBC1_EDIT_RACE_DETECTED",
            f"concurrent modification detected while snapshotting {file_path}",
        )
    return {
        "anchored_path": anchor_path(file_path, roots),
        "sha256": sha256_bytes(raw1),
        "size_bytes": len(raw1),
        "racily_clean_rehashed": racily_clean,
    }


def record_module_search_with_negatives(
    logical_module_rel: str,
    search_dirs: list[pathlib.Path],
    roots: dict[str, pathlib.Path],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    negatives: list[dict[str, Any]] = []
    for sdir in search_dirs:
        candidate = sdir / logical_module_rel
        anchored_cand = anchor_path(candidate, roots)
        if candidate.is_file():
            snap = capture_consistent_file_snapshot(candidate, roots)
            return snap, negatives
        negatives.append({"anchored_path": anchored_cand, "status": "ABSENT"})
    raise ActionFingerprintError("KBC1_MODULE_NOT_FOUND", f"module {logical_module_rel} not found in search_dirs")


def validate_and_canonicalize_envelope(
    raw_envelope: dict[str, Any],
    query_identity: str | None = None,
) -> dict[str, Any]:
    if "cwd" in raw_envelope or raw_envelope.get("includes_raw_cwd"):
        raise ActionFingerprintError("KBC1_FORBIDDEN_RAW_CWD", "raw host cwd must never enter action_key")
    if "workspace_snapshot_id" in raw_envelope or raw_envelope.get("includes_unconditional_workspace_snapshot"):
        raise ActionFingerprintError(
            "KBC1_FORBIDDEN_GLOBAL_SNAPSHOT",
            "unconditional workspace snapshot ID must never enter action_key",
        )
    for key in REQUIRED_ENVELOPE_DOMAINS:
        if key not in raw_envelope:
            raise ActionFingerprintError("KBC1_MISSING_INPUT_DOMAIN", f"missing required domain '{key}'")

    normalized_qid: str | None = None
    if "query_identity" in raw_envelope and raw_envelope["query_identity"] is not None:
        normalized_qid = normalize_query_identity(raw_envelope["query_identity"])
    if query_identity is not None:
        arg_qid = normalize_query_identity(query_identity)
        if normalized_qid is not None and normalized_qid != arg_qid:
            raise ActionFingerprintError(
                "KBC1_QUERY_IDENTITY_MISMATCH",
                f"envelope query_identity '{normalized_qid}' conflicts with '{arg_qid}'",
            )
        normalized_qid = arg_qid

    canonical: dict[str, Any] = {}
    if normalized_qid is not None:
        canonical["query_identity"] = normalized_qid

    for key in REQUIRED_ENVELOPE_DOMAINS:
        val = raw_envelope[key]
        if key in ANCHORED_PATH_DOMAINS:
            if not isinstance(val, list):
                raise ActionFingerprintError("KBC1_INVALID_INPUT_DOMAIN", f"domain '{key}' must be a list")
            validated_items: list[dict[str, Any]] = []
            for item in val:
                if not isinstance(item, dict) or "anchored_path" not in item:
                    raise ActionFingerprintError(
                        "KBC1_INVALID_ANCHORED_PATH",
                        f"entry in '{key}' must be an object with 'anchored_path'",
                    )
                validate_anchored_path(item["anchored_path"], context=key)
                validated_items.append({k: v for k, v in item.items() if k != "racily_clean_rehashed"})
            canonical[key] = sorted(validated_items, key=lambda x: x["anchored_path"])
        elif isinstance(val, list):
            if val and isinstance(val[0], dict) and "anchored_path" in val[0]:
                for item in val:
                    validate_anchored_path(item["anchored_path"], context=key)
                canonical[key] = sorted(
                    [
                        {k: v for k, v in item.items() if k != "racily_clean_rehashed"}
                        for item in val
                    ],
                    key=lambda x: x["anchored_path"],
                )
            else:
                canonical[key] = sorted(val) if all(isinstance(x, str) for x in val) else val
        else:
            canonical[key] = val
    return canonical


def compute_action_key(
    raw_envelope: dict[str, Any],
    query_identity: str | None = None,
) -> tuple[str, dict[str, Any]]:
    canonical = validate_and_canonicalize_envelope(raw_envelope, query_identity=query_identity)
    return "akey:" + sha256_canonical_json(canonical), canonical


def explain_miss(
    prev_envelope: dict[str, Any],
    curr_envelope: dict[str, Any],
    prev_query_identity: str | None = None,
    curr_query_identity: str | None = None,
) -> dict[str, Any]:
    prev_key, prev_can = compute_action_key(prev_envelope, query_identity=prev_query_identity)
    curr_key, curr_can = compute_action_key(curr_envelope, query_identity=curr_query_identity)
    diffs: list[dict[str, Any]] = []
    if prev_can.get("query_identity") != curr_can.get("query_identity"):
        diffs.append(
            {
                "domain": "query_identity",
                "before": prev_can.get("query_identity"),
                "after": curr_can.get("query_identity"),
            }
        )
    for domain in REQUIRED_ENVELOPE_DOMAINS:
        if prev_can[domain] != curr_can[domain]:
            diffs.append(
                {
                    "domain": domain,
                    "before": prev_can[domain],
                    "after": curr_can[domain],
                }
            )
    summary_lines = [f"{d['domain']} changed" for d in diffs]
    return {
        "hit": prev_key == curr_key,
        "previous_action_key": prev_key,
        "current_action_key": curr_key,
        "changed_domains": [d["domain"] for d in diffs],
        "diffs": diffs,
        "human_summary": "; ".join(summary_lines) if summary_lines else "exact action_key match",
    }


def _publish_atomically(path: pathlib.Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp_path = pathlib.Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def _is_safe_hex_token(token: str) -> bool:
    return bool(token) and all(c in "0123456789abcdef" for c in token)


class SharedBuildCasActionCache:
    """Thin action-record layer over the shared BuildCas directory layout (no second CAS)."""

    def __init__(self, cas_root: pathlib.Path) -> None:
        self.cas_root = pathlib.Path(cas_root)
        self.blobs_dir = self.cas_root / "blobs"
        self.actions_dir = self.cas_root / "actions"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.actions_dir.mkdir(parents=True, exist_ok=True)

    def lookup(
        self,
        action_key: str,
        consumer_roots: dict[str, pathlib.Path],
        query_identity: str | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(action_key, str) or not action_key.startswith("akey:"):
            return None
        key_hex = action_key.split(":", 1)[1]
        if not _is_safe_hex_token(key_hex):
            return None
        actions_root = self.actions_dir.resolve()
        meta_path = (actions_root / f"{key_hex}.json").resolve()
        if not meta_path.is_relative_to(actions_root) or not meta_path.is_file():
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("action_key") != action_key:
            return None
        meta_qid_raw = meta.get("query_identity")
        if not isinstance(meta_qid_raw, str):
            return None
        meta_qid = normalize_query_identity(meta_qid_raw)
        env_qid_raw = meta.get("canonical_envelope", {}).get("query_identity")
        if env_qid_raw is not None and normalize_query_identity(env_qid_raw) != meta_qid:
            return None
        if query_identity is not None and normalize_query_identity(query_identity) != meta_qid:
            return None
        recomputed_action_key, _ = compute_action_key(
            meta["canonical_envelope"], query_identity=meta_qid
        )
        if recomputed_action_key != action_key:
            return None

        # Verify negative lookups still hold in the consumer worktree!
        for neg in meta["canonical_envelope"]["negative_lookups"]:
            local_cand = pathlib.Path(remap_anchored_to_worktree(neg["anchored_path"], consumer_roots))
            if local_cand.exists():
                return None

        expected_digest = meta.get("content_digest")
        if not isinstance(expected_digest, str) or not expected_digest.startswith("sha256:"):
            return None
        blob_hex = expected_digest.split(":", 1)[1]
        if not _is_safe_hex_token(blob_hex):
            return None
        blobs_root = self.blobs_dir.resolve()
        blob_path = (blobs_root / blob_hex).resolve()
        if not blob_path.is_relative_to(blobs_root) or not blob_path.is_file():
            return None

        artifact_bytes = blob_path.read_bytes()
        if compute_content_digest(artifact_bytes) != expected_digest:
            return None

        remapped_diags = [
            {
                **d,
                "resolved_file": remap_anchored_to_worktree(d["anchored_file"], consumer_roots),
            }
            for d in meta.get("diagnostics", [])
        ]
        remapped_smap = {
            **meta.get("sourcemap", {}),
            "resolvedSources": [
                remap_anchored_to_worktree(s, consumer_roots)
                for s in meta.get("sourcemap", {}).get("anchoredSources", [])
            ],
        }
        return {
            "hit": True,
            "query_identity": meta_qid,
            "action_key": action_key,
            "content_digest": expected_digest,
            "artifact_bytes": artifact_bytes,
            "observable_literals": meta["observable_literals"],
            "diagnostics": remapped_diags,
            "sourcemap": remapped_smap,
        }

    def commit_verified(
        self,
        *,
        query_identity: str,
        raw_envelope: dict[str, Any],
        tracked_files_pre_sha: dict[pathlib.Path, str],
        artifact_bytes: bytes,
        observable_literals: list[str],
        diagnostics: list[dict[str, Any]],
        sourcemap: dict[str, Any],
    ) -> dict[str, Any]:
        # Post-action edit-race check before committing into shared BuildCas
        for fpath, expected_sha in tracked_files_pre_sha.items():
            actual_sha = sha256_bytes(fpath.read_bytes())
            if actual_sha != expected_sha:
                raise ActionFingerprintError(
                    "KBC1_EDIT_RACE_DETECTED",
                    f"file {fpath} mutated during build action ({expected_sha[:12]} != {actual_sha[:12]}); aborting CAS commit",
                )
        normalized_qid = normalize_query_identity(query_identity)
        for diag in diagnostics:
            if not isinstance(diag, dict) or "anchored_file" not in diag:
                raise ActionFingerprintError(
                    "KBC1_INVALID_ANCHORED_PATH",
                    "diagnostic entry must include 'anchored_file'",
                )
            validate_anchored_path(diag["anchored_file"], context="diagnostics.anchored_file")
        for src in sourcemap.get("anchoredSources", []):
            validate_anchored_path(src, context="sourcemap.anchoredSources")

        action_key, canonical_env = compute_action_key(raw_envelope, query_identity=normalized_qid)
        content_digest = compute_content_digest(artifact_bytes)
        blob_hex = content_digest.split(":", 1)[1]
        key_hex = action_key.split(":", 1)[1]

        _publish_atomically(self.blobs_dir / blob_hex, artifact_bytes)

        meta = {
            "schema": "kova-build-action-fingerprint.v1",
            "query_identity": normalized_qid,
            "action_key": action_key,
            "content_digest": content_digest,
            "canonical_envelope": canonical_env,
            "observable_literals": observable_literals,
            "diagnostics": diagnostics,
            "sourcemap": sourcemap,
        }
        _publish_atomically(self.actions_dir / f"{key_hex}.json", json.dumps(meta, indent=2, sort_keys=True).encode())
        return {
            "hit": False,
            "query_identity": normalized_qid,
            "action_key": action_key,
            "content_digest": content_digest,
        }
