"""Host grants, concrete decisions, compile checks, and delegation."""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Mapping

from .graph import Manifest, PackageGraph, _audit_graph
from .input import load_json
from .scopes import (
    ACTIONS, BOUNDARIES, DOMAINS, PORT_ACTIONS, SCOPE_FIELDS, AuthorityError,
    Capability, array, boundary_set, check_boundary, check_schema, covers,
    display_domains, fail, flatten_map, flatten_scope, identifier, intersects,
    object_value, ordered, request_resource, resource_covers, string, supports, tag,
)

GRANT_SCHEMA = "kovar.authority.grant/v1"
REQUEST_SCHEMA = "kovar.authority.request/v1"
DECISION_SCHEMA = "kovar.authority.decision/v1"
AUDIT_SCHEMA = "kovar.authority.audit/v1"
DENY_CODES = {"explicit_denial", "sensitive_resource", "host_policy"}
DENY_FIELDS = {"id", "domain", "boundaries", "reason", "actions", "ports"} | {
    field for fields in SCOPE_FIELDS.values() for field in fields
}


@dataclass(frozen=True)
class DenyRule:
    id: str
    boundaries: frozenset[str]
    capabilities: frozenset[Capability]
    code: str
    message: str

    def matches(self, boundary: str, capability: Capability) -> bool:
        return boundary in self.boundaries and any(
            intersects(atom, capability) for atom in self.capabilities
        )


@dataclass(frozen=True)
class Grant:
    id: str
    boundaries: frozenset[str]
    allow: frozenset[Capability]
    denies: tuple[DenyRule, ...] = ()

    @classmethod
    def from_dict(cls, value, where="grant", *, strict=False):
        data = object_value(value, where, {"schema", "id", "boundaries", "allow", "deny"})
        check_schema(data, GRANT_SCHEMA, where)
        grant_id = string(data.get("id"), f"{where}.id")
        boundaries = boundary_set(data.get("boundaries"), f"{where}.boundaries")
        allow = flatten_map(data.get("allow", None if strict else {}), f"{where}.allow", strict=strict)
        denies = []
        for index, value in enumerate(array(data.get("deny", []), f"{where}.deny")):
            at = f"{where}.deny[{index}]"
            rule = object_value(value, at, DENY_FIELDS)
            domain = tag(rule.get("domain"), f"{at}.domain", strict=strict)
            if domain not in DOMAINS:
                fail(f"{at}.domain", f"unknown domain {domain!r}")
            rule_id = string(rule.get("id", f"{grant_id}-deny-{index}"), f"{at}.id")
            retained = boundaries
            if "boundaries" in rule:
                retained = boundary_set(rule["boundaries"], f"{at}.boundaries")
                if not retained <= boundaries:
                    fail(f"{at}.boundaries", "deny boundaries must be a subset of grant boundaries")
            reason = object_value(rule.get("reason", {}), f"{at}.reason", {"code", "message"})
            code = reason.get("code", "explicit_denial")
            if not isinstance(code, str) or code not in DENY_CODES:
                fail(f"{at}.reason.code", "must be one of " + ", ".join(sorted(DENY_CODES)))
            message = string(reason.get("message", "host policy denied the capability"), f"{at}.reason.message")
            if strict and len(message) > 512:
                fail(f"{at}.reason.message", "must have at most 512 characters")
            scope = {key: value for key, value in rule.items()
                     if key not in {"id", "domain", "boundaries", "reason"}}
            capabilities = flatten_scope(domain, scope, at, strict=strict)
            denies.append(DenyRule(rule_id, retained, capabilities, code, message))
        return cls(grant_id, boundaries, allow, tuple(denies))

    def applies_to(self, boundary: str) -> bool:
        return boundary in self.boundaries

    def matching_deny(self, boundary: str, capability: Capability) -> DenyRule | None:
        return next((rule for rule in self.denies if rule.matches(boundary, capability)), None)

    def applies(self, boundary: str, capability: Capability) -> Capability | None:
        """Return the first covering allow selector at this boundary."""
        if self.applies_to(boundary):
            return next((atom for atom in ordered(self.allow) if covers(atom, capability)), None)
        return None


def grant_from_file(path):
    return Grant.from_dict(load_json(path), str(path), strict=True)


@dataclass(frozen=True)
class DenialReason:
    code: str
    category: str
    message: str
    details: Mapping = field(default_factory=dict)

    def to_dict(self):
        return {
            "code": self.code, "category": self.category, "message": self.message,
            "details": deepcopy(dict(self.details)),
        }


class AuditLog:
    """Sequence authorization events and return detached snapshots."""

    def __init__(self):
        self._events = []
        self._lock = Lock()

    @property
    def events(self):
        with self._lock:
            snapshot = list(self._events)
        return deepcopy(snapshot)

    def emit(self, *, kind, decision, boundary, package, capability, reason=None,
             grant_id=None, deny_id=None, details=None):
        event = {
            "schema": AUDIT_SCHEMA,
            "kind": kind,
            "decision": decision,
            "boundary": boundary,
            "package": package,
            "capability": capability.to_dict() if capability is not None else None,
            "reason": reason.to_dict() if reason is not None else None,
            "grant_id": grant_id,
            "deny_id": deny_id,
        }
        if details:
            event["details"] = deepcopy(dict(details))
        with self._lock:
            event["sequence"] = len(self._events)
            self._events.append(event)
        return deepcopy(event)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    boundary: str
    package: str
    capability: Capability
    reason: DenialReason | None
    grant_id: str | None
    deny_id: str | None
    audit_event: Mapping

    def to_dict(self):
        return {
            "schema": DECISION_SCHEMA,
            "allowed": self.allowed,
            "boundary": self.boundary,
            "package": self.package,
            "capability": self.capability.to_dict(),
            "reason": self.reason.to_dict() if self.reason is not None else None,
            "grant_id": self.grant_id,
            "deny_id": self.deny_id,
            "audit_event": deepcopy(dict(self.audit_event)),
        }


def _boundary_reason(boundary, capability):
    return DenialReason(
        "boundary_unavailable", "boundary",
        f"{capability.domain}.{capability.action} is unavailable at the {boundary} boundary",
        {"boundary": boundary},
    )


def _grant_reason(grant, boundary, atom):
    if not grant.applies_to(boundary):
        return DenialReason(
            "host_grant_missing", "grant",
            f"host grant {grant.id!r} does not cover boundary {boundary!r}",
            {"boundary": boundary, "grant_id": grant.id},
        )
    available = [item for item in grant.allow if item.domain == atom.domain]
    if not available:
        return DenialReason(
            "host_grant_missing", "grant", f"host grant {grant.id!r} has no {atom.domain} authority",
            {"domain": atom.domain, "grant_id": grant.id},
        )
    actions = sorted({item.action for item in available if resource_covers(item.resource, atom.resource)})
    if actions:
        return DenialReason(
            "action_not_granted", "grant",
            f"host grant {grant.id!r} does not grant {atom.domain}.{atom.action} for the requested scope",
            {"granted_actions": actions, "grant_id": grant.id},
        )
    return DenialReason(
        "scope_not_granted", "grant", f"host grant {grant.id!r} does not cover the requested {atom.domain} scope",
        {"grant_id": grant.id},
    )


def _denial(manifest, grant, boundary, atom):
    if manifest is not None and not any(covers(required, atom) for required in manifest.requirements):
        return DenialReason(
            "static_requirement_missing", "static",
            f"package {manifest.name!r} did not declare the requested "
            f"{atom.domain}.{atom.action} scope in kovar.mod",
            {"declared_domains": display_domains(manifest.capabilities), "package": manifest.name},
        ), None
    if not supports(boundary, atom):
        return _boundary_reason(boundary, atom), None
    deny = grant.matching_deny(boundary, atom)
    if deny is not None:
        return DenialReason(
            deny.code, "policy", deny.message, {"deny_id": deny.id, "grant_id": grant.id}
        ), deny.id
    if grant.applies(boundary, atom) is None:
        return _grant_reason(grant, boundary, atom), None
    return None, None


def authorize_capability(
    *, manifest: Manifest | None, grant: Grant, boundary: str,
    capability: Capability, auditor: AuditLog | None = None,
    event_kind: str = "authorization", package_name: str | None = None,
) -> Decision:
    """Authorize a normalized atom, including scoped requirements during compile checks."""
    check_boundary(boundary)
    domain, action = capability.domain, capability.action
    if domain not in ACTIONS:
        raise AuthorityError(f"unknown domain {domain!r}")
    if action not in ACTIONS[domain]:
        raise AuthorityError(f"action {action!r} is invalid for {domain}")
    log = AuditLog() if auditor is None else auditor
    package = manifest.name if manifest is not None else (package_name or grant.id)
    reason, deny_id = _denial(manifest, grant, boundary, capability)
    event = log.emit(
        kind=event_kind, decision="allow" if reason is None else "deny",
        boundary=boundary, package=package, capability=capability, reason=reason,
        grant_id=grant.id, deny_id=deny_id,
    )
    return Decision(reason is None, boundary, package, capability, reason, grant.id, deny_id, event)


def evaluate_request(
    request: Mapping, manifests: Mapping[str, Manifest] | Manifest, grant: Grant,
    *, auditor: AuditLog | None = None, strict: bool = False,
) -> Decision:
    """Validate a concrete request and authorize it using the given package identity."""
    if not isinstance(request, Mapping):
        fail("request", "must be an object")
    data = object_value(dict(request), "request", {"schema", "boundary", "package", "domain", "action", "resource"})
    check_schema(data, REQUEST_SCHEMA, "request")
    boundary = string(data.get("boundary"), "request.boundary")
    if boundary not in BOUNDARIES:
        fail("request.boundary", f"unknown boundary {boundary!r}")
    name = identifier(data.get("package"), "request.package")
    if isinstance(manifests, Manifest):
        manifest = manifests
        if manifest.name != name:
            fail("request.package", f"manifest is {manifest.name!r}, not {name!r}")
    else:
        manifest = manifests.get(name)
        if manifest is None:
            fail("request.package", f"unknown package {name!r}")

    domain = tag(data.get("domain"), "request.domain", strict=strict)
    if domain not in ACTIONS:
        fail("request.domain", f"unknown domain {domain!r}")
    action = tag(data.get("action"), "request.action", strict=strict)
    if action not in ACTIONS[domain]:
        fail("request.action", f"invalid action for {domain}")
    resource = request_resource(domain, data.get("resource"), strict=strict)
    if domain == "net" and action in PORT_ACTIONS and resource.port is None:
        fail("request.resource.port", f"is required for net.{action}")
    return authorize_capability(
        manifest=manifest, grant=grant, boundary=boundary,
        capability=Capability(domain, action, resource), auditor=auditor,
    )


@dataclass(frozen=True)
class CompileIssue:
    code: str
    package: str
    message: str
    capability: Capability | None
    details: Mapping = field(default_factory=dict)

    def to_dict(self):
        return {
            "code": self.code, "package": self.package, "message": self.message,
            "capability": self.capability.to_dict() if self.capability is not None else None,
            "details": deepcopy(dict(self.details)),
        }


@dataclass(frozen=True)
class CompileResult:
    ok: bool
    boundary: str
    issues: tuple[CompileIssue, ...]
    audit: Mapping
    audit_log: tuple[Mapping, ...]

    def to_dict(self):
        return {
            "schema": "kovar.authority.compile-result/v1",
            "ok": self.ok,
            "boundary": self.boundary,
            "issues": [issue.to_dict() for issue in self.issues],
            "audit": deepcopy(dict(self.audit)),
            "audit_log": deepcopy(list(self.audit_log)),
        }


def compile_check(
    graph: PackageGraph, grant: Grant, boundary: str, *, auditor: AuditLog | None = None,
) -> CompileResult:
    """Check every scoped atom in the dependency closure against the host."""
    check_boundary(boundary)
    log = AuditLog() if auditor is None else auditor
    report, closure = _audit_graph(graph)
    issues = [CompileIssue(capability=None, **diagnostic) for diagnostic in report["diagnostics"]]
    for atom in closure:
        decision = authorize_capability(
            manifest=None, grant=grant, boundary=boundary, capability=atom,
            auditor=log, event_kind="compile_check", package_name=graph.root,
        )
        reason = decision.reason
        if reason is not None:
            issues.append(CompileIssue(reason.code, graph.root, reason.message, atom, reason.details))
    return CompileResult(not issues, boundary, tuple(issues), report, tuple(log.events))


@dataclass(frozen=True)
class DelegationResult:
    allowed: bool
    boundary: str
    effective: Grant | None
    reason: DenialReason | None
    audit_event: Mapping

    def to_dict(self):
        return {
            "schema": "kovar.authority.delegation/v1",
            "allowed": self.allowed,
            "boundary": self.boundary,
            "effective_grant_id": self.effective.id if self.effective is not None else None,
            "reason": self.reason.to_dict() if self.reason is not None else None,
            "audit_event": deepcopy(dict(self.audit_event)),
        }


def _delegation_denial(parent, child, boundary):
    if not (parent.applies_to(boundary) and child.applies_to(boundary)):
        return DenialReason(
            "delegation_escalation", "delegation",
            "both parent and requested grants must cover the delegation boundary",
            {"boundary": boundary},
        ), None
    added = child.boundaries - parent.boundaries
    if added:
        return DenialReason(
            "delegation_escalation", "delegation", "delegation cannot add execution boundaries",
            {"added_boundaries": sorted(added)},
        ), None

    retained = sorted(child.boundaries)
    reacquired = []
    uncovered = []
    deny_id = None
    for atom in ordered(child.allow):
        if not supports(boundary, atom):
            return _boundary_reason(boundary, atom), deny_id
        for other_boundary in retained:
            deny = parent.matching_deny(other_boundary, atom)
            if deny is not None:
                reacquired.append(atom.to_dict())
                deny_id = deny.id
                break
        else:
            if parent.applies(boundary, atom) is None:
                uncovered.append(atom.to_dict())
    if reacquired:
        return DenialReason(
            "explicit_denial", "policy", "delegation cannot reacquire a capability denied by the parent",
            {"capabilities": reacquired},
        ), deny_id
    if uncovered:
        return DenialReason(
            "delegation_escalation", "delegation", "requested grant exceeds the parent capability ceiling",
            {"uncovered": uncovered},
        ), None
    return None, None


def delegate_grant(
    parent: Grant, requested: Grant, boundary: str, *, auditor: AuditLog | None = None,
) -> DelegationResult:
    """Delegate a child allow-set and inherit parent denies on retained boundaries."""
    check_boundary(boundary)
    log = AuditLog() if auditor is None else auditor
    reason, deny_id = _delegation_denial(parent, requested, boundary)
    effective = None
    if reason is None:
        denies = []
        for rule in parent.denies:
            retained = rule.boundaries & requested.boundaries
            if retained:
                denies.append(replace(rule, boundaries=retained))
        for rule in requested.denies:
            if rule not in denies:
                denies.append(rule)
        effective = Grant(
            f"{parent.id}->{requested.id}", requested.boundaries, requested.allow, tuple(denies)
        )
    event = log.emit(
        kind="delegation", decision="allow" if reason is None else "deny", boundary=boundary,
        package=requested.id, capability=None, reason=reason, grant_id=parent.id, deny_id=deny_id,
        details={"requested_grant_id": requested.id, "requested_capability_count": len(requested.allow)},
    )
    return DelegationResult(reason is None, boundary, effective, reason, event)
