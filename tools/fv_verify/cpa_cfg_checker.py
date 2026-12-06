#!/usr/bin/env python3
"""CPA-C4 (KOV-873) Deterministic zero-SMT/zero-LLM CFG ownership post-fixpoint certificate checker."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

CPA_CERT_RULE_V1 = "cpa.ownership.v1"

BOT = 0
UNINIT = 1
LIVE = 2
MOVED = 4
DISARMED = 8
TOP = 15


def own_transfer(mask: int, op: str) -> int:
    if mask == BOT:
        return BOT
    if op == "init":
        return LIVE
    if op == "read":
        return mask
    if op == "move":
        base = mask & (~LIVE)
        return (base | MOVED) if (mask & LIVE) else base
    if op in ("disarm", "cleanup"):
        base = mask & (~LIVE)
        return (base | DISARMED) if (mask & LIVE) else base
    return TOP


@dataclass(frozen=True)
class ActualCfg:
    fn_symbol: str
    entry_block: str
    entry_state: int
    blocks: tuple[str, ...]
    edges: tuple[tuple[str, str, str], ...]
    has_loop: bool
    use_sites: tuple[str, ...]

    def digest(self) -> str:
        raw = json.dumps(
            {
                "fn_symbol": self.fn_symbol,
                "entry_block": self.entry_block,
                "entry_state": self.entry_state,
                "blocks": list(self.blocks),
                "edges": [list(e) for e in self.edges],
                "has_loop": self.has_loop,
                "use_sites": list(self.use_sites),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class CfgOwnershipCertificate:
    fn_symbol: str
    cfg_digest: str
    rule_version: str
    block_in_masks: dict[str, int]
    is_bounded_unroll_only: bool = False
    has_stale_dependency: bool = False


def verify_cfg_certificate(cfg: ActualCfg, cert: CfgOwnershipCertificate) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    cert_bytes = len(json.dumps(cert.block_in_masks, sort_keys=True).encode("utf-8"))

    def reject(code: str, detail: str) -> dict[str, Any]:
        return {
            "accepted": False,
            "error_code": code,
            "detail": detail,
            "authorizes_optimization": False,
            "elapsed_ns": time.perf_counter_ns() - t0,
            "cert_bytes": cert_bytes,
        }

    if cert.fn_symbol != cfg.fn_symbol or cert.cfg_digest != cfg.digest():
        return reject("CPA_CERT_DIGEST_MISMATCH", "CFG identity or digest mismatch")
    if cert.rule_version != CPA_CERT_RULE_V1:
        return reject("CPA_CERT_RULE_VERSION_MISMATCH", f"rule_version={cert.rule_version}")
    if cert.has_stale_dependency:
        return reject("CPA_CERT_STALE_DEPENDENCY", "transitive dependency stale")
    if cfg.has_loop and cert.is_bounded_unroll_only:
        return reject("CPA_CERT_BOUNDED_UNROLL_ON_LOOP", "bounded unroll cannot certify loop post-fixpoint")

    blocks = set(cfg.blocks)
    if len(blocks) != len(cfg.blocks) or cfg.entry_block not in blocks:
        return reject("CPA_CERT_INVALID_CFG", "duplicate block or missing entry block")
    if not set(cfg.use_sites) <= blocks:
        return reject("CPA_CERT_INVALID_CFG", "use site outside CFG")
    if type(cfg.entry_state) is not int or cfg.entry_state not in (UNINIT, LIVE, MOVED, DISARMED):
        return reject("CPA_CERT_INVALID_CFG", "invalid concrete entry state")

    for blk in cfg.blocks:
        if blk not in cert.block_in_masks:
            return reject("CPA_CERT_MISSING_BLOCK", f"missing block {blk}")

    if set(cert.block_in_masks) != blocks:
        return reject("CPA_CERT_INVALID_BLOCK", "certificate covers a block outside the CFG")
    for block, mask in cert.block_in_masks.items():
        if type(mask) is not int or not BOT <= mask <= TOP:
            return reject("CPA_CERT_INVALID_MASK", f"invalid mask at {block}")

    entry_cert = cert.block_in_masks[cfg.entry_block]
    if (cfg.entry_state & (~entry_cert)) != 0:
        return reject("CPA_CERT_ENTRY_NOT_COVERED", f"entry {cfg.entry_block} does not cover concrete entry")

    for src, dst, op in cfg.edges:
        if src not in blocks or dst not in blocks:
            return reject("CPA_CERT_MISSING_EDGE_ENDPOINT", f"edge {src}->{dst}")
        post = own_transfer(cert.block_in_masks[src], op)
        dst_mask = cert.block_in_masks[dst]
        if (post & (~dst_mask)) != 0:
            return reject("CPA_CERT_EDGE_POST_FIXPOINT_FAIL", f"edge {src}-[{op}]->{dst}: post={post} not subset of {dst_mask}")

    for site_blk in cfg.use_sites:
        m = cert.block_in_masks.get(site_blk, BOT)
        if m != LIVE:
            return reject("CPA_CERT_UNSAFE_ALLOW_SITE", f"use site {site_blk} has mask={m}, requires must-LIVE ({LIVE})")

    return {
        "accepted": True,
        "error_code": "CPA_CERT_ACCEPT",
        "evidence_kind": "checkable_certificate",
        "authorizes_optimization": True,
        "verified_blocks": len(cfg.blocks),
        "verified_edges": len(cfg.edges),
        "elapsed_ns": time.perf_counter_ns() - t0,
        "cert_bytes": cert_bytes,
    }
