#!/usr/bin/env python3
"""Multi-tenant CI cache trust-domain broker, HMAC provenance verifier, and atomic promotion harness for KOV-385 (R-28).

Models two private tenants (`tenant_alpha`, `tenant_beta`) plus a shared public dependency tier (`pub_std`)
across three explicit security roles:
- `pr_untrusted`: read-only on `<tenant>/trusted` and `pub_std/trusted`; write-isolated to `<tenant>/quarantine/<run_id>`.
- `ci_trusted_builder`: attested CI runner; reads `<tenant>/trusted` and `pub_std/trusted`; writes signed blobs +
  `ProvenanceAttestation` into `<tenant>/staging/<run_id>` (never mutating `trusted` directly).
- `promotion_supervisor`: verifies non-revoked signing key, HMAC-SHA256 provenance, full CAS blob digests, and
  switches `<tenant>/trusted/head.json` via atomic temp-write + chmod + rename.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
from typing import Any


VALID_ROLES = {"pr_untrusted", "ci_trusted_builder", "promotion_supervisor"}
PRIVATE_TENANTS = {"tenant_alpha", "tenant_beta"}
PUBLIC_TIER = "pub_std"


class TrustSecurityError(PermissionError):
    """Raised when an ACL, token, provenance, or promotion invariant is violated."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class CapabilityToken:
    role: str
    tenant_id: str
    branch_ref: str
    run_id: str
    key_id: str
    expires_epoch_ms: int
    mac_hex: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "tenant_id": self.tenant_id,
            "branch_ref": self.branch_ref,
            "run_id": self.run_id,
            "key_id": self.key_id,
            "expires_epoch_ms": self.expires_epoch_ms,
            "mac_hex": self.mac_hex,
        }


@dataclass(frozen=True)
class ProvenanceAttestation:
    tenant_id: str
    run_id: str
    source_tree_sha: str
    builder_key_id: str
    action_to_digest: dict[str, str]
    signature_hex: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "run_id": self.run_id,
            "source_tree_sha": self.source_tree_sha,
            "builder_key_id": self.builder_key_id,
            "action_to_digest": dict(sorted(self.action_to_digest.items())),
            "signature_hex": self.signature_hex,
        }


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write_bytes(target: Path, data: bytes, mode: int = 0o444) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.tmp.", delete=False) as tf:
        tf.write(data)
        tf.flush()
        tmp = Path(tf.name)
    tmp.chmod(mode)
    tmp.replace(target)


class TrustDomainCacheBroker:
    """Filesystem-backed multi-tenant CAS & ActionCache broker with strict role ACLs and atomic promotion."""

    def __init__(self, root_dir: Path, *, token_secret: bytes) -> None:
        self.root_dir = root_dir
        self._token_secret = token_secret
        self._builder_keys: dict[str, bytes] = {
            "builder-k1": b"kovar-attested-runner-key-v1-9981",
            "builder-k2": b"kovar-attested-runner-key-v2-4412",
            "pub-supervisor-k1": b"kovar-pub-std-supervisor-key-v1",
        }
        self._revoked_keys: set[str] = set()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        for ns in (*PRIVATE_TENANTS, PUBLIC_TIER):
            self._init_trusted_head(ns)

    def _init_trusted_head(self, namespace: str) -> None:
        head = self._trusted_head_path(namespace)
        if not head.exists():
            init_doc = {"generation": 0, "source_tree_sha": "genesis", "actions": {}}
            _atomic_write_bytes(head, _canonical_json(init_doc), mode=0o644)

    def _trusted_head_path(self, namespace: str) -> Path:
        return self.root_dir / namespace / "trusted" / "head.json"

    def _cas_blob_path(self, namespace: str, zone: str, digest: str) -> Path:
        return self.root_dir / namespace / zone / "cas" / digest

    def issue_token(
        self,
        *,
        role: str,
        tenant_id: str,
        branch_ref: str,
        run_id: str,
        key_id: str = "token-v1",
        expires_epoch_ms: int = 2_000_000_000_000,
    ) -> CapabilityToken:
        assert role in VALID_ROLES
        payload = _canonical_json(
            {
                "role": role,
                "tenant_id": tenant_id,
                "branch_ref": branch_ref,
                "run_id": run_id,
                "key_id": key_id,
                "expires_epoch_ms": expires_epoch_ms,
            }
        )
        mac = hmac.new(self._token_secret, payload, hashlib.sha256).hexdigest()
        return CapabilityToken(
            role=role,
            tenant_id=tenant_id,
            branch_ref=branch_ref,
            run_id=run_id,
            key_id=key_id,
            expires_epoch_ms=expires_epoch_ms,
            mac_hex=mac,
        )

    def verify_token(self, token: CapabilityToken, *, now_epoch_ms: int = 1_800_000_000_000) -> None:
        if token.role not in VALID_ROLES:
            raise TrustSecurityError("TOKEN_INVALID_ROLE", f"unknown role {token.role}")
        if now_epoch_ms > token.expires_epoch_ms:
            raise TrustSecurityError("TOKEN_EXPIRED", "capability token expired")
        expected_payload = _canonical_json(
            {
                "role": token.role,
                "tenant_id": token.tenant_id,
                "branch_ref": token.branch_ref,
                "run_id": token.run_id,
                "key_id": token.key_id,
                "expires_epoch_ms": token.expires_epoch_ms,
            }
        )
        expected_mac = hmac.new(self._token_secret, expected_payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_mac, token.mac_hex):
            raise TrustSecurityError("TOKEN_SIGNATURE_MISMATCH", "forged or tampered capability token")

    def revoke_builder_key(self, builder_key_id: str) -> None:
        self._revoked_keys.add(builder_key_id)

    def sign_provenance(
        self,
        *,
        tenant_id: str,
        run_id: str,
        source_tree_sha: str,
        builder_key_id: str,
        action_to_digest: dict[str, str],
    ) -> ProvenanceAttestation:
        secret = self._builder_keys.get(builder_key_id)
        if secret is None:
            raise TrustSecurityError("UNKNOWN_SIGNING_KEY", builder_key_id)
        body = _canonical_json(
            {
                "tenant_id": tenant_id,
                "run_id": run_id,
                "source_tree_sha": source_tree_sha,
                "builder_key_id": builder_key_id,
                "action_to_digest": dict(sorted(action_to_digest.items())),
            }
        )
        sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
        return ProvenanceAttestation(
            tenant_id=tenant_id,
            run_id=run_id,
            source_tree_sha=source_tree_sha,
            builder_key_id=builder_key_id,
            action_to_digest=dict(sorted(action_to_digest.items())),
            signature_hex=sig,
        )

    def read_trusted_action(self, token: CapabilityToken, namespace: str, action_key: str, *, now_epoch_ms: int = 1_800_000_000_000) -> bytes | None:
        self.verify_token(token, now_epoch_ms=now_epoch_ms)
        if namespace != PUBLIC_TIER and namespace != token.tenant_id:
            raise TrustSecurityError("ACL_CROSS_TENANT_FORBIDDEN", "cross-tenant cache read or probe denied")
        head = json.loads(self._trusted_head_path(namespace).read_text(encoding="utf-8"))
        digest = head["actions"].get(action_key)
        if digest is None:
            return None
        blob_path = self._cas_blob_path(namespace, "trusted", digest)
        if not blob_path.exists():
            return None
        raw = blob_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise TrustSecurityError("TRUSTED_CAS_CORRUPT", "digest mismatch on trusted CAS read")
        return raw

    def direct_write_trusted(self, token: CapabilityToken, namespace: str, action_key: str, raw_bytes: bytes) -> None:
        """Attempt direct write to trusted cache without promotion protocol (must always be denied for PR/CI roles)."""
        self.verify_token(token)
        if token.role == "pr_untrusted":
            raise TrustSecurityError("ACL_DENIED_UNTRUSTED_PR", "untrusted PR cannot write to trusted cache")
        if namespace == PUBLIC_TIER and token.role != "promotion_supervisor":
            raise TrustSecurityError("ACL_PUB_STD_SUPERVISOR_ONLY", "only promotion_supervisor may publish pub_std")
        raise TrustSecurityError("DIRECT_TRUSTED_WRITE_FORBIDDEN", "all trusted writes must go through atomic promotion")

    def write_isolated_zone(
        self,
        token: CapabilityToken,
        namespace: str,
        zone_kind: str,
        action_key: str,
        raw_bytes: bytes,
        *,
        now_epoch_ms: int = 1_800_000_000_000,
    ) -> str:
        """Write artifact to `quarantine/<run_id>` (for `pr_untrusted`) or `staging/<run_id>` (for `ci_trusted_builder`)."""
        self.verify_token(token, now_epoch_ms=now_epoch_ms)
        if namespace != token.tenant_id and not (namespace == PUBLIC_TIER and token.role == "promotion_supervisor"):
            raise TrustSecurityError("ACL_CROSS_TENANT_FORBIDDEN", "cannot stage into another tenant namespace")
        if zone_kind == "quarantine":
            if token.role != "pr_untrusted":
                raise TrustSecurityError("ACL_ROLE_ZONE_MISMATCH", "quarantine zone is reserved for pr_untrusted")
        elif zone_kind == "staging":
            if token.role not in {"ci_trusted_builder", "promotion_supervisor"}:
                raise TrustSecurityError("ACL_DENIED_UNTRUSTED_STAGE", "untrusted PR cannot write to CI staging")
        else:
            raise TrustSecurityError("INVALID_ZONE", zone_kind)

        digest = hashlib.sha256(raw_bytes).hexdigest()
        zone_rel = f"{zone_kind}/{token.run_id}"
        blob_path = self._cas_blob_path(namespace, zone_rel, digest)
        _atomic_write_bytes(blob_path, raw_bytes, mode=0o444)

        idx_path = self.root_dir / namespace / zone_rel / "index.json"
        idx: dict[str, str] = {}
        if idx_path.exists():
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
        idx[action_key] = digest
        _atomic_write_bytes(idx_path, _canonical_json(idx), mode=0o644)
        return digest

    def promote_staged_run(
        self,
        supervisor_token: CapabilityToken,
        *,
        namespace: str,
        source_zone_kind: str,
        run_id: str,
        attestation: ProvenanceAttestation,
        inject_crash_after_blobs: int | None = None,
        expected_prev_generation: int | None = None,
        now_epoch_ms: int = 1_800_000_000_000,
    ) -> int:
        """Atomically verify provenance + CAS integrity and promote a staged run into `<namespace>/trusted`."""
        self.verify_token(supervisor_token, now_epoch_ms=now_epoch_ms)
        if supervisor_token.role != "promotion_supervisor":
            raise TrustSecurityError("ACL_SUPERVISOR_REQUIRED", "only promotion_supervisor can promote to trusted")
        if namespace != PUBLIC_TIER and supervisor_token.tenant_id != namespace:
            raise TrustSecurityError("ACL_CROSS_TENANT_FORBIDDEN", "supervisor tenant mismatch")

        # Hard rule from 04/R-28: untrusted PR quarantine zones can NEVER be directly promoted without full trusted rebuild!
        if source_zone_kind == "quarantine":
            raise TrustSecurityError(
                "QUARANTINE_PROMOTION_FORBIDDEN",
                "untrusted PR quarantine blobs may never be promoted directly into trusted domain",
            )

        if attestation.builder_key_id in self._revoked_keys:
            raise TrustSecurityError("SIGNING_KEY_REVOKED", f"builder key {attestation.builder_key_id} is revoked")
        if namespace == PUBLIC_TIER and attestation.builder_key_id != "pub-supervisor-k1":
            raise TrustSecurityError("ACL_PUB_STD_KEY_REQUIRED", "pub_std requires pub-supervisor-k1 signature")

        secret = self._builder_keys.get(attestation.builder_key_id)
        if secret is None:
            raise TrustSecurityError("UNKNOWN_SIGNING_KEY", attestation.builder_key_id)
        expected_body = _canonical_json(
            {
                "tenant_id": attestation.tenant_id,
                "run_id": attestation.run_id,
                "source_tree_sha": attestation.source_tree_sha,
                "builder_key_id": attestation.builder_key_id,
                "action_to_digest": dict(sorted(attestation.action_to_digest.items())),
            }
        )
        expected_sig = hmac.new(secret, expected_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, attestation.signature_hex):
            raise TrustSecurityError("PROVENANCE_SIGNATURE_INVALID", "provenance HMAC verification failed")
        if attestation.tenant_id != namespace or attestation.run_id != run_id:
            raise TrustSecurityError("PROVENANCE_BINDING_MISMATCH", "tenant/run_id mismatch in provenance")

        zone_rel = f"{source_zone_kind}/{run_id}"
        idx_path = self.root_dir / namespace / zone_rel / "index.json"
        if not idx_path.exists():
            raise TrustSecurityError("STAGING_INDEX_MISSING", run_id)
        staged_idx = json.loads(idx_path.read_text(encoding="utf-8"))
        if staged_idx != attestation.action_to_digest:
            raise TrustSecurityError("STAGING_ATTESTATION_MISMATCH", "staged index differs from signed attestation")

        # Phase 1: Copy/verify all referenced CAS blobs into trusted/cas BEFORE touching head.json.
        copied = 0
        for action_key, digest in sorted(attestation.action_to_digest.items()):
            src_blob = self._cas_blob_path(namespace, zone_rel, digest)
            if not src_blob.exists():
                raise TrustSecurityError("STAGING_BLOB_MISSING", f"{action_key}:{digest}")
            raw = src_blob.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise TrustSecurityError("STAGING_BLOB_CORRUPT", f"{action_key}:{digest}")
            dst_blob = self._cas_blob_path(namespace, "trusted", digest)
            if not dst_blob.exists():
                _atomic_write_bytes(dst_blob, raw, mode=0o444)
            copied += 1
            if inject_crash_after_blobs is not None and copied >= inject_crash_after_blobs:
                raise RuntimeError("INJECTED_MID_PROMOTION_CRASH_BEFORE_HEAD_FLIP")

        # Phase 2: Atomic generation pointer flip on head.json.
        head_path = self._trusted_head_path(namespace)
        cur_head = json.loads(head_path.read_text(encoding="utf-8"))
        if expected_prev_generation is not None and int(cur_head["generation"]) != expected_prev_generation:
            raise TrustSecurityError("CAS_GENERATION_CONFLICT", f"expected generation {expected_prev_generation}, found {cur_head['generation']}")
        merged_actions = dict(cur_head["actions"])
        merged_actions.update(attestation.action_to_digest)
        next_gen = int(cur_head["generation"]) + 1
        next_head = {
            "generation": next_gen,
            "source_tree_sha": attestation.source_tree_sha,
            "promoted_from_run_id": run_id,
            "actions": merged_actions,
        }
        _atomic_write_bytes(head_path, _canonical_json(next_head), mode=0o644)
        return next_gen

    def audit_trusted_integrity(self, namespace: str) -> dict[str, Any]:
        """Verify that every action key in `trusted/head.json` resolves to an intact digest-verified CAS blob."""
        head = json.loads(self._trusted_head_path(namespace).read_text(encoding="utf-8"))
        dangling = []
        for akey, digest in head["actions"].items():
            bpath = self._cas_blob_path(namespace, "trusted", digest)
            if not bpath.exists() or hashlib.sha256(bpath.read_bytes()).hexdigest() != digest:
                dangling.append(akey)
        return {
            "generation": head["generation"],
            "action_count": len(head["actions"]),
            "dangling_or_corrupt_actions": dangling,
        }
