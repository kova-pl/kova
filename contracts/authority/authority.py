"""Reference evaluator for the Kova authority contract.

The module intentionally has no dependencies outside the Python standard
library.  It is a normative executable model for the JSON representation of
``kova.mod`` requirements, host grants, attenuation/delegation decisions, and
structured audit events.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
import ipaddress
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping


MANIFEST_SCHEMA = "kova.mod/v1"
GRAPH_SCHEMA = "kova.authority.graph/v1"
GRANT_SCHEMA = "kova.authority.grant/v1"
REQUEST_SCHEMA = "kova.authority.request/v1"
DECISION_SCHEMA = "kova.authority.decision/v1"
AUDIT_SCHEMA = "kova.authority.audit/v1"
AUDIT_REPORT_SCHEMA = "kova.authority.audit-report/v1"

# Accept the former product name only while repository fixtures migrate in
# later tasks.  Serialized decisions always use the canonical ``kova`` names.
LEGACY_SCHEMA_ALIASES = {
    MANIFEST_SCHEMA: "kovar.mod/v1",
    GRAPH_SCHEMA: "kovar.authority.graph/v1",
    GRANT_SCHEMA: "kovar.authority.grant/v1",
    REQUEST_SCHEMA: "kovar.authority.request/v1",
}

DOMAINS = ("fs", "net", "proc", "env")
ACTIONS = {
    "fs": frozenset(("read", "write")),
    "net": frozenset(("connect", "listen", "resolve")),
    "proc": frozenset(("spawn",)),
    "env": frozenset(("read",)),
}

BOUNDARIES = ("mcp_test", "wasi", "native_ui", "browser_vfs")

# This is a boundary capability ceiling, not a grant.  A host grant is still
# required for every operation.  Unsupported operations fail closed with
# ``boundary_unavailable`` rather than being silently ignored.
BOUNDARY_SUPPORT: Mapping[str, Mapping[str, frozenset[str]]] = {
    "mcp_test": {
        "fs": ACTIONS["fs"],
        "net": ACTIONS["net"],
        "proc": ACTIONS["proc"],
        "env": ACTIONS["env"],
    },
    "wasi": {
        "fs": ACTIONS["fs"],
        "net": ACTIONS["net"],
        "env": ACTIONS["env"],
    },
    "native_ui": {
        "fs": ACTIONS["fs"],
        "net": ACTIONS["net"],
        "proc": ACTIONS["proc"],
        "env": ACTIONS["env"],
    },
    "browser_vfs": {
        "fs": ACTIONS["fs"],
        "net": frozenset(("connect", "resolve")),
        "env": ACTIONS["env"],
    },
}

DENY_REASON_CODES = frozenset(
    (
        "explicit_denial",
        "sensitive_resource",
        "host_policy",
    )
)

REASON_CATEGORIES = frozenset(
    (
        "static",
        "grant",
        "policy",
        "delegation",
        "boundary",
        "graph",
        "request",
    )
)

_PACKAGE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_COMMAND_RE = re.compile(r"^[A-Za-z0-9_+.@-]+$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*\*?$")
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")


class AuthorityError(ValueError):
    """Raised when a manifest, grant, request, or graph is malformed."""


def _fail(where: str, message: str) -> None:
    raise AuthorityError(f"{where}: {message}")


def _require_dict(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(where, "must be an object")
    return value


def _require_list(value: Any, where: str, *, nonempty: bool = False) -> list[Any]:
    if not isinstance(value, list):
        _fail(where, "must be an array")
    if nonempty and not value:
        _fail(where, "must not be empty")
    return value


def _require_string(value: Any, where: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        _fail(where, "must be a string")
    if nonempty and not value:
        _fail(where, "must not be empty")
    if "\x00" in value:
        _fail(where, "must not contain NUL")
    return value


def _unique_strings(values: Iterable[str], where: str) -> tuple[str, ...]:
    result = tuple(values)
    if len(result) != len(set(result)):
        _fail(where, "must not contain duplicates")
    return result


def _package_name(value: Any, where: str) -> str:
    name = _require_string(value, where)
    if not _PACKAGE_RE.fullmatch(name):
        _fail(where, "must be a package identifier")
    return name


def _schema(value: Mapping[str, Any], expected: str, where: str) -> None:
    actual = value.get("schema")
    if actual != expected and actual != LEGACY_SCHEMA_ALIASES.get(expected):
        _fail(where, f"schema must be {expected!r}")


def _reject_unknown(value: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(where, f"unknown field(s): {', '.join(unknown)}")


def _parse_actions(value: Any, domain: str, where: str) -> tuple[str, ...]:
    raw = _require_list(value, where, nonempty=True)
    actions: list[str] = []
    for index, item in enumerate(raw):
        action = _require_string(item, f"{where}[{index}]").lower()
        if action.startswith("."):
            action = action[1:]
        if action not in ACTIONS[domain]:
            _fail(f"{where}[{index}]", f"action {action!r} is not valid for {domain}")
        actions.append(action)
    return _unique_strings(actions, where)


def _parse_domains(value: Any, where: str, *, dotted: bool) -> frozenset[str]:
    raw = _require_list(value, where)
    domains: list[str] = []
    for index, item in enumerate(raw):
        domain = _require_string(item, f"{where}[{index}]").lower()
        if domain.startswith("."):
            domain = domain[1:]
        if domain not in DOMAINS:
            _fail(f"{where}[{index}]", f"unknown capability domain {domain!r}")
        domains.append(domain)
    _unique_strings(domains, where)
    return frozenset(domains)


def _display_domains(domains: Iterable[str]) -> list[str]:
    return [f".{domain}" for domain in sorted(set(domains))]


def _parse_boundaries(value: Any, where: str) -> frozenset[str]:
    raw = _require_list(value, where, nonempty=True)
    boundaries: list[str] = []
    for index, item in enumerate(raw):
        boundary = _require_string(item, f"{where}[{index}]")
        if boundary not in BOUNDARIES:
            _fail(f"{where}[{index}]", f"unknown execution boundary {boundary!r}")
        boundaries.append(boundary)
    return frozenset(_unique_strings(boundaries, where))


def _parse_port(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(where, "must be an integer")
    if value < 1 or value > 65535:
        _fail(where, "must be in [1, 65535]")
    return value


def _canonical_path(value: Any, where: str, *, allow_tree: bool) -> str:
    path = _require_string(value, where)
    if not path.startswith("/"):
        _fail(where, "must be an absolute POSIX path")
    if "\\" in path:
        _fail(where, "must use '/' separators")
    recursive = path.endswith("/**")
    if recursive and not allow_tree:
        _fail(where, "subtree wildcard '/**' is not allowed here")
    if path == "/**":
        return path
    prefix = path[:-3] if recursive else path
    if prefix != "/":
        if prefix.endswith("/"):
            _fail(where, "must not end with '/'")
        segments = prefix[1:].split("/")
        if any(not segment or segment in (".", "..") for segment in segments):
            _fail(where, "must be a canonical path without empty, '.', or '..' segments")
        if any("*" in segment for segment in segments):
            _fail(where, "only a terminal '/**' wildcard is supported")
    elif recursive:
        _fail(where, "must be a canonical path without empty, '.', or '..' segments")
    return path


def _path_parts(pattern: str) -> tuple[str, bool]:
    if pattern == "/**":
        return "/", True
    if pattern.endswith("/**"):
        return pattern[:-3], True
    return pattern, False


def _path_covers(parent: str, child: str) -> bool:
    parent_base, parent_tree = _path_parts(parent)
    child_base, child_tree = _path_parts(child)
    if parent_tree:
        if parent_base == "/":
            return True
        return child_base == parent_base or child_base.startswith(parent_base + "/")
    return not child_tree and child_base == parent_base


def _path_intersects(left: str, right: str) -> bool:
    return _path_covers(left, right) or _path_covers(right, left)


def _canonical_host(value: Any, where: str, *, allow_wildcard: bool) -> str:
    host = _require_string(value, where).lower()
    if any(character.isspace() for character in host) or "/" in host:
        _fail(where, "must be a bare host name or address")
    if host == "*":
        if not allow_wildcard:
            _fail(where, "wildcard host is not allowed here")
        return host
    if host.startswith("*."):
        if not allow_wildcard:
            _fail(where, "wildcard host is not allowed here")
        suffix = host[2:]
        labels = suffix.split(".")
        if len(labels) < 2 or any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
            _fail(where, "must be '*.' followed by a fully qualified domain name")
        return host
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    labels = host.split(".")
    if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        _fail(where, "must be a DNS name, IP address, or '*.<domain>'")
    return host


def _host_covers(parent: str, child: str) -> bool:
    if parent == "*":
        return True
    if parent.startswith("*."):
        if child.startswith("*."):
            return child == parent
        suffix = parent[1:]
        if not child.endswith(suffix):
            return False
        label = child[: -len(suffix)]
        return _DNS_LABEL_RE.fullmatch(label) is not None
    return parent == child


def _host_intersects(left: str, right: str) -> bool:
    return _host_covers(left, right) or _host_covers(right, left)


def _host_network_intersects(host: str, network: str) -> bool:
    if host == "*":
        return True
    try:
        subnet = ipaddress.ip_network(network)
        if host.startswith("*."):
            if subnet.version != 4:
                return False
            # A numeric suffix fixes the last three octets. The subnet
            # either fixes the first octet or includes its entire /8.
            first_octet = subnet.network_address.packed[0]
            address = ipaddress.IPv4Address(f"{first_octet}{host[1:]}")
            return address in subnet and _host_covers(host, str(address))
        return ipaddress.ip_address(host) in subnet
    except ValueError:
        return False


def _canonical_network(value: Any, where: str) -> str:
    network = _require_string(value, where)
    try:
        parsed = ipaddress.ip_network(network, strict=True)
    except ValueError as error:
        _fail(where, f"must be a canonical CIDR network: {error}")
    return str(parsed)


def _network_covers(parent: str, child: str) -> bool:
    try:
        return ipaddress.ip_network(child).subnet_of(
            ipaddress.ip_network(parent)
        )
    except TypeError:
        return False


def _network_intersects(left: str, right: str) -> bool:
    try:
        return ipaddress.ip_network(left).overlaps(
            ipaddress.ip_network(right)
        )
    except TypeError:
        return False


def _canonical_program(value: Any, where: str) -> str:
    program = _require_string(value, where)
    if program.startswith("/"):
        return _canonical_path(program, where, allow_tree=True)
    if not _COMMAND_RE.fullmatch(program):
        _fail(where, "must be an absolute program path, subtree, or bare command")
    return program


def _program_covers(parent: str, child: str) -> bool:
    parent_absolute = parent.startswith("/")
    child_absolute = child.startswith("/")
    if parent_absolute != child_absolute:
        return False
    if parent_absolute:
        return _path_covers(parent, child)
    return parent == child


def _program_intersects(left: str, right: str) -> bool:
    return _program_covers(left, right) or _program_covers(right, left)


def _canonical_env_key(value: Any, where: str) -> str:
    key = _require_string(value, where)
    if "=" in key:
        _fail(where, "must not contain '='")
    if key == "*":
        return key
    if not _ENV_KEY_RE.fullmatch(key):
        _fail(where, "must be an environment key, optionally ending with '*'")
    return key


def _env_covers(parent: str, child: str) -> bool:
    if parent == "*":
        return True
    if parent.endswith("*"):
        return child.startswith(parent[:-1])
    return parent == child


def _env_intersects(left: str, right: str) -> bool:
    return _env_covers(left, right) or _env_covers(right, left)


@dataclass(frozen=True)
class Resource:
    kind: str
    value: str
    port: int | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"type": self.kind}
        field_name = {
            "path": "path",
            "host": "host",
            "network": "cidr",
            "program": "program",
            "key": "key",
        }[self.kind]
        result[field_name] = self.value
        if self.port is not None:
            result["port"] = self.port
        return result


@dataclass(frozen=True)
class Capability:
    domain: str
    action: str
    resource: Resource

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "action": self.action,
            "resource": self.resource.to_dict(),
        }


def _sort_key(capability: Capability) -> tuple[Any, ...]:
    port = -1 if capability.resource.port is None else capability.resource.port
    return (
        capability.domain,
        capability.action,
        capability.resource.kind,
        capability.resource.value,
        port,
    )


def _sorted_capabilities(values: Iterable[Capability]) -> list[Capability]:
    return sorted(values, key=_sort_key)


def _resource_covers(parent: Resource, child: Resource) -> bool:
    if parent.kind == child.kind:
        if parent.kind == "path":
            return _path_covers(parent.value, child.value)
        if parent.kind == "host":
            return parent.port == child.port and _host_covers(parent.value, child.value)
        if parent.kind == "network":
            return parent.port == child.port and _network_covers(parent.value, child.value)
        if parent.kind == "program":
            return _program_covers(parent.value, child.value)
        if parent.kind == "key":
            return _env_covers(parent.value, child.value)
    if parent.kind == "network" and child.kind == "host":
        try:
            address = ipaddress.ip_address(child.value)
        except ValueError:
            return False
        network = ipaddress.ip_network(parent.value)
        return (
            parent.port == child.port
            and address.version == network.version
            and address in network
        )
    if parent.kind == "host" and parent.value == "*" and child.kind == "network":
        return parent.port == child.port
    return False


def _resource_intersects(left: Resource, right: Resource) -> bool:
    if left.kind == right.kind:
        if left.kind == "path":
            return _path_intersects(left.value, right.value)
        if left.kind == "host":
            return left.port == right.port and _host_intersects(left.value, right.value)
        if left.kind == "network":
            return left.port == right.port and _network_intersects(left.value, right.value)
        if left.kind == "program":
            return _program_intersects(left.value, right.value)
        if left.kind == "key":
            return _env_intersects(left.value, right.value)
    if left.kind == "host" and right.kind == "network":
        return left.port == right.port and _host_network_intersects(
            left.value, right.value
        )
    if left.kind == "network" and right.kind == "host":
        return left.port == right.port and _host_network_intersects(
            right.value, left.value
        )
    return _resource_covers(left, right) or _resource_covers(right, left)


def _capability_covers(parent: Capability, child: Capability) -> bool:
    return (
        parent.domain == child.domain
        and parent.action == child.action
        and _resource_covers(parent.resource, child.resource)
    )


def _capability_intersects(left: Capability, right: Capability) -> bool:
    return (
        left.domain == right.domain
        and left.action == right.action
        and _resource_intersects(left.resource, right.resource)
    )


def _flatten_capability_map(
    value: Any,
    where: str,
) -> frozenset[Capability]:
    data = _require_dict(value, where)
    _reject_unknown(data, set(DOMAINS), where)
    capabilities: set[Capability] = set()
    for domain in DOMAINS:
        if domain not in data:
            continue
        entries = _require_list(data[domain], f"{where}.{domain}")
        for index, entry in enumerate(entries):
            capabilities.update(
                _flatten_scope(domain, entry, f"{where}.{domain}[{index}]")
            )
    return frozenset(capabilities)


def _flatten_scope(domain: str, value: Any, where: str) -> frozenset[Capability]:
    scope = _require_dict(value, where)
    if "actions" not in scope:
        _fail(where, "missing actions")
    actions = _parse_actions(scope["actions"], domain, f"{where}.actions")
    capabilities: set[Capability] = set()

    if domain == "fs":
        _reject_unknown(scope, {"actions", "paths"}, where)
        paths = _require_list(scope.get("paths"), f"{where}.paths", nonempty=True)
        for index, item in enumerate(paths):
            path = _canonical_path(item, f"{where}.paths[{index}]", allow_tree=True)
            for action in actions:
                capabilities.add(
                    Capability(domain, action, Resource("path", path))
                )
        return frozenset(capabilities)

    if domain == "net":
        _reject_unknown(scope, {"actions", "hosts", "cidrs", "ports"}, where)
        hosts = _require_list(scope.get("hosts", []), f"{where}.hosts")
        cidrs = _require_list(scope.get("cidrs", []), f"{where}.cidrs")
        if not hosts and not cidrs:
            _fail(where, "net scopes require hosts and/or cidrs")
        resources: list[Resource] = []
        for index, item in enumerate(hosts):
            resources.append(
                Resource(
                    "host",
                    _canonical_host(
                        item, f"{where}.hosts[{index}]", allow_wildcard=True
                    ),
                )
            )
        for index, item in enumerate(cidrs):
            resources.append(
                Resource(
                    "network",
                    _canonical_network(item, f"{where}.cidrs[{index}]"),
                )
            )
        ports_raw = scope.get("ports")
        if ports_raw is None:
            if any(action in ("connect", "listen") for action in actions):
                _fail(where, "connect/listen scopes require ports")
            ports: tuple[int | None, ...] = (None,)
        else:
            ports = tuple(
                _parse_port(item, f"{where}.ports[{index}]")
                for index, item in enumerate(
                    _require_list(ports_raw, f"{where}.ports", nonempty=True)
                )
            )
            _unique_strings((str(port) for port in ports), f"{where}.ports")
        for resource in resources:
            for port in ports:
                for action in actions:
                    capabilities.add(
                        Capability(
                            domain,
                            action,
                            Resource(resource.kind, resource.value, port),
                        )
                    )
        return frozenset(capabilities)

    if domain == "proc":
        _reject_unknown(scope, {"actions", "programs"}, where)
        programs = _require_list(
            scope.get("programs"), f"{where}.programs", nonempty=True
        )
        for index, item in enumerate(programs):
            program = _canonical_program(item, f"{where}.programs[{index}]")
            for action in actions:
                capabilities.add(
                    Capability(domain, action, Resource("program", program))
                )
        return frozenset(capabilities)

    _reject_unknown(scope, {"actions", "keys"}, where)
    keys = _require_list(scope.get("keys"), f"{where}.keys", nonempty=True)
    for index, item in enumerate(keys):
        key = _canonical_env_key(item, f"{where}.keys[{index}]")
        for action in actions:
            capabilities.add(Capability(domain, action, Resource("key", key)))
    return frozenset(capabilities)


@dataclass(frozen=True)
class Dependency:
    package: str
    version: str | None = None


@dataclass(frozen=True)
class Manifest:
    name: str
    version: str
    capabilities: frozenset[str]
    requirements: frozenset[Capability]
    dependencies: Mapping[str, Dependency] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Any, where: str = "manifest") -> "Manifest":
        data = _require_dict(value, where)
        _reject_unknown(
            data,
            {"schema", "name", "version", "capabilities", "requires", "deps"},
            where,
        )
        _schema(data, MANIFEST_SCHEMA, where)
        name = _package_name(data.get("name"), f"{where}.name")
        version = _require_string(data.get("version"), f"{where}.version")
        capabilities = _parse_domains(
            data.get("capabilities"), f"{where}.capabilities", dotted=True
        )
        requirements = _flatten_capability_map(
            data.get("requires", {}), f"{where}.requires"
        )
        required_domains = {capability.domain for capability in requirements}
        missing = required_domains - capabilities
        if missing:
            _fail(
                f"{where}.capabilities",
                "must include domains used by direct requirements: "
                + ", ".join(f".{domain}" for domain in sorted(missing)),
            )
        dependencies_value = _require_dict(data.get("deps", {}), f"{where}.deps")
        dependencies: dict[str, Dependency] = {}
        for alias, item in dependencies_value.items():
            alias_name = _package_name(alias, f"{where}.deps key")
            dependency_where = f"{where}.deps.{alias}"
            if isinstance(item, str):
                package = _package_name(item, dependency_where)
                dependency_version = None
            else:
                dependency = _require_dict(item, dependency_where)
                _reject_unknown(
                    dependency, {"package", "version"}, dependency_where
                )
                package = _package_name(
                    dependency.get("package", alias),
                    f"{dependency_where}.package",
                )
                version_value = dependency.get("version")
                dependency_version = (
                    None
                    if version_value is None
                    else _require_string(
                        version_value, f"{dependency_where}.version"
                    )
                )
            dependencies[alias_name] = Dependency(package, dependency_version)
        return cls(
            name=name,
            version=version,
            capabilities=capabilities,
            requirements=requirements,
            dependencies=dependencies,
        )


@dataclass(frozen=True)
class DenyRule:
    id: str
    boundaries: frozenset[str]
    capabilities: frozenset[Capability]
    code: str
    message: str

    def matches(self, boundary: str, capability: Capability) -> bool:
        return boundary in self.boundaries and any(
            _capability_intersects(denied, capability)
            for denied in self.capabilities
        )


@dataclass(frozen=True)
class Grant:
    id: str
    boundaries: frozenset[str]
    allow: frozenset[Capability]
    denies: tuple[DenyRule, ...] = ()

    @classmethod
    def from_dict(cls, value: Any, where: str = "grant") -> "Grant":
        data = _require_dict(value, where)
        _reject_unknown(
            data, {"schema", "id", "boundaries", "allow", "deny"}, where
        )
        _schema(data, GRANT_SCHEMA, where)
        grant_id = _require_string(data.get("id"), f"{where}.id")
        boundaries = _parse_boundaries(
            data.get("boundaries"), f"{where}.boundaries"
        )
        allow = _flatten_capability_map(data.get("allow", {}), f"{where}.allow")
        denies: list[DenyRule] = []
        raw_denies = _require_list(data.get("deny", []), f"{where}.deny")
        for index, item in enumerate(raw_denies):
            deny_where = f"{where}.deny[{index}]"
            deny = dict(_require_dict(item, deny_where))
            allowed = {
                "id",
                "domain",
                "actions",
                "paths",
                "hosts",
                "cidrs",
                "ports",
                "programs",
                "keys",
                "boundaries",
                "reason",
            }
            _reject_unknown(deny, allowed, deny_where)
            domain = _require_string(
                deny.pop("domain", None), f"{deny_where}.domain"
            ).lower()
            if domain.startswith("."):
                domain = domain[1:]
            if domain not in DOMAINS:
                _fail(f"{deny_where}.domain", f"unknown domain {domain!r}")
            deny_id = _require_string(
                deny.pop("id", f"{grant_id}-deny-{index}"),
                f"{deny_where}.id",
            )
            deny_boundaries = (
                boundaries
                if "boundaries" not in deny
                else _parse_boundaries(
                    deny.pop("boundaries"), f"{deny_where}.boundaries"
                )
            )
            if not deny_boundaries <= boundaries:
                _fail(
                    f"{deny_where}.boundaries",
                    "deny boundaries must be a subset of grant boundaries",
                )
            reason = deny.pop("reason", {})
            reason = _require_dict(reason, f"{deny_where}.reason")
            _reject_unknown(
                reason, {"code", "message"}, f"{deny_where}.reason"
            )
            code = reason.get("code", "explicit_denial")
            if code not in DENY_REASON_CODES:
                _fail(
                    f"{deny_where}.reason.code",
                    "must be one of " + ", ".join(sorted(DENY_REASON_CODES)),
                )
            message = _require_string(
                reason.get("message", "host policy denied the capability"),
                f"{deny_where}.reason.message",
            )
            capabilities = _flatten_scope(domain, deny, deny_where)
            denies.append(
                DenyRule(
                    id=deny_id,
                    boundaries=deny_boundaries,
                    capabilities=capabilities,
                    code=code,
                    message=message,
                )
            )
        return cls(
            id=grant_id,
            boundaries=boundaries,
            allow=allow,
            denies=tuple(denies),
        )

    def applies_to(self, boundary: str) -> bool:
        return boundary in self.boundaries

    def matching_deny(
        self, boundary: str, capability: Capability
    ) -> DenyRule | None:
        for deny in self.denies:
            if deny.matches(boundary, capability):
                return deny
        return None

    def applies(self, boundary: str, capability: Capability) -> Capability | None:
        if boundary not in self.boundaries:
            return None
        for allowed in _sorted_capabilities(self.allow):
            if _capability_covers(allowed, capability):
                return allowed
        return None


@dataclass(frozen=True)
class PackageGraph:
    root: str
    packages: Mapping[str, Manifest]

    @classmethod
    def from_dict(cls, value: Any, where: str = "graph") -> "PackageGraph":
        data = _require_dict(value, where)
        _reject_unknown(data, {"schema", "root", "packages"}, where)
        _schema(data, GRAPH_SCHEMA, where)
        root = _package_name(data.get("root"), f"{where}.root")
        raw_packages = _require_dict(data.get("packages"), f"{where}.packages")
        if not raw_packages:
            _fail(f"{where}.packages", "must not be empty")
        packages: dict[str, Manifest] = {}
        for key, item in raw_packages.items():
            name = _package_name(key, f"{where}.packages key")
            manifest = Manifest.from_dict(item, f"{where}.packages.{key}")
            if manifest.name != name:
                _fail(
                    f"{where}.packages.{key}.name",
                    f"must match package key {name!r}",
                )
            packages[name] = manifest
        if root not in packages:
            _fail(f"{where}.root", f"unknown root package {root!r}")
        return cls(root=root, packages=packages)


@dataclass(frozen=True)
class DenialReason:
    code: str
    category: str
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "details": dict(self.details),
        }


class AuditLog:
    """Append-only deterministic audit stream; no wall-clock fields."""

    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []

    @property
    def events(self) -> list[dict[str, Any]]:
        """Return a snapshot so callers cannot rewrite stored history."""

        return deepcopy(self._events)

    def emit(
        self,
        *,
        kind: str,
        decision: str,
        boundary: str,
        package: str,
        capability: Capability | None,
        reason: DenialReason | None = None,
        grant_id: str | None = None,
        deny_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "schema": AUDIT_SCHEMA,
            "sequence": len(self._events),
            "kind": kind,
            "decision": decision,
            "boundary": boundary,
            "package": package,
            "capability": None if capability is None else capability.to_dict(),
            "reason": None if reason is None else reason.to_dict(),
            "grant_id": grant_id,
            "deny_id": deny_id,
        }
        if details:
            event["details"] = dict(details)
        self._events.append(deepcopy(event))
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
    audit_event: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": DECISION_SCHEMA,
            "allowed": self.allowed,
            "boundary": self.boundary,
            "package": self.package,
            "capability": self.capability.to_dict(),
            "reason": None if self.reason is None else self.reason.to_dict(),
            "grant_id": self.grant_id,
            "deny_id": self.deny_id,
            "audit_event": deepcopy(self.audit_event),
        }


def _boundary_supports(boundary: str, capability: Capability) -> bool:
    return (
        boundary in BOUNDARY_SUPPORT
        and capability.domain in BOUNDARY_SUPPORT[boundary]
        and capability.action in BOUNDARY_SUPPORT[boundary][capability.domain]
    )


def _static_requirement(
    manifest: Manifest, capability: Capability
) -> Capability | None:
    for required in _sorted_capabilities(manifest.requirements):
        if _capability_covers(required, capability):
            return required
    return None


def _grant_failure(
    grant: Grant, boundary: str, capability: Capability
) -> DenialReason:
    if not grant.applies_to(boundary):
        return DenialReason(
            code="host_grant_missing",
            category="grant",
            message=f"host grant {grant.id!r} does not cover boundary {boundary!r}",
            details={"boundary": boundary, "grant_id": grant.id},
        )
    domain_capabilities = [
        allowed for allowed in grant.allow if allowed.domain == capability.domain
    ]
    if not domain_capabilities:
        return DenialReason(
            code="host_grant_missing",
            category="grant",
            message=f"host grant {grant.id!r} has no {capability.domain} authority",
            details={"domain": capability.domain, "grant_id": grant.id},
        )
    resource_matches = [
        allowed
        for allowed in domain_capabilities
        if _resource_covers(allowed.resource, capability.resource)
    ]
    if resource_matches:
        actions = sorted({allowed.action for allowed in resource_matches})
        return DenialReason(
            code="action_not_granted",
            category="grant",
            message=(
                f"host grant {grant.id!r} does not grant "
                f"{capability.domain}.{capability.action} for the requested scope"
            ),
            details={"granted_actions": actions, "grant_id": grant.id},
        )
    return DenialReason(
        code="scope_not_granted",
        category="grant",
        message=(
            f"host grant {grant.id!r} does not cover the requested "
            f"{capability.domain} scope"
        ),
        details={"grant_id": grant.id},
    )


def authorize_capability(
    *,
    manifest: Manifest | None,
    grant: Grant,
    boundary: str,
    capability: Capability,
    auditor: AuditLog | None = None,
    event_kind: str = "authorization",
    package_name: str | None = None,
) -> Decision:
    """Evaluate one concrete capability request.

    Order is deliberate: static declaration, boundary support, explicit
    denial, then host coverage.  A deny can never be turned into an allow by a
    broader host grant.
    """

    if boundary not in BOUNDARIES:
        raise AuthorityError(f"unknown boundary {boundary!r}")
    if capability.domain not in DOMAINS:
        raise AuthorityError(f"unknown domain {capability.domain!r}")
    if capability.action not in ACTIONS[capability.domain]:
        raise AuthorityError(
            f"action {capability.action!r} is invalid for {capability.domain}"
        )
    log = AuditLog() if auditor is None else auditor
    package = manifest.name if manifest is not None else (package_name or grant.id)
    reason: DenialReason | None = None
    deny_id: str | None = None

    if manifest is not None and _static_requirement(manifest, capability) is None:
        reason = DenialReason(
            code="static_requirement_missing",
            category="static",
            message=(
                f"package {manifest.name!r} did not declare the requested "
                f"{capability.domain}.{capability.action} scope in kova.mod"
            ),
            details={
                "declared_domains": _display_domains(manifest.capabilities),
                "package": manifest.name,
            },
        )

    if reason is None and not _boundary_supports(boundary, capability):
        reason = DenialReason(
            code="boundary_unavailable",
            category="boundary",
            message=(
                f"{capability.domain}.{capability.action} is unavailable at "
                f"the {boundary} boundary"
            ),
            details={"boundary": boundary},
        )

    deny = None
    if reason is None:
        deny = grant.matching_deny(boundary, capability)
        if deny is not None:
            deny_id = deny.id
            reason = DenialReason(
                code=deny.code,
                category="policy",
                message=deny.message,
                details={"deny_id": deny.id, "grant_id": grant.id},
            )

    if reason is None and grant.applies(boundary, capability) is None:
        reason = _grant_failure(grant, boundary, capability)

    allowed = reason is None
    decision = "allow" if allowed else "deny"
    event = log.emit(
        kind=event_kind,
        decision=decision,
        boundary=boundary,
        package=package,
        capability=capability,
        reason=reason,
        grant_id=grant.id,
        deny_id=deny_id,
    )
    return Decision(
        allowed=allowed,
        boundary=boundary,
        package=package,
        capability=capability,
        reason=reason,
        grant_id=grant.id,
        deny_id=deny_id,
        audit_event=event,
    )


def _resource_from_dict(
    domain: str, value: Any, where: str, *, concrete: bool
) -> Resource:
    data = _require_dict(value, where)
    resource_type = _require_string(data.get("type"), f"{where}.type")
    if domain == "fs":
        _reject_unknown(data, {"type", "path"}, where)
        if resource_type != "path":
            _fail(f"{where}.type", "must be 'path' for fs")
        return Resource(
            "path",
            _canonical_path(
                data.get("path"), f"{where}.path", allow_tree=not concrete
            ),
        )
    if domain == "net":
        if resource_type == "host":
            _reject_unknown(data, {"type", "host", "port"}, where)
            port_value = data.get("port")
            port = (
                None
                if port_value is None
                else _parse_port(port_value, f"{where}.port")
            )
            return Resource(
                "host",
                _canonical_host(
                    data.get("host"),
                    f"{where}.host",
                    allow_wildcard=not concrete,
                ),
                port,
            )
        if resource_type == "network":
            _reject_unknown(data, {"type", "cidr", "port"}, where)
            port_value = data.get("port")
            port = (
                None
                if port_value is None
                else _parse_port(port_value, f"{where}.port")
            )
            if concrete:
                _fail(f"{where}.type", "concrete requests must name a host")
            return Resource(
                "network",
                _canonical_network(data.get("cidr"), f"{where}.cidr"),
                port,
            )
        _fail(f"{where}.type", "must be 'host' or 'network' for net")
    if domain == "proc":
        _reject_unknown(data, {"type", "program"}, where)
        if resource_type != "program":
            _fail(f"{where}.type", "must be 'program' for proc")
        program = _canonical_program(
            data.get("program"), f"{where}.program"
        )
        if concrete and program.endswith("/**"):
            _fail(f"{where}.program", "must name one program")
        return Resource("program", program)
    _reject_unknown(data, {"type", "key"}, where)
    if resource_type != "key":
        _fail(f"{where}.type", "must be 'key' for env")
    key = _canonical_env_key(data.get("key"), f"{where}.key")
    if concrete and key.endswith("*"):
        _fail(f"{where}.key", "must name one environment key")
    return Resource("key", key)


def evaluate_request(
    request: Mapping[str, Any],
    manifests: Mapping[str, Manifest] | Manifest,
    grant: Grant,
    *,
    auditor: AuditLog | None = None,
) -> Decision:
    data = _require_dict(dict(request), "request")
    _reject_unknown(
        data,
        {"schema", "boundary", "package", "domain", "action", "resource"},
        "request",
    )
    _schema(data, REQUEST_SCHEMA, "request")
    boundary = _require_string(data.get("boundary"), "request.boundary")
    if boundary not in BOUNDARIES:
        _fail("request.boundary", f"unknown boundary {boundary!r}")
    package_name = _package_name(data.get("package"), "request.package")
    if isinstance(manifests, Manifest):
        manifest = manifests
        if manifest.name != package_name:
            _fail(
                "request.package",
                f"manifest is {manifest.name!r}, not {package_name!r}",
            )
    else:
        try:
            manifest = manifests[package_name]
        except KeyError:
            _fail("request.package", f"unknown package {package_name!r}")
    domain = _require_string(data.get("domain"), "request.domain").lower()
    if domain.startswith("."):
        domain = domain[1:]
    if domain not in DOMAINS:
        _fail("request.domain", f"unknown domain {domain!r}")
    action = _require_string(data.get("action"), "request.action").lower()
    if action.startswith("."):
        action = action[1:]
    if action not in ACTIONS[domain]:
        _fail("request.action", f"invalid action for {domain}")
    resource = _resource_from_dict(
        domain, data.get("resource"), "request.resource", concrete=True
    )
    if domain == "net" and action in ("connect", "listen") and resource.port is None:
        _fail("request.resource.port", f"is required for net.{action}")
    return authorize_capability(
        manifest=manifest,
        grant=grant,
        boundary=boundary,
        capability=Capability(domain, action, resource),
        auditor=auditor,
    )


def _topological(graph: PackageGraph) -> list[str]:
    order: list[str] = []
    visiting: list[str] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            cycle = " -> ".join(visiting[visiting.index(name) :] + [name])
            raise AuthorityError(f"dependency cycle: {cycle}")
        manifest = graph.packages.get(name)
        if manifest is None:
            raise AuthorityError(f"missing dependency package {name!r}")
        visiting.append(name)
        for alias in sorted(manifest.dependencies):
            dependency = manifest.dependencies[alias]
            target = graph.packages.get(dependency.package)
            if target is None:
                raise AuthorityError(
                    f"missing dependency package {dependency.package!r}"
                )
            if (
                dependency.version is not None
                and dependency.version != target.version
            ):
                raise AuthorityError(
                    f"dependency version mismatch: {name!r} requires "
                    f"{dependency.package!r} {dependency.version!r}, "
                    f"resolved {target.version!r}"
                )
            visit(dependency.package)
        visiting.pop()
        visited.add(name)
        order.append(name)

    visit(graph.root)
    return order


def _subtree_requirements(
    graph: PackageGraph,
) -> tuple[list[str], dict[str, frozenset[Capability]]]:
    order = _topological(graph)
    memo: dict[str, frozenset[Capability]] = {}
    for name in order:
        manifest = graph.packages[name]
        capabilities = set(manifest.requirements)
        for alias in sorted(manifest.dependencies):
            capabilities.update(memo[manifest.dependencies[alias].package])
        memo[name] = frozenset(capabilities)
    return order, memo


def audit_package_graph(graph: PackageGraph) -> dict[str, Any]:
    order, subtree = _subtree_requirements(graph)
    packages: dict[str, Any] = {}
    diagnostics: list[dict[str, Any]] = []
    provenance: dict[tuple[Any, ...], set[str]] = {}

    for name in order:
        manifest = graph.packages[name]
        expected_domains = {
            capability.domain for capability in subtree[name]
        }
        expected = _display_domains(expected_domains)
        declared = _display_domains(manifest.capabilities)
        matches = expected == declared
        packages[name] = {
            "direct_domains": _display_domains(
                {capability.domain for capability in manifest.requirements}
            ),
            "aggregate_domains": expected,
            "declared_capabilities": declared,
            "declaration_matches": matches,
            "direct_requirements": [
                capability.to_dict()
                for capability in _sorted_capabilities(manifest.requirements)
            ],
            "subtree_requirements": [
                capability.to_dict()
                for capability in _sorted_capabilities(subtree[name])
            ],
        }
        if not matches:
            diagnostics.append(
                {
                    "code": "capability_aggregation_mismatch",
                    "package": name,
                    "message": (
                        "declared capabilities must equal the transitive "
                        "domain closure"
                    ),
                    "details": {
                        "declared": declared,
                        "expected": expected,
                    },
                }
            )
        for capability in manifest.requirements:
            provenance.setdefault(_sort_key(capability), set()).add(name)

    closure = subtree[graph.root]
    provenance_rows = []
    by_key = {_sort_key(capability): capability for capability in closure}
    for key in sorted(by_key):
        capability = by_key[key]
        provenance_rows.append(
            {
                "capability": capability.to_dict(),
                "packages": sorted(provenance.get(key, set())),
            }
        )
    return {
        "schema": AUDIT_REPORT_SCHEMA,
        "root": graph.root,
        "topological_order": order,
        "packages": packages,
        "aggregate": {
            "domains": _display_domains(
                {capability.domain for capability in closure}
            ),
            "capabilities": [
                capability.to_dict()
                for capability in _sorted_capabilities(closure)
            ],
        },
        "provenance": provenance_rows,
        "diagnostics": diagnostics,
    }


@dataclass(frozen=True)
class CompileIssue:
    code: str
    package: str
    message: str
    capability: Capability | None
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "package": self.package,
            "message": self.message,
            "capability": (
                None if self.capability is None else self.capability.to_dict()
            ),
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class CompileResult:
    ok: bool
    boundary: str
    issues: tuple[CompileIssue, ...]
    audit: Mapping[str, Any]
    audit_log: tuple[Mapping[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "kova.authority.compile-result/v1",
            "ok": self.ok,
            "boundary": self.boundary,
            "issues": [issue.to_dict() for issue in self.issues],
            "audit": dict(self.audit),
            "audit_log": [deepcopy(event) for event in self.audit_log],
        }


def compile_check(
    graph: PackageGraph,
    grant: Grant,
    boundary: str,
    *,
    auditor: AuditLog | None = None,
) -> CompileResult:
    """Check transitive requirements against one host grant/boundary pair."""

    if boundary not in BOUNDARIES:
        raise AuthorityError(f"unknown boundary {boundary!r}")
    log = AuditLog() if auditor is None else auditor
    report = audit_package_graph(graph)
    issues: list[CompileIssue] = []
    for diagnostic in report["diagnostics"]:
        issues.append(
            CompileIssue(
                code=diagnostic["code"],
                package=diagnostic["package"],
                message=diagnostic["message"],
                capability=None,
                details=diagnostic["details"],
            )
        )

    closure = [
        Capability(
            item["domain"],
            item["action"],
            _resource_from_dict(
                item["domain"],
                item["resource"],
                f"audit.{item['domain']}",
                concrete=False,
            ),
        )
        for item in report["aggregate"]["capabilities"]
    ]
    for capability in _sorted_capabilities(closure):
        decision = authorize_capability(
            manifest=None,
            grant=grant,
            boundary=boundary,
            capability=capability,
            auditor=log,
            event_kind="compile_check",
            package_name=graph.root,
        )
        if not decision.allowed and decision.reason is not None:
            issues.append(
                CompileIssue(
                    code=decision.reason.code,
                    package=graph.root,
                    message=decision.reason.message,
                    capability=capability,
                    details=decision.reason.details,
                )
            )
    return CompileResult(
        ok=not issues,
        boundary=boundary,
        issues=tuple(issues),
        audit=report,
        audit_log=tuple(log.events),
    )


@dataclass(frozen=True)
class DelegationResult:
    allowed: bool
    boundary: str
    effective: Grant | None
    reason: DenialReason | None
    audit_event: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "kova.authority.delegation/v1",
            "allowed": self.allowed,
            "boundary": self.boundary,
            "effective_grant_id": (
                None if self.effective is None else self.effective.id
            ),
            "reason": None if self.reason is None else self.reason.to_dict(),
            "audit_event": deepcopy(self.audit_event),
        }


def delegate_grant(
    parent: Grant,
    requested: Grant,
    boundary: str,
    *,
    auditor: AuditLog | None = None,
) -> DelegationResult:
    """Delegate a subset of ``parent`` to ``requested``.

    Attenuation and delegation use the same subset relation.  New boundaries,
    wider actions, wider resources, and capabilities covered by an existing
    deny are all rejected as escalation.
    """

    if boundary not in BOUNDARIES:
        raise AuthorityError(f"unknown boundary {boundary!r}")
    log = AuditLog() if auditor is None else auditor
    reason: DenialReason | None = None
    deny_id: str | None = None

    if not parent.applies_to(boundary) or not requested.applies_to(boundary):
        reason = DenialReason(
            code="delegation_escalation",
            category="delegation",
            message="both parent and requested grants must cover the delegation boundary",
            details={"boundary": boundary},
        )
    elif not requested.boundaries <= parent.boundaries:
        reason = DenialReason(
            code="delegation_escalation",
            category="delegation",
            message="delegation cannot add execution boundaries",
            details={
                "added_boundaries": sorted(
                    requested.boundaries - parent.boundaries
                )
            },
        )

    uncovered: list[Capability] = []
    reacquired: list[Capability] = []
    if reason is None:
        for capability in _sorted_capabilities(requested.allow):
            if not _boundary_supports(boundary, capability):
                reason = DenialReason(
                    code="boundary_unavailable",
                    category="boundary",
                    message=(
                        f"{capability.domain}.{capability.action} is unavailable "
                        f"at the {boundary} boundary"
                    ),
                    details={"boundary": boundary},
                )
                break
            deny = None
            for retained_boundary in sorted(requested.boundaries):
                deny = parent.matching_deny(retained_boundary, capability)
                if deny is not None:
                    break
            if deny is not None:
                deny_id = deny.id
                reacquired.append(capability)
                continue
            if parent.applies(boundary, capability) is None:
                uncovered.append(capability)
        if reason is None and reacquired:
            reason = DenialReason(
                code="explicit_denial",
                category="policy",
                message="delegation cannot reacquire a capability denied by the parent",
                details={
                    "capabilities": [
                        capability.to_dict()
                        for capability in _sorted_capabilities(reacquired)
                    ]
                },
            )
        elif reason is None and uncovered:
            reason = DenialReason(
                code="delegation_escalation",
                category="delegation",
                message="requested grant exceeds the parent capability ceiling",
                details={
                    "uncovered": [
                        capability.to_dict()
                        for capability in _sorted_capabilities(uncovered)
                    ]
                },
            )

    effective: Grant | None = None
    if reason is None:
        denies = []
        for deny in parent.denies:
            retained = deny.boundaries & requested.boundaries
            if retained:
                denies.append(replace(deny, boundaries=retained))
        for deny in requested.denies:
            if deny not in denies:
                denies.append(deny)
        effective = Grant(
            id=f"{parent.id}->{requested.id}",
            boundaries=requested.boundaries,
            allow=requested.allow,
            denies=tuple(denies),
        )
    event = log.emit(
        kind="delegation",
        decision="allow" if reason is None else "deny",
        boundary=boundary,
        package=requested.id,
        capability=None,
        reason=reason,
        grant_id=parent.id,
        deny_id=deny_id,
        details={
            "requested_grant_id": requested.id,
            "requested_capability_count": len(requested.allow),
        },
    )
    return DelegationResult(
        allowed=reason is None,
        boundary=boundary,
        effective=effective,
        reason=reason,
        audit_event=event,
    )


def load_json(path: str | Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as source:
        return json.load(source)


def manifest_from_file(path: str | Path) -> Manifest:
    return Manifest.from_dict(load_json(path), str(path))


def graph_from_file(path: str | Path) -> PackageGraph:
    return PackageGraph.from_dict(load_json(path), str(path))


def grant_from_file(path: str | Path) -> Grant:
    return Grant.from_dict(load_json(path), str(path))


def canonical_json(value: Any) -> str:
    """Return the stable serialization used by audit/evidence tooling."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def capability_set_subset(
    parent: Iterable[Capability], child: Iterable[Capability]
) -> bool:
    parent_values = tuple(parent)
    return all(
        any(_capability_covers(allowed, requested) for allowed in parent_values)
        for requested in child
    )


__all__ = [
    "ACTIONS",
    "AUDIT_REPORT_SCHEMA",
    "AUDIT_SCHEMA",
    "AuditLog",
    "BOUNDARIES",
    "BOUNDARY_SUPPORT",
    "Capability",
    "CompileIssue",
    "CompileResult",
    "Decision",
    "DelegationResult",
    "DenialReason",
    "Dependency",
    "DOMAINS",
    "GRANT_SCHEMA",
    "Grant",
    "GRAPH_SCHEMA",
    "MANIFEST_SCHEMA",
    "Manifest",
    "PackageGraph",
    "REQUEST_SCHEMA",
    "Resource",
    "audit_package_graph",
    "authorize_capability",
    "canonical_json",
    "capability_set_subset",
    "compile_check",
    "delegate_grant",
    "evaluate_request",
    "grant_from_file",
    "graph_from_file",
    "load_json",
    "manifest_from_file",
]
