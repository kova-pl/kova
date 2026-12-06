#!/usr/bin/env python3
"""TRV-R15 (KOV-857) small deterministic checker for ownership abstract-analysis certificates."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

# Abstract lattice bitmask over concrete states gamma(S) subseteq {UNINIT, LIVE, MOVED, DISARMED}
UNINIT = 1 << 0
LIVE = 1 << 1
MOVED = 1 << 2
DISARMED = 1 << 3

RULE_VERSION = "trv.own_rules.v1"
SUPPORTED_OPS = frozenset({"init", "read", "move", "disarm", "cleanup", "nop"})


def abs_join(a: int, b: int) -> int:
    return a | b


def abs_leq(a: int, b: int) -> bool:
    return (a & b) == a


def is_definitely_live(state: int) -> bool:
    """LIVE|MOVED is NOT definitely LIVE; only exact singleton LIVE qualifies."""
    return state == LIVE


def abs_transfer(state: int, op: str) -> tuple[bool, int, str]:
    """Local abstract transfer soundness rule for supported ownership ops."""
    if op not in SUPPORTED_OPS:
        return False, 0, f"unsupported_cfg_op:{op}"
    if op == "nop":
        return True, state, "ok"
    if op == "init":
        return True, LIVE, "ok"
    if op == "read":
        if not is_definitely_live(state):
            return False, 0, f"read_requires_definitely_live_got_mask_{state}"
        return True, LIVE, "ok"
    if op == "move":
        if not is_definitely_live(state):
            return False, 0, f"move_requires_definitely_live_got_mask_{state}"
        return True, MOVED, "ok"
    if op == "disarm":
        if (state & (LIVE | MOVED | DISARMED)) == 0:
            return False, 0, f"disarm_on_uninit_mask_{state}"
        return True, DISARMED, "ok"
    if op == "cleanup":
        # Cleanup is safe on LIVE/MOVED/DISARMED; transitions to DISARMED
        if (state & UNINIT) != 0:
            return False, 0, f"cleanup_may_observe_uninit_mask_{state}"
        return True, DISARMED, "ok"
    return False, 0, f"unhandled_op:{op}"


@dataclass(frozen=True)
class CfgEdge:
    src: str
    dst: str
    op: str


@dataclass(frozen=True)
class OwnershipCfg:
    cfg_id: str
    entry: str
    entry_state: int
    blocks: tuple[str, ...]
    edges: tuple[CfgEdge, ...]

    def digest(self) -> str:
        payload = {
            "cfg_id": self.cfg_id,
            "entry": self.entry,
            "entry_state": self.entry_state,
            "blocks": list(self.blocks),
            "edges": [[e.src, e.dst, e.op] for e in self.edges],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AnalysisCertificate:
    cfg_id: str
    cfg_digest: str
    rule_version: str
    block_states: dict[str, int]
    checked_edges: tuple[tuple[str, str], ...]
    claimed_definitely_live_blocks: tuple[str, ...] = ()

    def size_bytes(self) -> int:
        return len(
            json.dumps(
                {
                    "cfg_id": self.cfg_id,
                    "cfg_digest": self.cfg_digest,
                    "rule_version": self.rule_version,
                    "block_states": self.block_states,
                    "checked_edges": [list(e) for e in self.checked_edges],
                    "claimed_definitely_live_blocks": list(self.claimed_definitely_live_blocks),
                },
                sort_keys=True,
            ).encode("utf-8")
        )


def check_ownership_certificate(cfg: OwnershipCfg, cert: AnalysisCertificate) -> dict[str, Any]:
    """Small deterministic checker verifying entry, every real CFG edge transfer, join, and loop fixed point."""
    t0 = time.perf_counter()
    errors: list[str] = []

    if cert.cfg_id != cfg.cfg_id or cert.cfg_digest != cfg.digest():
        errors.append("stale_or_wrong_cfg_digest")
    if cert.rule_version != RULE_VERSION:
        errors.append(f"rule_version_mismatch:{cert.rule_version}")

    # 1. Entry coverage
    if cfg.entry not in cert.block_states or not abs_leq(cfg.entry_state, cert.block_states[cfg.entry]):
        errors.append("entry_state_not_covered")

    # 2. All real CFG edges must be covered in certificate
    real_edge_pairs = {(e.src, e.dst) for e in cfg.edges}
    cert_edge_pairs = set(cert.checked_edges)
    missing_edges = sorted(real_edge_pairs - cert_edge_pairs)
    if missing_edges:
        errors.append(f"omitted_cfg_edges:{missing_edges}")

    # 3. Transfer & join fixed-point soundness on every real edge
    for edge in cfg.edges:
        if edge.src not in cert.block_states or edge.dst not in cert.block_states:
            errors.append(f"missing_block_state:{edge.src}->{edge.dst}")
            continue
        ok, post_state, reason = abs_transfer(cert.block_states[edge.src], edge.op)
        if not ok:
            errors.append(f"edge_transfer_failed:{edge.src}->{edge.dst}:{reason}")
            continue
        if not abs_leq(post_state, cert.block_states[edge.dst]):
            errors.append(
                f"join_or_fixpoint_unsound:{edge.src}->{edge.dst}:post={post_state}_not_leq_dst={cert.block_states[edge.dst]}"
            )

    # 4. Reject claiming LIVE|MOVED (or any non-singleton LIVE) as definitely LIVE
    for blk in cert.claimed_definitely_live_blocks:
        st = cert.block_states.get(blk, 0)
        if not is_definitely_live(st):
            errors.append(f"not_definitely_live:{blk}:mask={st}")

    elapsed_us = (time.perf_counter() - t0) * 1e6
    return {
        "accepted": len(errors) == 0,
        "errors": errors,
        "cert_bytes": cert.size_bytes(),
        "checker_us": round(elapsed_us, 2),
        "adr_decision": "Adopt",
        "scope_note": "Validates supported ownership CFG subset via local soundness + global post-fixpoint check; unknown ops rejected.",
    }
