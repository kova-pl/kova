#!/usr/bin/env python3
"""KOV-1909 API substitutability and semantic-difference classifier.

This is test/tooling only. It compares two public API snapshots without
consulting declaration names to infer compatibility. Stable declaration
identity is keyed by canonical symbol, package, owner, trait, and kind.

Input forms:
  - ``kova.api-surface.v1`` from ``kova inspect api-surface --json``
  - ``keel.analysis.v1`` from ``kova check --emit-analysis``
  - ``kova.query.v3`` result objects
  - a ``{"schema": "kova.substitutability.snapshot.v1", ...}`` test fixture

Classifications:
  compatible       The replacement preserves every observed public promise.
  derived_fact_change
                   Implementation facts changed, but the public promise did
                   not weaken. This is compatible for callers.
  needs_review     Semantics changed in a way that cannot be proved safe from
                   the supplied snapshots. Never folded into compatible.
  breaking         A caller-visible requirement, result, error, ownership,
                   suspension, ABI, or capability promise was weakened.
  incomparable     Stable declaration identity is missing or mismatched.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


SCHEMA = "kova.substitutability.diff.v1"
CLASSIFICATIONS = ("compatible", "derived_fact_change", "needs_review", "breaking", "incomparable")
ORDERING = ("breaking", "incomparable", "needs_review", "derived_fact_change", "compatible")
DEFAULT_TARGET = {
    "triple": "unspecified",
    "pointer_bits": None,
    "abi": "unspecified",
}


class ClassifierError(RuntimeError):
    pass


def _text(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sorted_unique(values: Iterable[Any]) -> list[Any]:
    result: list[Any] = []
    for value in values:
        if value not in result:
            result.append(value)
    try:
        return sorted(result)
    except TypeError:
        return sorted((json.dumps(v, sort_keys=True) for v in result))


def _canonical_symbol(record: dict[str, Any]) -> str:
    canonical = _text(record.get("canonical_symbol"))
    return canonical or _text(record.get("symbol")) or _text(record.get("qualified_name")) or _text(record.get("name"))


def _stable_key(record: dict[str, Any]) -> str:
    symbol = _canonical_symbol(record)
    if not symbol:
        return ""
    package = _text(record.get("package")) or _text(record.get("package_name"))
    owner = _text(record.get("owner")) or _text(record.get("owner_type"))
    trait = _text(record.get("trait")) or _text(record.get("trait_name"))
    kind = _text(record.get("kind"))
    pieces = [symbol]
    if package and not symbol.startswith(package + "."):
        pieces.insert(0, package)
    if owner and owner not in symbol:
        pieces.append("owner=" + owner)
    if trait and trait not in symbol:
        pieces.append("trait=" + trait)
    if kind:
        pieces.append("kind=" + kind)
    return "|".join(pieces)


def load_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ClassifierError(f"cannot read {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise ClassifierError(f"invalid JSON in {path}: {error}") from error


def _target_from_snapshot(document: dict[str, Any]) -> dict[str, Any]:
    target = dict(DEFAULT_TARGET)
    for source in (document.get("target"), _dict(document.get("metadata")).get("target")):
        if isinstance(source, dict):
            target.update({key: value for key, value in source.items() if value not in (None, "")})
    if document.get("target_triple"):
        target["triple"] = _text(document.get("target_triple"))
    if isinstance(document.get("pointer_bytes"), int):
        target["pointer_bits"] = document["pointer_bytes"] * 8
    for key in ("triple", "pointer_bits", "abi"):
        target.setdefault(key, DEFAULT_TARGET[key])
    return target


def _normalize_signature(signature: str) -> str:
    text = re.sub(r"\s+", " ", signature.strip())
    text = text.replace(" ,", ",").replace("[ ", "[").replace(" ]", "]")
    return text


def _params_from_signature(signature: str) -> list[dict[str, Any]]:
    text = _normalize_signature(signature)
    match = re.search(r"\b(?:fn|struct|enum|trait)\s+(?:\$?)([A-Za-z_][A-Za-z0-9_$]*)\s*(?:\[[^\]]*\]\s*)?\((.*?)\)", text)
    if match is None:
        return []
    raw = match.group(2)
    params: list[dict[str, Any]] = []
    depth = 0
    start = 0
    for index, char in enumerate(raw + ","):
        if char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif char == "," and depth == 0:
            part = raw[start:index].strip()
            start = index + 1
            if not part:
                continue
            name = ""
            ty = ""
            if ":" in part:
                head, ty = part.split(":", 1)
                head = head.strip()
                ty = ty.strip()
            else:
                head = part
            parts = head.split()
            mode = "copy"
            mut = False
            move = False
            for token in parts:
                if token == "mut":
                    mode = "borrow_mut"
                    mut = True
                elif token == "move":
                    mode = "move"
                    move = True
                else:
                    name = token
            if not ty:
                ty = name
                name = ""
            params.append({
                "name": name,
                "type": ty,
                "mode": mode,
                "mut": mut,
                "move": move,
            })
    return params


def _signatures_equivalent(before: str, after: str) -> bool:
    """Compare signatures while allowing only the declaration name to differ."""
    def shape(signature: str) -> tuple[str, str]:
        text = _normalize_signature(signature)
        match = re.search(r"(\bfn|\bstruct|\benum|\btrait)\s+\$?([A-Za-z_][A-Za-z0-9_$]*)(\s*\[[^\]]*\])?\s*", text)
        if match is None:
            return text, ""
        return text[:match.start()] + text[match.end():], match.group(2)
    b_shape, b_name = shape(before)
    a_shape, a_name = shape(after)
    return bool(b_name and a_name and b_shape == a_shape)


def _public_guarantees(record: dict[str, Any]) -> list[str]:
    effects = _dict(record.get("effects"))
    direct = effects.get("public_guarantees")
    if isinstance(direct, list):
        return _sorted_unique(_text(v) for v in direct if _text(v))
    annotations = {_text(a.get("name")) for a in _list(record.get("annotations")) if isinstance(a, dict)}
    guarantees: list[str] = []
    if "pure" in annotations:
        guarantees.extend(["no_io", "no_global_mut"])
    if "no_io" in annotations:
        guarantees.append("no_io")
    if "no_alloc" in annotations:
        guarantees.append("no_alloc")
    if "no_suspend" in annotations:
        guarantees.append("no_suspend")
    if "no_panic" in annotations:
        guarantees.append("no_panic")
    return _sorted_unique(guarantees)


def _error_set_from_signature(signature: str) -> list[str]:
    result = re.search(r"->\s*Result\s*\[\s*([^,\]]+)\s*,\s*(.+?)\s*\]\s*$", _normalize_signature(signature))
    if result is None:
        result = re.search(r"Result\s*\[\s*([^,\]]+)\s*,\s*(.+?)\s*\]", _normalize_signature(signature))
    if result is None:
        return []
    raw = result.group(2)
    out: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(raw + ","):
        if char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif char in ",|" and depth == 0:
            part = raw[start:index].strip()
            start = index + 1
            if part and part not in out:
                out.append(part)
    return out


def _call_contract_from_annotation(annotation: dict[str, Any]) -> dict[str, Any]:
    name = _text(annotation.get("name")) or _text(annotation.get("qualified_name")).split(".")[-1]
    args = annotation.get("arguments")
    raw = annotation.get("raw")
    if isinstance(raw, str) and raw:
        args = raw
    contract = {
        "requires": [], "ensures": [], "errors": [], "phase_timeout_fraction": None,
        "total_deadline_ms": None, "deadline_scope": "",
    }
    if name == "requires":
        contract["requires"] = [str(args).strip()] if args is not None else []
    elif name == "ensures":
        contract["ensures"] = [str(args).strip()] if args is not None else []
    elif name == "errors":
        if isinstance(args, list):
            contract["errors"] = [_text(a) for a in args if _text(a)]
        elif args is not None:
            contract["errors"] = [p.strip() for p in str(args).strip("[]").split(",") if p.strip()]
    elif name in ("phase_timeout", "phase_deadline"):
        try:
            contract["phase_timeout_fraction"] = float(args)
        except (TypeError, ValueError):
            contract["phase_timeout_fraction"] = None
        contract["deadline_scope"] = "phase"
    elif name in ("total_deadline", "total_timeout"):
        try:
            contract["total_deadline_ms"] = int(args)
        except (TypeError, ValueError):
            contract["total_deadline_ms"] = None
        contract["deadline_scope"] = "total"
    return contract


def _merge_contracts(record: dict[str, Any]) -> dict[str, Any]:
    contracts = _dict(record.get("contracts"))
    merged = {
        "requires": [],
        "ensures": [],
        "errors": [],
        "phase_timeout_fraction": None,
        "total_deadline_ms": None,
        "deadline_scope": "",
    }
    for key in ("requires", "ensures", "errors"):
        merged[key] = [_text(v) for v in _list(contracts.get(key)) if _text(v)]
    for key in ("phase_timeout_fraction", "total_deadline_ms", "deadline_scope"):
        if contracts.get(key) not in (None, "", []):
            merged[key] = contracts[key]
    explicit = record.get("call")
    if isinstance(explicit, dict):
        for key in merged:
            if key in explicit:
                merged[key] = explicit[key]
    for annotation in _list(record.get("annotations")):
        if isinstance(annotation, dict):
            part = _call_contract_from_annotation(annotation)
            for key, value in part.items():
                if value not in (None, "", []):
                    if key in ("requires", "ensures", "errors"):
                        merged[key] = _sorted_unique([*merged[key], *value])
                    else:
                        merged[key] = value
    for alias, key in (("return_guarantees", "ensures"), ("failures", "errors"), ("return_errors", "errors")):
        values = record.get(alias)
        if isinstance(values, list):
            merged[key] = _sorted_unique([*merged[key], *[_text(v) for v in values if _text(v)]])
    return merged


def _normalize_record(record: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    contract = _dict(record.get("contract")) if "contract" in record else record
    merged = dict(record)
    merged.update(contract)
    declared_target = dict(target)
    if isinstance(merged.get("target"), dict):
        declared_target.update({k: v for k, v in merged["target"].items() if v not in (None, "")})
    signature = _text(merged.get("signature"))
    ownership = _dict(merged.get("ownership"))
    explicit_params = _list(merged.get("params"))
    if not explicit_params:
        explicit_params = _list(ownership.get("params"))
    sig_params = _params_from_signature(signature)
    param_norm = []
    for param in explicit_params:
        if not isinstance(param, dict):
            continue
        mode = _text(param.get("mode"))
        if not mode:
            if param.get("move"):
                mode = "move"
            elif param.get("mut"):
                mode = "borrow_mut"
            else:
                mode = "copy"
        param_norm.append({
            "name": _text(param.get("name")),
            "type": _text(param.get("type")) or _text(param.get("type_ref")),
            "mode": mode,
            "mut": bool(param.get("mut")),
            "move": bool(param.get("move")),
        })
    signature_params = []
    for param in sig_params:
        signature_params.append({
            "name": param.get("name"),
            "type": param.get("type"),
            "mode": param.get("mode"),
            "mut": param.get("mut"),
            "move": param.get("move"),
        })
    effects = _dict(merged.get("effects"))
    inferred = _dict(effects.get("inferred_facts"))
    if inferred:
        inferred_may = [_text(v) for v in _list(inferred.get("may")) if _text(v)]
        implied = _dict(merged.get("implied_facts"))
        if implied:
            inferred_may = _sorted_unique([*inferred_may, *[_text(v) for v in _list(implied.get("may")) if _text(v)]])
    else:
        inferred_may = []
        for name in ("may_suspend", "may_io", "may_alloc", "may_panic", "impure"):
            if merged.get(name):
                inferred_may.append(name)
        for item in _list(effects.get("inferred_effects")):
            item = _text(item)
            inferred_may.append({"impure": "may_global_mut"}.get(item, item))
        if merged.get("may_suspend"):
            inferred_may.append("may_suspend")
        inferred_may = _sorted_unique(i for i in inferred_may if i)
    call_contract = _merge_contracts(merged)
    error_set = _sorted_unique([*call_contract.get("errors", []), *_error_set_from_signature(signature)])
    smoke_result = _text(merged.get("fail_return_smoke"))
    return_guarantees = _list(merged.get("return_guarantees"))
    if not return_guarantees:
        return_guarantees = [_text(v) for v in call_contract.get("ensures", []) if _text(v)]
    return {
        "key": _stable_key(merged),
        "symbol": _canonical_symbol(merged),
        "kind": _text(merged.get("kind")),
        "signature": signature,
        "target": declared_target,
        "params": param_norm,
        "signature_params": signature_params,
        "ownership": {
            "kind": _text(ownership.get("kind")),
            "is_unique": bool(ownership.get("is_unique")),
            "is_copy": bool(ownership.get("is_copy")),
            "is_send": bool(ownership.get("is_send")),
            "is_sync": bool(ownership.get("is_sync")),
            "is_thread_bound": bool(ownership.get("is_thread_bound")),
            "destructor": _text(ownership.get("destructor")),
        },
        "effects": {
            "public_guarantees": _public_guarantees(merged),
            "inferred_may": inferred_may,
            "status": _text(effects.get("status")),
            "l3_entry_abi": _text(effects.get("l3_entry_abi")),
            "may_suspend": bool(merged.get("may_suspend")) or bool(effects.get("may_suspend")) or
                           "may_suspend" in inferred_may,
        },
        "call": call_contract,
        "errors": error_set,
        "fail_return_value": _text(merged.get("fail_return_value")),
        "fail_return": _dict(merged.get("fail_return")),
        "fail_return_smoke": smoke_result,
        "return_guarantees": return_guarantees,
        "nominal": _dict(merged.get("nominal")),
        "input": _dict(merged.get("input")),
        "output": _dict(merged.get("output")),
        "semantics": _dict(merged.get("semantics")),
        "compat": _dict(merged.get("compat")),
        "aspect": _dict(merged.get("aspect")),
        "clone": _dict(merged.get("clone")),
        "layout": _dict(merged.get("layout")),
        "cost": _dict(merged.get("cost")),
        "call_sites": [_text(v) for v in _list(merged.get("call_sites")) if _text(v)],
        "annotation": _dict(merged.get("annotation")),
        "impl": _dict(merged.get("impl")),
        "raw": merged,
    }


def normalize_snapshot(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise ClassifierError("snapshot must be a JSON object")
    schema = _text(document.get("schema"))
    if schema == "kova.substitutability.snapshot.v1":
        target = _target_from_snapshot(document)
        declarations = [_normalize_record(r, target) for r in _list(document.get("declarations")) if isinstance(r, dict)]
        return {
            "schema": schema,
            "version": _text(document.get("version")),
            "target": target,
            "declarations": declarations,
            "perf_hints": _list(document.get("perf_hints")),
        }
    if schema == "kova.api-surface.v1":
        target = _target_from_snapshot(document)
        declarations = [_normalize_record(r, target) for r in _list(document.get("symbols")) if isinstance(r, dict)]
        return {
            "schema": schema,
            "version": _text(_dict(document.get("metadata")).get("compiler_version")),
            "target": target,
            "declarations": declarations,
            "perf_hints": [],
        }
    if schema == "keel.analysis.v1":
        target = _target_from_snapshot(document)
        declarations = []
        for record in _list(document.get("functions")):
            if isinstance(record, dict) and record.get("pub") and not record.get("synthetic"):
                declarations.append(_normalize_record(record, target))
        for record in _list(document.get("structs")):
            if isinstance(record, dict) and record.get("pub") and not record.get("synthetic"):
                declarations.append(_normalize_record(record, target))
        for record in _list(document.get("enums")):
            if isinstance(record, dict) and record.get("pub") and not record.get("synthetic"):
                declarations.append(_normalize_record(record, target))
        return {
            "schema": schema,
            "version": _text(document.get("compiler_version")),
            "target": target,
            "declarations": declarations,
            "perf_hints": [],
        }
    if schema == "kova.query.v3":
        target = _target_from_snapshot(document)
        return {
            "schema": schema,
            "version": _text(_dict(document.get("metadata")).get("compiler_version")),
            "target": target,
            "declarations": [_normalize_record(document, target)],
            "perf_hints": [],
        }
    if isinstance(document.get("declarations"), list):
        target = _target_from_snapshot(document)
        return {
            "schema": schema,
            "version": _text(document.get("version")),
            "target": target,
            "declarations": [_normalize_record(r, target) for r in _list(document.get("declarations")) if isinstance(r, dict)],
            "perf_hints": _list(document.get("perf_hints")),
        }
    raise ClassifierError(f"unsupported snapshot schema: {schema or '<missing>'}")


@dataclass
class DeclarationResult:
    key: str
    symbol: str
    classification: str
    reasons: list[str] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)
    perf_hints: list[dict[str, Any]] = field(default_factory=list)
    before: str | None = None
    after: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "symbol": self.symbol,
            "classification": self.classification,
            "reasons": self.reasons,
            "changes": self.changes,
            "perf_hints": self.perf_hints,
            "before": self.before,
            "after": self.after,
        }


def _worst(*classes: str) -> str:
    return min(classes, key=lambda value: ORDERING.index(value))


def _add(result: DeclarationResult, classification: str, relation: str, detail: str,
         before: Any = None, after: Any = None) -> None:
    result.classification = _worst(result.classification, classification)
    if detail not in result.reasons:
        result.reasons.append(detail)
    change: dict[str, Any] = {"relation": relation, "classification": classification, "reason": detail}
    if before is not None or after is not None:
        change["before"] = before
        change["after"] = after
    result.changes.append(change)


def _same_target(before: dict[str, Any], after: dict[str, Any]) -> bool:
    for key in ("triple", "pointer_bits", "abi"):
        b = before.get(key)
        a = after.get(key)
        if b in (None, "", "unspecified") or a in (None, "", "unspecified"):
            continue
        if b != a:
            return False
    return True


def _compare_params(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b_params = before.get("params", [])
    a_params = after.get("params", [])
    b_by_name = {(p.get("name") or p.get("type")): p for p in b_params if isinstance(p, dict) and (p.get("name") or p.get("type"))}
    a_by_name = {(p.get("name") or p.get("type")): p for p in a_params if isinstance(p, dict) and (p.get("name") or p.get("type"))}
    if not b_by_name and not a_by_name:
        b_by_name = {p.get("name"): p for p in before.get("signature_params", []) if isinstance(p, dict) and p.get("name")}
        a_by_name = {p.get("name"): p for p in after.get("signature_params", []) if isinstance(p, dict) and p.get("name")}
    if set(b_by_name) != set(a_by_name):
        _add(result, "breaking", "parameter_set", "parameter set changed", sorted(b_by_name), sorted(a_by_name))
        return
    for name, b in b_by_name.items():
        a = a_by_name[name]
        if b.get("type") != a.get("type"):
            _add(result, "breaking", "parameter_type", f"parameter `{name}` type changed",
                 b.get("type"), a.get("type"))
        b_mode = b.get("mode")
        a_mode = a.get("mode")
        if b_mode == a_mode:
            continue
        if b_mode == "copy" and a_mode in ("move", "borrow", "borrow_mut"):
            _add(result, "breaking", "precondition", f"parameter `{name}` changed from copy to {a_mode}",
                 b_mode, a_mode)
        elif b_mode in ("borrow",) and a_mode in ("move", "borrow_mut"):
            _add(result, "breaking", "precondition", f"parameter `{name}` borrow became {a_mode}",
                 b_mode, a_mode)
        elif b_mode == "borrow_mut" and a_mode == "move":
            _add(result, "needs_review", "precondition", f"parameter `{name}` exclusive borrow became move",
                 b_mode, a_mode)
        else:
            _add(result, "needs_review", "precondition", f"parameter `{name}` changed ownership mode",
                 b_mode, a_mode)


def _compare_effects(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = before["effects"]
    a = after["effects"]
    b_guar = set(b.get("public_guarantees") or [])
    a_guar = set(a.get("public_guarantees") or [])
    lost = _sorted_unique(b_guar - a_guar)
    gained = _sorted_unique(a_guar - b_guar)
    if lost:
        _add(result, "breaking", "public_promise", "public guarantee weakened: " + ", ".join(lost),
             sorted(b_guar), sorted(a_guar))
    if gained:
        _add(result, "compatible", "public_promise", "public guarantee strengthened: " + ", ".join(gained),
             sorted(b_guar), sorted(a_guar))
    b_inf = set(b.get("inferred_may") or [])
    a_inf = set(a.get("inferred_may") or [])
    if lost:
        new_facts = _sorted_unique(a_inf - b_inf)
        if new_facts:
            result.perf_hints.append({
                "kind": "derived_effect_fact",
                "reason": "public promise changed; inferred implementation facts must not be used as a substitute",
                "before_may": sorted(b_inf),
                "after_may": sorted(a_inf),
            })
    if a_inf != b_inf:
        result.perf_hints.append({
            "kind": "derived_effect_fact",
            "reason": "inferred effect set changed without weakening the public promise",
            "before_may": sorted(b_inf),
            "after_may": sorted(a_inf),
        })
    b_abi = _text(b.get("l3_entry_abi"))
    a_abi = _text(a.get("l3_entry_abi"))
    if b_abi and a_abi and b_abi != a_abi:
        _add(result, "breaking", "abi", "l3_entry_abi changed", b_abi, a_abi)
    b_susp = bool(b.get("may_suspend"))
    a_susp = bool(a.get("may_suspend"))
    if not b_susp and a_susp:
        result.perf_hints.append({
            "kind": "derived_effect_fact",
            "reason": "implementation gained suspension but no public guarantee was weakened",
            "before_may": sorted(b_inf),
            "after_may": sorted(a_inf),
        })
        _add(result, "derived_fact_change", "suspension", "implementation gained suspension", False, True)
    elif b_susp and not a_susp:
        result.perf_hints.append({
            "kind": "derived_effect_fact",
            "reason": "implementation lost suspension without a public promise change",
            "before_may": sorted(b_inf),
            "after_may": sorted(a_inf),
        })
        _add(result, "compatible", "suspension", "implementation lost suspension", True, False)


def _compare_semantics(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = _dict(before.get("semantics"))
    a = _dict(after.get("semantics"))
    if not b and not a:
        return
    for key in _sorted_unique([*b.keys(), *a.keys()]):
        if b.get(key) == a.get(key):
            continue
        if key in ("lifecycle", "query_or_close", "failure_policy", "deadline_scope"):
            _add(result, "breaking", "semantics", f"semantic role `{key}` changed",
                 b.get(key), a.get(key))
        elif key in ("derived_fact",):
            _add(result, "derived_fact_change", "derived_fact", f"derived fact `{key}` changed",
                 b.get(key), a.get(key))
        else:
            _add(result, "needs_review", "semantics", f"semantic attribute `{key}` changed",
                 b.get(key), a.get(key))


def _compare_call(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = before.get("call", {})
    a = after.get("call", {})
    b_req = _sorted_unique(_text(v) for v in _list(b.get("requires")) if _text(v))
    a_req = _sorted_unique(_text(v) for v in _list(a.get("requires")) if _text(v))
    added = [item for item in a_req if item not in b_req]
    removed = [item for item in b_req if item not in a_req]
    if added:
        tightened = False
        if tightened:
            _add(result, "breaking", "input", "input domain tightened: " + ", ".join(added),
                 sorted(b_req), sorted(a_req))
        else:
            _add(result, "breaking", "precondition", "added call precondition: " + ", ".join(added),
                 sorted(b_req), sorted(a_req))
    if removed:
        _add(result, "compatible", "precondition", "removed call precondition: " + ", ".join(removed),
             sorted(b_req), sorted(a_req))
    b_ens = _sorted_unique(_text(v) for v in _list(b.get("ensures")) if _text(v))
    a_ens = _sorted_unique(_text(v) for v in _list(a.get("ensures")) if _text(v))
    added_ens = [item for item in a_ens if item not in b_ens]
    lost_ens = [item for item in b_ens if item not in a_ens]
    if lost_ens:
        _add(result, "breaking", "return_guarantee", "return guarantee weakened: " + ", ".join(lost_ens),
             sorted(b_ens), sorted(a_ens))
    b_err = set(before.get("errors") or [])
    a_err = set(after.get("errors") or [])
    widened = _sorted_unique(a_err - b_err)
    narrowed = _sorted_unique(b_err - a_err)
    if widened:
        _add(result, "breaking", "error_set", "error set widened: " + ", ".join(widened),
             sorted(b_err), sorted(a_err))
    if narrowed and not widened:
        _add(result, "needs_review", "error_set", "error set narrowed: " + ", ".join(narrowed),
             sorted(b_err), sorted(a_err))
    b_phase = b.get("phase_timeout_fraction")
    a_phase = a.get("phase_timeout_fraction")
    b_total = b.get("total_deadline_ms")
    a_total = a.get("total_deadline_ms")
    b_scope = _text(b.get("deadline_scope"))
    a_scope = _text(a.get("deadline_scope"))
    if b_phase != a_phase and (b_phase is not None or a_phase is not None):
        _add(result, "breaking", "deadline", "phase timeout changed", b_phase, a_phase)
    if b_total != a_total and (b_total is not None or a_total is not None):
        if b_total is not None and a_total is not None and int(a_total) < int(b_total):
            _add(result, "breaking", "deadline", "total deadline tightened", b_total, a_total)
        elif b_total is not None and a_total is not None and int(a_total) > int(b_total):
            _add(result, "needs_review", "deadline", "total deadline loosened", b_total, a_total)
    if b_scope != a_scope and (b_scope or a_scope):
        _add(result, "breaking", "deadline_scope", "deadline scope changed", b_scope, a_scope)
    b_fail = _text(before.get("fail_return_value"))
    a_fail = _text(after.get("fail_return_value"))
    b_fatal = _dict(before.get("fail_return")).get("fatal")
    a_fatal = _dict(after.get("fail_return")).get("fatal")
    if b_fatal is not None or a_fatal is not None:
        if bool(a_fatal) and not bool(b_fatal):
            _add(result, "breaking", "error_path", "failure became fatal",
                 b_fatal, a_fatal)
    if (b_fail or a_fail) and b_fail != a_fail:
        _add(result, "breaking", "error_path", "failure return value changed", b_fail, a_fail)
    b_smoke = _text(before.get("fail_return_smoke"))
    a_smoke = _text(after.get("fail_return_smoke"))
    if (b_smoke or a_smoke) and b_smoke != a_smoke:
        if a_smoke == "drop" or b_smoke != a_smoke:
            _add(result, "breaking", "error_path", "failure path changed to drop or different return",
                 b_smoke, a_smoke)


def _compare_ownership(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = before["ownership"]
    a = after["ownership"]
    for key in ("is_unique", "is_copy", "is_send", "is_sync", "is_thread_bound"):
        if b.get(key) != a.get(key):
            if key in ("is_send", "is_sync") and bool(b.get(key)) and not bool(a.get(key)):
                cls = "breaking"
            elif key == "is_copy" and bool(b.get(key)) and not bool(a.get(key)):
                cls = "breaking"
            elif key == "is_unique" and not bool(b.get(key)) and bool(a.get(key)):
                cls = "breaking"
            elif key == "is_thread_bound" and bool(a.get(key)):
                cls = "breaking"
            else:
                cls = "needs_review"
            _add(result, cls, "ownership", f"{key} changed", b.get(key), a.get(key))
    if _text(b.get("kind")) != _text(a.get("kind")):
        _add(result, "needs_review", "ownership", "ownership kind changed", b.get("kind"), a.get("kind"))
    if _text(b.get("destructor")) != _text(a.get("destructor")):
        if _text(b.get("destructor")) and not _text(a.get("destructor")):
            _add(result, "breaking", "ownership", "destructor guarantee removed",
                 b.get("destructor"), a.get("destructor"))
        else:
            _add(result, "needs_review", "ownership", "destructor changed",
                 b.get("destructor"), a.get("destructor"))


def _compare_nominal(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = _dict(before.get("nominal"))
    a = _dict(after.get("nominal"))
    b_in = _dict(b.get("input")) if b else _dict(before.get("input"))
    a_in = _dict(a.get("input")) if a else _dict(after.get("input"))
    b_out = _dict(b.get("output")) or _dict(before.get("output"))
    a_out = _dict(a.get("output")) or _dict(after.get("output"))
    if not b and not a and not b_in and not a_in and not b_out and not a_out:
        return
    b_layout = _dict(b.get("layout"))
    a_layout = _dict(a.get("layout"))
    if _dict(before.get("layout")) or _dict(after.get("layout")):
        b_layout = _dict(before.get("layout"))
        a_layout = _dict(after.get("layout"))
    if b_layout and a_layout and b_layout == a_layout and _text(b.get("name")) != _text(a.get("name")):
        _add(result, "breaking", "nominal_type", "same-layout data were assigned a distinct nominal type",
             _text(b.get("name")), _text(a.get("name")))
    if b_in and a_in:
        if a_in.get("accepts") is not None and b_in.get("accepts") is not None:
            _add(result, "breaking", "input", "input domain tightened",
                 b_in.get("accepts"), a_in.get("accepts"))
        if a_in.get("precondition") and not b_in.get("precondition"):
            _add(result, "breaking", "input", "new input precondition", None, a_in.get("precondition"))
    if b_out and a_out:
        if a_out.get("produces") is not None and b_out.get("produces") is not None:
            _add(result, "needs_review", "output", "output domain widened",
                 b_out.get("produces"), a_out.get("produces"))
        if b_out.get("guarantee") and not a_out.get("guarantee"):
            _add(result, "breaking", "output", "output guarantee removed",
                 b_out.get("guarantee"), a_out.get("guarantee"))


def _compare_impl(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = _dict(before.get("impl"))
    a = _dict(after.get("impl"))
    b_body = b.get("body_digest") or _dict(before.get("raw")).get("body_digest")
    a_body = a.get("body_digest") or _dict(after.get("raw")).get("body_digest")
    if b_body and a_body and b_body != a_body:
        _add(result, "derived_fact_change", "implementation", "implementation facts changed", b_body, a_body)


def _compare_compat_metadata(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = _dict(before.get("compat"))
    a = _dict(after.get("compat"))
    if not b and not a:
        return
    for key in _sorted_unique([*b.keys(), *a.keys()]):
        if key in ("public_promise", "derived_fact", "backend_hint"):
            continue
        if b.get(key) != a.get(key):
            cls = _text(a.get(key)) if _text(a.get(key)) in CLASSIFICATIONS else "needs_review"
            _add(result, cls, "semantic_metadata", f"{key} changed", b.get(key), a.get(key))
    if b.get("derived_fact") != a.get("derived_fact") and b.get("derived_fact") is not None:
        _add(result, "derived_fact_change", "derived_fact", "derived fact changed",
             b.get("derived_fact"), a.get("derived_fact"))
    if b.get("public_promise") != a.get("public_promise") and b.get("public_promise") is not None:
        _add(result, "breaking", "public_promise", "public promise weakened",
             b.get("public_promise"), a.get("public_promise"))


def _compare_aspect(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = _dict(before.get("aspect"))
    a = _dict(after.get("aspect"))
    if not b and not a:
        return
    for key in ("execution_order", "call_count", "error_path", "call_path", "derived_fact"):
        if b.get(key) != a.get(key) and (b.get(key) is not None or a.get(key) is not None):
            cls = "derived_fact_change" if key == "derived_fact" else "breaking"
            _add(result, cls, "aspect", f"aspect {key} changed", b.get(key), a.get(key))
            if key == "error_path":
                _add(result, "breaking", "error_path", "aspect error path changed", b.get(key), a.get(key))
    for key in ("callback_timing", "may_suspend", "may_panic", "may_io"):
        if bool(b.get(key)) != bool(a.get(key)):
            _add(result, "breaking", "aspect", f"aspect public behavior `{key}` changed",
                 bool(b.get(key)), bool(a.get(key)))


def _compare_clone(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    b = _dict(before.get("clone"))
    a = _dict(after.get("clone"))
    if not b and not a:
        return
    before_copy = bool(_dict(before.get("ownership")).get("is_copy")) or bool(b.get("is_copy"))
    after_copy = bool(_dict(after.get("ownership")).get("is_copy")) or bool(a.get("is_copy"))
    bd = _text(b.get("derive")) or ("copy" if before_copy else "")
    ad = _text(a.get("derive")) or ("copy" if after_copy else "")
    if bd != ad:
        if bd == "copy" and ad != "copy":
            _add(result, "breaking", "copy", "Copy capability tightened or removed", bd, ad)
        elif bd != "copy" and ad == "copy":
            _add(result, "compatible", "copy", "Copy capability added", bd, ad)
        else:
            _add(result, "needs_review", "clone", "Clone/Copy derivation changed", bd, ad)
    for key in ("condition", "success", "failure", "can_fail", "panic_free", "allocation", "cost"):
        if b.get(key) != a.get(key) and (b.get(key) is not None or a.get(key) is not None):
            if key in ("condition", "failure", "can_fail", "panic_free"):
                cls = "breaking"
            elif key in ("allocation",):
                cls = "needs_review"
            else:
                cls = "derived_fact_change"
            _add(result, cls, "clone", f"Clone {key} changed", b.get(key), a.get(key))


def _compare_layout_cost(before: dict[str, Any], after: dict[str, Any], result: DeclarationResult) -> None:
    before_nominal = _dict(before.get("nominal"))
    after_nominal = _dict(after.get("nominal"))
    b_layout = _dict(before.get("layout"))
    a_layout = _dict(after.get("layout"))
    if before_nominal:
        b_layout = b_layout or _dict(before_nominal.get("layout"))
    if after_nominal:
        a_layout = a_layout or _dict(after_nominal.get("layout"))
    if b_layout and a_layout and b_layout != a_layout:
        b_nominal = _dict(before.get("nominal"))
        a_nominal = _dict(after.get("nominal"))
        if b_nominal and a_nominal and _text(b_nominal.get("name")) != _text(a_nominal.get("name")):
            result.perf_hints.append({
                "kind": "cost_only",
                "reason": "layout and backend cost changed while the nominal type identity also changed",
                "before": b_layout,
                "after": a_layout,
            })
        elif not b_nominal and not a_nominal:
            result.perf_hints.append({
                "kind": "cost_only",
                "reason": "layout changed without a public capability change; backend hints are not compatibility guarantees",
                "before": b_layout,
                "after": a_layout,
            })
            if result.classification == "compatible":
                result.classification = "derived_fact_change"
        else:
            _add(result, "needs_review", "layout", "layout changed", b_layout, a_layout)
    b_cost = _dict(before.get("cost"))
    a_cost = _dict(after.get("cost"))
    if b_cost and a_cost and b_cost != a_cost:
        result.perf_hints.append({
            "kind": "cost_only",
            "reason": "cost or layout changed without a new public capability promise",
            "before": b_cost,
            "after": a_cost,
        })
        if result.classification == "compatible":
            result.classification = "derived_fact_change"


def compare_declaration(before: dict[str, Any], after: dict[str, Any],
                        target_ok: bool = True, target_detail: str = "") -> DeclarationResult:
    before_target = before.get("target") or {}
    after_target = after.get("target") or {}
    if not _same_target(before_target, after_target):
        target_ok = False
        target_detail = "declaration target or ABI differs"
    result = DeclarationResult(key=before.get("key") or after.get("key") or "",
                               symbol=before.get("symbol") or after.get("symbol") or "",
                               classification="compatible",
                               before=before.get("symbol"), after=after.get("symbol"))
    if before.get("key") != after.get("key"):
        relation = "signature" if _signatures_equivalent(before.get("signature", ""), after.get("signature", "")) else "identity"
        _add(result, "incomparable", relation, "stable declaration identity changed",
             before.get("key"), after.get("key"))
        return result
    if not target_ok:
        _add(result, "incomparable", "target", target_detail or "snapshot targets differ",
             before.get("target"), after.get("target"))
        return result
    b_sig = _text(before.get("signature"))
    a_sig = _text(after.get("signature"))
    if b_sig and a_sig and b_sig != a_sig:
        _add(result, "incomparable", "signature", "signature declaration identity changed",
             b_sig, a_sig)
        return result
    _compare_params(before, after, result)
    _compare_effects(before, after, result)
    _compare_call(before, after, result)
    _compare_ownership(before, after, result)
    _compare_nominal(before, after, result)
    _compare_impl(before, after, result)
    _compare_semantics(before, after, result)
    _compare_compat_metadata(before, after, result)
    _compare_aspect(before, after, result)
    _compare_clone(before, after, result)
    _compare_layout_cost(before, after, result)
    if result.classification == "compatible" and result.perf_hints:
        kinds = {h.get("kind") for h in result.perf_hints if isinstance(h, dict)}
        if "derived_effect_fact" in kinds or "derived_fact" in kinds or "cost_only" in kinds:
            result.classification = "derived_fact_change"
    return result


def classify_pair(before_document: Any, after_document: Any) -> dict[str, Any]:
    before = normalize_snapshot(before_document)
    after = normalize_snapshot(after_document)
    target_ok = _same_target(before["target"], after["target"])
    target_detail = "snapshot target or ABI differs"
    before_by_key = {r["key"]: r for r in before["declarations"] if r.get("key")}
    after_by_key = {r["key"]: r for r in after["declarations"] if r.get("key")}
    results: list[DeclarationResult] = []
    if len(before_by_key) == 1 and len(after_by_key) == 1 and set(before_by_key) != set(after_by_key):
        b = next(iter(before_by_key.values()))
        a = next(iter(after_by_key.values()))
        if b.get("kind") == a.get("kind") and _signatures_equivalent(b.get("signature", ""), a.get("signature", "")):
            r = compare_declaration(b, a, target_ok, target_detail)
            results.append(r)
            before_by_key.clear()
            after_by_key.clear()
    for key in _sorted_unique([*before_by_key.keys(), *after_by_key.keys()]):
        b = before_by_key.get(key)
        a = after_by_key.get(key)
        if b is None:
            r = DeclarationResult(key, a["symbol"], "compatible", [], [], [], None, a["symbol"])
            r.reasons.append("new public declaration added")
            r.changes.append({"relation": "public_surface", "classification": "compatible",
                              "reason": "new public declaration added"})
            results.append(r)
            continue
        if a is None:
            r = DeclarationResult(key, b["symbol"], "breaking", [], [], [], b["symbol"], None)
            r.reasons.append("public declaration removed")
            r.changes.append({"relation": "public_surface", "classification": "breaking",
                              "reason": "public declaration removed"})
            results.append(r)
            continue
        results.append(compare_declaration(b, a, target_ok, target_detail))
    counts = {name: 0 for name in CLASSIFICATIONS}
    for result in results:
        counts[result.classification] += 1
    global_hints: list[dict[str, Any]] = []
    for hint in before.get("perf_hints", []) + after.get("perf_hints", []):
        if isinstance(hint, dict) and hint not in global_hints:
            global_hints.append(hint)
    if not target_ok:
        counts["incomparable"] += 1
    return {
        "schema": SCHEMA,
        "schema_version": 1,
        "ok": counts["breaking"] == 0 and counts["incomparable"] == 0 and counts["needs_review"] == 0,
        "before": {"schema": before["schema"], "version": before["version"],
                   "target": before["declarations"][0]["target"] if before["declarations"] else before["target"]},
        "after": {"schema": after["schema"], "version": after["version"],
                  "target": after["declarations"][0]["target"] if after["declarations"] else after["target"]},
        "target_identity_preserved": target_ok,
        "counts": counts,
        "declarations": [result.as_json() for result in results],
        "performance_hints": global_hints,
        "call_site_recovery": [
            {"symbol": result.get("after") or result.get("symbol"),
             "call_sites": [_text(v) for v in _list((after_by_key.get(result.get("key"), {}) or {}).get("call_sites")) if _text(v)]}
            for result in [r.as_json() for r in results]
            if result.get("classification") in ("breaking", "incomparable")
        ],
        "rules": [
            "stable identity is canonical symbol, package, owner, trait and kind; names alone never prove equivalence",
            "inferred facts and backend optimization options are hints, not public compatibility guarantees",
            "unknown or unprovable semantic changes classify as needs_review or incomparable, never compatible",
        ],
    }


def render_text(report: dict[str, Any]) -> str:
    lines = [
        f"substitutability: {'COMPATIBLE' if report['ok'] else 'NOT COMPATIBLE'}",
        "counts: " + ", ".join(f"{key}={report['counts'][key]}" for key in CLASSIFICATIONS),
    ]
    for result in report.get("declarations", []):
        if not isinstance(result, dict):
            continue
        lines.append(f"{result['classification']}: {result['symbol']}")
        for reason in result.get("reasons", []):
            lines.append(f"  - {reason}")
        for hint in result.get("perf_hints", []):
            lines.append(f"  perf-hint: {hint.get('kind')}: {hint.get('reason')}")
    for hint in report.get("performance_hints", []):
        lines.append(f"perf-hint: {hint.get('kind')}: {hint.get('reason')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--after", required=True, type=Path)
    parser.add_argument("--format", choices=("json", "text"), default="json")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless all declarations are compatible; derived facts may still differ")
    args = parser.parse_args(argv)
    try:
        report = classify_pair(load_json_file(args.before), load_json_file(args.after))
    except ClassifierError as error:
        print(f"substitutability: {error}", file=sys.stderr)
        return 2
    output = json.dumps(report, indent=2) if args.format == "json" else render_text(report)
    print(output)
    if args.strict and not report["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
