#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Dependency-aware manifest activation-hint planner & prefetch budget validator (KOV-716 / Web P2)."""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "kova_web"))

from kova_hybrid_manifest_gen import HybridManifestBuildError, build_hybrid_manifest  # noqa: E402

VALID_HINTS = {"eager_handler", "visible", "intent", "explicit_demand"}


class PrefetchPlanError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def build_prefetch_aware_manifest(
    *,
    worktree_root: pathlib.Path,
    artifacts_dir: pathlib.Path,
    partitions_cfg: list[dict[str, Any]],
    handlers_cfg: dict[str, dict[str, str]],
    state_schema_hash: str,
    e1_budget_tier: str = "light_interactive_ssr",
    max_prefetch_gzip_bytes: int = 32768,
) -> dict[str, Any]:
    if type(max_prefetch_gzip_bytes) is not int or max_prefetch_gzip_bytes < 0:
        raise PrefetchPlanError("KW_P2_INVALID_BUDGET", "max_prefetch_gzip_bytes must be a nonnegative integer")
    base_manifest = build_hybrid_manifest(
        worktree_root=worktree_root,
        artifacts_dir=artifacts_dir,
        partitions_cfg=partitions_cfg,
        handlers_cfg=handlers_cfg,
        state_schema_hash=state_schema_hash,
    )

    e1_budgets = json.loads((REPO_ROOT / "benchmarks" / "web_e1" / "budgets.v1.json").read_text(encoding="utf-8"))
    tier_cfg = e1_budgets["tiers"].get(e1_budget_tier)
    if tier_cfg is None:
        raise PrefetchPlanError("KW_P2_UNKNOWN_E1_TIER", f"unknown E1 budget tier '{e1_budget_tier}'")

    cfg_by_id = {p["partition_id"]: p for p in partitions_cfg}
    parts = base_manifest["partitions"]

    # Enrich partitions with activation_hint, required_capabilities, and transitive closure_gzip_bytes
    for pid, part in parts.items():
        raw_cfg = cfg_by_id[pid]
        hint = raw_cfg.get(
            "activation_hint",
            "eager_handler" if part["preload_tier"] == "boot" else "explicit_demand",
        )
        if hint not in VALID_HINTS:
            raise PrefetchPlanError("KW_P2_INVALID_HINT", f"invalid activation_hint '{hint}' on '{pid}'")
        if hint == "eager_handler" and part["kind"] == "wasm_compute":
            raise PrefetchPlanError(
                "KW_P2_EAGER_WASM_FORBIDDEN",
                f"wasm_compute partition '{pid}' cannot be marked eager_handler without explicit budget exemption",
            )
        part["activation_hint"] = hint
        part["required_capabilities"] = sorted(raw_cfg.get("required_capabilities", []))

    def closure_ids(root_id: str) -> list[str]:
        seen: set[str] = set()
        visiting: set[str] = set()
        order: list[str] = []

        def dfs(cur: str) -> None:
            if cur in seen:
                return
            if cur in visiting:
                raise PrefetchPlanError("KW_P2_CYCLE", f"dependency cycle involving '{cur}'")
            if cur not in parts:
                raise PrefetchPlanError("KW_P2_UNKNOWN_PARTITION", f"unknown dependency '{cur}'")
            visiting.add(cur)
            for dep in parts[cur]["depends_on"]:
                dfs(dep)
            visiting.remove(cur)
            seen.add(cur)
            order.append(cur)

        dfs(root_id)
        return order

    eager_ids: set[str] = set()
    for pid, part in parts.items():
        chain = closure_ids(pid)
        part["topological_closure"] = chain
        part["closure_gzip_bytes"] = sum(parts[d]["gzip_bytes"] for d in chain)
        if part["preload_tier"] == "boot" or part["activation_hint"] == "eager_handler":
            if any(parts[dep]["kind"] == "wasm_compute" for dep in chain):
                raise PrefetchPlanError(
                    "KW_P2_EAGER_WASM_FORBIDDEN",
                    f"eager partition '{pid}' depends on wasm_compute",
                )
            eager_ids.update(chain)

    eager_js_gzip = sum(parts[pid]["gzip_bytes"] for pid in eager_ids if parts[pid]["kind"] != "wasm_compute")
    max_initial_js = tier_cfg["max_initial_js_gzip_bytes"]
    if eager_js_gzip > max_initial_js:
        raise PrefetchPlanError(
            "KW_P2_EAGER_EXCEEDS_E1_INITIAL_BUDGET",
            f"eager JS closure {eager_js_gzip}B gzip exceeds E1 '{e1_budget_tier}' budget {max_initial_js}B",
        )

    base_manifest["prefetch_policy"] = {
        "schema": "kova-web-prefetch-policy.v1",
        "calibrated_e1_tier": e1_budget_tier,
        "eager_initial_js_gzip_bytes": eager_js_gzip,
        "max_initial_js_gzip_bytes": max_initial_js,
        "max_prefetch_gzip_bytes": max_prefetch_gzip_bytes,
        "max_prefetch_concurrency": 2,
        "max_total_concurrency": 4,
        "require_lcp_settled_for_visible": True,
    }
    return base_manifest


__all__ = ["HybridManifestBuildError", "PrefetchPlanError", "build_prefetch_aware_manifest"]
