#!/usr/bin/env python3
"""KOV-1910: connect semantic-diff classifications to caller impact.

Test/tooling only. No compiler, `std/`, runtime, or C++ changes. The tooling
reads:

* a KOV-1909 report or a pair of snapshots in the `classify.py` sense,
* a public summary (`kova.public-summary.v1`) describing exported declarations,
  re-export aliases and their legacy names,
* a workspace index (`kova.workspace-index.v1`) listing call sites (direct
  callers, re-export users and ability constraints) found by KOV-1821/1888
  index scans.

It never rewrites code. It derives an impact verdict per changed declaration
(`确定` / `潜在` / `未知`), records the call-site evidence path (direct, along a
re-export alias chain) and refuses alias rewriting unless the alias and the
target share the same canonical symbol with importable names on both sides.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Iterable


IMPACT_SCHEMA = "kova.semantic-diff.caller-impact.v1"
SUMMARY_SCHEMA = "kova.public-summary.v1"
INDEX_SCHEMA = "kova.workspace-index.v1"
DEFINITE = "确定"
POTENTIAL = "潜在"
UNKNOWN = "未知"

DIFF_TOOL = Path(__file__).resolve().parents[1] / "substitutability-semantic-diff" / "classify.py"


def load_classifier():
    spec = importlib.util.spec_from_file_location("kova_1909_classify", DIFF_TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import KOV-1909 classifier from {DIFF_TOOL}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CLASSIFY = load_classifier()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def digest_of(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def summary_symbols(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = [row for row in as_list(summary.get("symbols")) if isinstance(row, dict)]
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = text(row.get("symbol"))
        if name:
            out[name] = row
    return out


def alias_chain(
    symbol: str,
    summary_by_name: dict[str, dict[str, Any]],
) -> list[str]:
    """Return the legacy-name lookup chain for a symbol, ending at canonical name.

    Aliases resolve through the public summary in a bounded loop; a cycle or a
    missing hop is an explicit observation, never silently treated as equivalent.
    """
    chain: list[str] = [symbol]
    seen = {symbol}
    cursor = symbol
    while True:
        row = summary_by_name.get(cursor)
        if row is None:
            break
        target = text(row.get("alias_of")) or text(row.get("reexport_of"))
        if not target or target in seen:
            break
        chain.append(target)
        seen.add(target)
        cursor = target
    return chain


def is_alias_rewrite_safe(
    legacy: str,
    canonical: str,
    summary_by_name: dict[str, dict[str, Any]],
) -> tuple[bool, str]:
    """A legacy alias may only be rewritten when it is provably the same type.

    The summary must expose the alias and its real target's canonical symbol,
    both importable, with the same kind and layout fingerprint. A bare name
    match or an unverified `reexport_of` is not enough.
    """
    alias = summary_by_name.get(legacy)
    if alias is None:
        return False, "legacy name is not present in the public summary"
    target = text(alias.get("alias_of")) or text(alias.get("reexport_of"))
    if target != canonical:
        return False, "legacy name does not alias the changed symbol"
    alias_canonical = text(alias.get("canonical_symbol")) or legacy
    if alias_canonical != canonical:
        return False, "alias canonical symbol differs from the changed symbol"
    if not alias.get("importable") or not alias.get("proven_equivalent"):
        return False, "alias is not both importable and proven equivalent to its target"
    target_row = summary_by_name.get(target)
    if target_row is None:
        return False, "alias target is absent from the public summary"
    if not target_row.get("importable") or text(target_row.get("canonical_symbol")) != canonical:
        return False, "target is not importable with the expected canonical identity"
    if text(alias.get("kind")) != text(target_row.get("kind")):
        return False, "alias and target kinds differ"
    if digest_of(alias.get("layout")) != digest_of(target_row.get("layout")):
        return False, "alias and target layouts differ"
    return True, "alias and target are the same canonical symbol with matching layout"


def summary_has_legacy_name(summary: dict[str, Any], legacy: str) -> bool:
    for row in as_list(summary.get("legacy_names")):
        if isinstance(row, dict) and text(row.get("name")) == legacy:
            return True
    for row in as_list(summary.get("symbols")):
        if not isinstance(row, dict):
            continue
        if text(row.get("symbol")) == legacy:
            return True
        for alias in as_list(row.get("legacy_aliases")):
            if text(alias) == legacy:
                return True
    return False


def due_to_staleness(index: dict[str, Any], summary: dict[str, Any]) -> list[str]:
    """Collect reasons the index/summary can no longer be trusted as complete."""
    out: list[str] = []
    if text(index.get("freshness")) in ("stale", "unknown", "corrupt") or index.get("stale") is True:
        out.append("workspace index is stale or unknown")
    if text(summary.get("freshness")) in ("stale", "unknown", "corrupt") or summary.get("stale") is True:
        out.append("public summary is stale or unknown")
    for dep in as_list(index.get("missing_dependencies")) + as_list(summary.get("missing_dependencies")):
        dep = text(dep.get("name")) if isinstance(dep, dict) else text(dep)
        if dep:
            out.append(f"missing dependency `{dep}`")
    if as_list(index.get("errors")) or as_list(summary.get("errors")):
        out.append("workspace index or public summary reported errors")
    return out


def missing_dependency_reasons(index: dict[str, Any], summary: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for dep in as_list(index.get("missing_dependencies")) + as_list(summary.get("missing_dependencies")):
        dep = text(dep.get("name")) if isinstance(dep, dict) else text(dep)
        if dep:
            out.append(f"missing dependency `{dep}`")
    return out


def call_site_paths(
    symbol: str,
    index: dict[str, Any],
    summary_by_name: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return call sites reachable from the changed symbol, direct or via alias."""
    hits: list[dict[str, Any]] = []
    for row in as_list(index.get("call_sites")):
        if not isinstance(row, dict):
            continue
        target = text(row.get("to"))
        if target == symbol:
            hits.append({**row, "via": "direct", "alias_chain": [symbol]})
            continue
        chain = alias_chain(target, summary_by_name)
        if symbol in chain[1:]:
            hits.append({**row, "via": "reexport", "alias_chain": chain})
    return hits


def definite_sites(sites: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [site for site in sites if site.get("resolved") is True and text(site.get("file"))]


def residual_risk_classification(
    declaration: dict[str, Any],
    definite: list[dict[str, Any]],
    total_sites: int,
    stale_reasons: Iterable[str],
) -> tuple[str, list[str], str]:
    """Map the KOV-1909 classification to a caller impact class.

    `compatible`/`derived_fact_change` with complete coverage is *not* an impact.
    A stale index or missing dependency can never lower a non-compatible
    classification to zero impact; when evidence is missing the fallback is the
    conservative `未知`.
    """
    staleness = list(stale_reasons)
    notes: list[str] = list(staleness)
    classification = text(declaration.get("classification"))
    if classification in ("compatible", "derived_fact_change"):
        if staleness:
            notes.append("compatible declaration cannot be proven clean with stale evidence")
        else:
            return "compatible", notes, "no caller-visible change"
    if classification in ("breaking", "incomparable", "needs_review"):
        if not definite:
            notes.append("non-compatible classification with zero resolved call sites is unresolved")
            return UNKNOWN, notes, "stale or incomplete evidence"
        if total_sites > len(definite):
            notes.append(f"{total_sites - len(definite)} call site(s) lack resolver evidence")
        if classification == "breaking":
            return DEFINITE, notes, "public contract weakened at proven call sites"
        return POTENTIAL, notes, "review required; callers cannot be proven safe"
    notes.append("unrecognized classification from the semantic differ")
    return UNKNOWN, notes, "unrecognized classification"


def build_impact_report(
    report: dict[str, Any],
    summary: dict[str, Any],
    index: dict[str, Any],
    support_window: dict[str, Any],
) -> dict[str, Any]:
    summary_by_name = summary_symbols(summary)
    staleness = due_to_staleness(index, summary)
    resolved_dependencies = set(text(v) for v in as_list(index.get("resolved_dependencies")) if text(v))
    declarations: list[dict[str, Any]] = []
    any_unknown = False
    for raw in as_list(report.get("declarations")):
        if not isinstance(raw, dict):
            continue
        symbol = text(raw.get("symbol")) or text(raw.get("before")) or text(raw.get("after"))
        sites = call_site_paths(symbol, index, summary_by_name)
        proven = definite_sites(sites)
        classification, notes, basis = residual_risk_classification(
            raw, proven, len(sites), staleness
        )
        dep_reasons = missing_dependency_reasons(index, summary)
        if dep_reasons and classification != DEFINITE:
            classification = UNKNOWN
            notes.extend(dep_reasons)
            basis = "missing dependency evidence"
        if classification == UNKNOWN:
            any_unknown = True
        legacy_aliases: list[dict[str, Any]] = []
        for row in as_list(summary.get("symbols")):
            if not isinstance(row, dict):
                continue
            target = text(row.get("alias_of")) or text(row.get("reexport_of"))
            if target != symbol:
                continue
            safe, reason = is_alias_rewrite_safe(text(row.get("symbol")), symbol, summary_by_name)
            legacy_aliases.append({
                "legacy_name": text(row.get("symbol")),
                "canonical_symbol": symbol,
                "lookupable": summary_has_legacy_name(summary, text(row.get("symbol"))),
                "rewrite_allowed": safe,
                "rewrite_blocked_reason": "" if safe else reason,
            })
        declaration = {
            "symbol": symbol,
            "classification": text(raw.get("classification")),
            "impact": classification,
            "basis": basis,
            "notes": notes,
            "changes": [change.get("relation") for change in as_list(raw.get("changes"))
                        if isinstance(change, dict)],
            "call_sites": sites,
            "definite_call_sites": proven,
            "unresolved_call_sites": [site for site in sites if site.get("resolved") is not True],
            "legacy_aliases": legacy_aliases,
        }
        declarations.append(declaration)
    seen_symbols = {text(d.get("symbol")) for d in declarations}
    for dep, users in indexed_dependency_callers(index):
        if dep in resolved_dependencies:
            continue
        for user in users:
            if user in seen_symbols:
                continue
            seen_symbols.add(user)
            declarations.append({
                "symbol": user,
                "classification": "incomparable",
                "impact": UNKNOWN,
                "basis": "dependency not resolved in the workspace index",
                "notes": [f"missing dependency `{dep}` leaves caller `{user}` unresolved"],
                "changes": [],
                "call_sites": [],
                "definite_call_sites": [],
                "unresolved_call_sites": [],
                "legacy_aliases": [],
            })
            any_unknown = True
    counts = {DEFINITE: 0, POTENTIAL: 0, UNKNOWN: 0, "compatible": 0}
    for declaration in declarations:
        counts[declaration["impact"]] = counts.get(declaration["impact"], 0) + 1
    status = "PARTIAL" if any_unknown else ("IMPACTED" if counts[DEFINITE] or counts[POTENTIAL] else "CLEAN")
    return {
        "schema": IMPACT_SCHEMA,
        "schema_version": 1,
        "ticket": "KOV-1910",
        "status": status,
        "inputs": {
            "diff_schema": text(report.get("schema")),
            "summary_schema": text(summary.get("schema")),
            "index_schema": text(index.get("schema")),
            "summary_digest": digest_of(summary),
            "index_digest": digest_of(index),
        },
        "staleness": staleness,
        "missing_dependency_reasons": missing_dependency_reasons(index, summary),
        "counts": counts,
        "declarations": declarations,
        "migration": {
            "auto_rewrite": False,
            "policy": "aliases are never rewritten without canonical-symbol and layout proof",
            "support_window": support_window,
        },
        "rollback": {
            "required": True,
            "steps": [
                "restore the last compatible public-summary snapshot before re-indexing",
                "drop target/.kova/workspace_query.index so the next query rebuilds from live HIR",
                "re-run kova_1910 tests to confirm the caller-impact status is CLEAN",
            ],
        },
        "rules": [
            "term matching alone is never source-breaking; parameter identity and modes decide",
            "a stale index or missing dependency can never report zero impact",
            "unknown evidence is reported as 未知, never as zero",
            "aliases stay lookupable by legacy name but are not rewritten without proof",
        ],
    }


def indexed_dependency_callers(index: dict[str, Any]) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for row in as_list(index.get("missing_dependencies")):
        if not isinstance(row, dict):
            continue
        dep = text(row.get("name"))
        users = [text(u) for u in as_list(row.get("users")) if text(u)]
        if dep and users:
            out.append((dep, users))
    return out


def load_report(args: argparse.Namespace) -> dict[str, Any]:
    if args.diff:
        return read_json(args.diff)
    before = read_json(args.before)
    after = read_json(args.after)
    return CLASSIFY.classify_pair(before, after)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diff", type=Path, help="KOV-1909 report (kova.substitutability.diff.v1)")
    parser.add_argument("--before", type=Path, help="before snapshot if --diff is omitted")
    parser.add_argument("--after", type=Path, help="after snapshot if --diff is omitted")
    parser.add_argument("--summary", type=Path, required=True, help="public summary")
    parser.add_argument("--index", type=Path, required=True, help="workspace index")
    parser.add_argument("--support-window", type=Path, help="optional support window notes")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument("--strict", action="store_true", help="exit 1 when impact is未知 or partial")
    args = parser.parse_args(argv)
    if args.diff is None and (args.before is None or args.after is None):
        parser.error("supply --diff or both --before and --after")
    report = load_report(args)
    summary = read_json(args.summary)
    index = read_json(args.index)
    support = read_json(args.support_window) if args.support_window else {
        "window": "until the next public-summary snapshot is published",
        "rollback": "restore the prior summary and rebuild the workspace index",
    }
    impact = build_impact_report(report, summary, index, support)
    if args.format == "json":
        print(json.dumps(impact, indent=2, ensure_ascii=False))
    else:
        print(f"caller impact: {impact['status']}")
        for declaration in impact["declarations"]:
            print(f"  {declaration['impact']}: {declaration['symbol']} ({declaration['basis']})")
    if args.strict and impact["status"] in ("PARTIAL", "IMPACTED"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
