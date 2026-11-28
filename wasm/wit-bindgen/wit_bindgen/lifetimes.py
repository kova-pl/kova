"""Component resource-handle lifetime checking for generated fixtures."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Iterable


class LifetimeError(ValueError):
    code = "lifetime-error"

    def __init__(self, message: str, handle: str | None = None):
        self.handle = handle
        super().__init__(message)

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": False,
            "error": self.code,
            "message": str(self),
            "handle": self.handle,
        }


class DuplicateHandleError(LifetimeError):
    code = "duplicate-handle"


class UnknownHandleError(LifetimeError):
    code = "unknown-handle"


class WrongOwnershipError(LifetimeError):
    code = "wrong-ownership"


class DoubleDropError(LifetimeError):
    code = "double-drop"


class LeakedOwnedHandleError(LifetimeError):
    code = "leaked-owned-handle"


class LeakedBorrowError(LifetimeError):
    code = "leaked-borrow"


class BorrowOutlivesOwnerError(LifetimeError):
    code = "borrow-outlives-owner"


class UnknownResourceError(LifetimeError):
    code = "unknown-resource"


@dataclass(frozen=True)
class TraceEvent:
    kind: str
    handle: str
    owner: str | None = None
    resource: str | None = None
    line: int | None = None


@dataclass
class LifetimeSummary:
    owned_acquired: int = 0
    owned_dropped: int = 0
    borrows_acquired: int = 0
    borrows_released: int = 0

    def as_dict(self, *, ok: bool) -> dict[str, object]:
        return {
            "ok": ok,
            "owned_acquired": self.owned_acquired,
            "owned_dropped": self.owned_dropped,
            "borrows_acquired": self.borrows_acquired,
            "borrows_released": self.borrows_released,
        }


def _handle_table_aliases(document: dict[str, object] | None) -> dict[str, str] | None:
    if document is None:
        return None
    values: dict[str, str] = {}
    ambiguous: set[str] = set()

    def add(alias: object, resource_id: str) -> None:
        if not isinstance(alias, str) or not alias:
            return
        previous = values.get(alias)
        if previous is not None and previous != resource_id:
            ambiguous.add(alias)
            return
        values[alias] = resource_id

    resources = document.get("resources", [])
    if not isinstance(resources, list):
        raise ValueError("handle table resources must be a list")
    for resource in resources:
        if not isinstance(resource, dict):
            raise ValueError("handle table resource must be an object")
        resource_id = resource.get("id")
        if not isinstance(resource_id, str) or not resource_id:
            raise ValueError("handle table resource id is missing")
        for key in ("id", "component_id", "name"):
            add(resource.get(key), resource_id)
        own = resource.get("own", {})
        borrow = resource.get("borrow", {})
        if isinstance(own, dict):
            for key in ("c_type", "keel_type"):
                add(own.get(key), resource_id)
        if isinstance(borrow, dict):
            for key in ("c_type", "keel_type"):
                add(borrow.get(key), resource_id)
    aliases = document.get("aliases", [])
    if isinstance(aliases, list):
        for alias in aliases:
            if not isinstance(alias, dict):
                continue
            resource_id = alias.get("resource")
            if not isinstance(resource_id, str):
                continue
            for key in ("alias", "component_id", "own_c_type", "borrow_c_type"):
                add(alias.get(key), resource_id)
    for alias in ambiguous:
        values.pop(alias, None)
    return values


def check_events(
    events: Iterable[TraceEvent],
    *,
    handles_document: dict[str, object] | None = None,
) -> LifetimeSummary:
    allowed_resources = _handle_table_aliases(handles_document)
    owned: dict[str, str | None] = {}
    borrows: dict[str, tuple[str, str | None]] = {}
    dropped: set[str] = set()
    released: set[str] = set()
    summary = LifetimeSummary()

    def canonical_resource(resource: str | None, event: TraceEvent) -> str | None:
        if resource is None or allowed_resources is None:
            return resource
        canonical = allowed_resources.get(resource)
        if canonical is None:
            raise UnknownResourceError(
                f"line {event.line}: unknown resource {resource!r}",
                event.handle,
            )
        return canonical

    for event in events:
        resource = canonical_resource(event.resource, event)
        if event.kind == "own":
            if event.handle in owned or event.handle in dropped or event.handle in borrows:
                raise DuplicateHandleError(
                    f"line {event.line}: handle {event.handle!r} is already tracked",
                    event.handle,
                )
            owned[event.handle] = resource
            summary.owned_acquired += 1
            continue
        if event.kind == "borrow":
            assert event.owner is not None
            if event.handle in owned or event.handle in borrows or event.handle in dropped:
                raise DuplicateHandleError(
                    f"line {event.line}: borrow handle {event.handle!r} is already tracked",
                    event.handle,
                )
            if event.owner not in owned:
                if event.owner in dropped:
                    raise BorrowOutlivesOwnerError(
                        f"line {event.line}: owner {event.owner!r} was already dropped",
                        event.handle,
                    )
                raise UnknownHandleError(
                    f"line {event.line}: owner {event.owner!r} is not live",
                    event.owner,
                )
            owner_resource = owned[event.owner]
            if (
                resource is not None
                and owner_resource is not None
                and resource != owner_resource
            ):
                raise WrongOwnershipError(
                    f"line {event.line}: borrow resource {resource!r} "
                    f"does not match owner resource {owner_resource!r}",
                    event.handle,
                )
            borrows[event.handle] = (
                event.owner,
                resource or owner_resource,
            )
            summary.borrows_acquired += 1
            continue
        if event.kind == "release":
            if event.handle not in borrows:
                raise UnknownHandleError(
                    f"line {event.line}: borrow {event.handle!r} is not live",
                    event.handle,
                )
            del borrows[event.handle]
            released.add(event.handle)
            summary.borrows_released += 1
            continue
        if event.kind == "drop":
            if event.handle in dropped:
                raise DoubleDropError(
                    f"line {event.line}: handle {event.handle!r} was already dropped",
                    event.handle,
                )
            if event.handle in borrows:
                raise WrongOwnershipError(
                    f"line {event.line}: borrowed handle {event.handle!r} has no drop",
                    event.handle,
                )
            if event.handle not in owned:
                if event.handle in released:
                    raise WrongOwnershipError(
                        f"line {event.line}: released borrow {event.handle!r} is not owned",
                        event.handle,
                    )
                raise UnknownHandleError(
                    f"line {event.line}: unknown owned handle {event.handle!r}",
                    event.handle,
                )
            active = sorted(
                borrow
                for borrow, (owner, _) in borrows.items()
                if owner == event.handle
            )
            if active:
                raise BorrowOutlivesOwnerError(
                    f"line {event.line}: owner {event.handle!r} dropped while "
                    f"borrows {', '.join(active)} are live",
                    event.handle,
                )
            del owned[event.handle]
            dropped.add(event.handle)
            summary.owned_dropped += 1
            continue
        raise LifetimeError(
            f"line {event.line}: unknown event {event.kind!r}",
            event.handle,
        )

    if borrows:
        handle = sorted(borrows)[0]
        raise LeakedBorrowError(
            f"leaked borrowed handle {handle!r}; release it before its owner",
            handle,
        )
    if owned:
        handle = sorted(owned)[0]
        raise LeakedOwnedHandleError(
            f"leaked owned handle {handle!r}; drop it exactly once",
            handle,
        )
    return summary


def parse_trace(text: str) -> list[TraceEvent]:
    events: list[TraceEvent] = []
    for line_number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        kind = parts[0]
        if kind == "own" and len(parts) in {2, 3}:
            events.append(
                TraceEvent(
                    "own",
                    parts[1],
                    resource=parts[2] if len(parts) == 3 else None,
                    line=line_number,
                )
            )
        elif kind == "borrow" and len(parts) in {3, 4}:
            events.append(
                TraceEvent(
                    "borrow",
                    parts[1],
                    owner=parts[2],
                    resource=parts[3] if len(parts) == 4 else None,
                    line=line_number,
                )
            )
        elif kind == "release" and len(parts) == 2:
            events.append(
                TraceEvent("release", parts[1], line=line_number)
            )
        elif kind == "drop" and len(parts) == 2:
            events.append(TraceEvent("drop", parts[1], line=line_number))
        else:
            raise LifetimeError(
                f"line {line_number}: invalid trace event {raw!r}"
            )
    return events


def check_trace(
    text: str,
    *,
    handles_document: dict[str, object] | None = None,
) -> LifetimeSummary:
    return check_events(
        parse_trace(text),
        handles_document=handles_document,
    )


def load_handles(path: Path) -> dict[str, object]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("handle table must be a JSON object")
    return value


def validate_handle_table(document: dict[str, object]) -> list[str]:
    problems: list[str] = []
    if document.get("schema_version") != 1:
        problems.append("handle table schema_version must be 1")
    world = document.get("world")
    if not isinstance(world, dict) or not world.get("id"):
        problems.append("handle table world is missing")
    resources = document.get("resources")
    if not isinstance(resources, list):
        return problems + ["handle table resources must be a list"]
    ids: set[str] = set()
    drop_symbols: set[str] = set()
    by_id: dict[str, dict[str, object]] = {}
    for resource in resources:
        if not isinstance(resource, dict):
            problems.append("resource entry must be an object")
            continue
        resource_id = resource.get("id")
        if not isinstance(resource_id, str) or not resource_id:
            problems.append("resource id is missing")
            continue
        if resource_id in ids:
            problems.append(f"duplicate resource {resource_id}")
        ids.add(resource_id)
        by_id[resource_id] = resource
        own = resource.get("own")
        borrow = resource.get("borrow")
        if not isinstance(own, dict):
            problems.append(f"{resource_id}: own table is missing")
            continue
        if not isinstance(borrow, dict):
            problems.append(f"{resource_id}: borrow table is missing")
            continue
        drop = own.get("drop")
        if not isinstance(drop, str) or not drop:
            problems.append(f"{resource_id}: owned handle has no drop")
        elif drop in drop_symbols:
            problems.append(f"{resource_id}: duplicate drop symbol {drop}")
        else:
            drop_symbols.add(drop)
        if borrow.get("drop") is not None:
            problems.append(f"{resource_id}: borrow must not have a drop")
        if own.get("lowered_type") != "u32":
            problems.append(f"{resource_id}: owned handle must lower to u32")
        if borrow.get("lowered_type") != "u32":
            problems.append(f"{resource_id}: borrowed handle must lower to u32")
        methods = resource.get("methods")
        if not isinstance(methods, list):
            problems.append(f"{resource_id}: methods must be a list")
        else:
            for method in methods:
                if not isinstance(method, dict):
                    problems.append(f"{resource_id}: method must be an object")
                    continue
                if method.get("resource") != resource_id:
                    problems.append(
                        f"{resource_id}: method points at {method.get('resource')!r}"
                    )
    aliases = document.get("aliases", [])
    if not isinstance(aliases, list):
        problems.append("aliases must be a list")
    else:
        for alias in aliases:
            if not isinstance(alias, dict):
                problems.append("alias entry must be an object")
                continue
            if alias.get("resource") not in by_id:
                problems.append(
                    f"alias {alias.get('alias')!r} references an unknown resource"
                )
    functions = document.get("functions", [])
    if not isinstance(functions, list):
        problems.append("functions must be a list")
    else:
        function_ids: set[str] = set()
        for function in functions:
            if not isinstance(function, dict):
                problems.append("function entry must be an object")
                continue
            function_id = function.get("id")
            if not isinstance(function_id, str) or not function_id:
                problems.append("function id is missing")
                continue
            if function_id in function_ids:
                problems.append(f"duplicate function {function_id}")
            function_ids.add(function_id)
            result = function.get("result")
            if function.get("kind") == "constructor":
                if not isinstance(result, dict) or result.get("abi") != "direct-handle":
                    problems.append(f"{function_id}: constructor is not direct-handle")
                continue
            if not isinstance(result, dict) or result.get("abi") != "status":
                problems.append(f"{function_id}: result is not status-lowered")
                continue
            if function.get("return_c_type") != "keel_wit_status":
                problems.append(f"{function_id}: status return type is inconsistent")
    return problems
