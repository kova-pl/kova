"""Parsing and set relations for normalized authority atoms."""

from dataclasses import dataclass
from decimal import Decimal
from ipaddress import IPv4Address, ip_address, ip_network
import re
from typing import Iterable

DOMAINS = ("fs", "net", "proc", "env")
ACTIONS = {
    "fs": frozenset(("read", "write")),
    "net": frozenset(("connect", "listen", "resolve")),
    "proc": frozenset(("spawn",)),
    "env": frozenset(("read",)),
}
PORT_ACTIONS = {"connect", "listen"}
BOUNDARIES = ("mcp_test", "wasi", "native_ui", "browser_vfs")
BOUNDARY_SUPPORT = {
    "mcp_test": ACTIONS,
    "wasi": {domain: actions for domain, actions in ACTIONS.items() if domain != "proc"},
    "native_ui": ACTIONS,
    "browser_vfs": {
        "fs": ACTIONS["fs"],
        "net": frozenset(("connect", "resolve")),
        "env": ACTIONS["env"],
    },
}

RESOURCE_FIELDS = {
    "path": "path", "host": "host", "network": "cidr", "program": "program", "key": "key",
}
SCOPE_FIELDS = {
    "fs": {"paths": "path"},
    "net": {"hosts": "host", "cidrs": "network"},
    "proc": {"programs": "program"},
    "env": {"keys": "key"},
}
DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")


class AuthorityError(ValueError):
    """Invalid authority input or resolved package graph."""

    def __init__(self, message: str, code: str = "invalid_authority_input"):
        super().__init__(message)
        self.code = code


def fail(where, message):
    raise AuthorityError(f"{where}: {message}")


def object_value(value, where, fields=None):
    if not isinstance(value, dict):
        fail(where, "must be an object")
    if fields is not None:
        unknown = value.keys() - fields
        if unknown:
            fail(where, f"unknown field(s): {', '.join(sorted(unknown))}")
    return value


def array(value, where, *, nonempty=False):
    if not isinstance(value, list):
        fail(where, "must be an array")
    if nonempty and not value:
        fail(where, "must not be empty")
    return value


def string(value, where):
    if not isinstance(value, str):
        fail(where, "must be a string")
    if not value:
        fail(where, "must not be empty")
    if "\0" in value:
        fail(where, "must not contain NUL")
    return value


def identifier(value, where):
    name = string(value, where)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name):
        fail(where, "must be a package identifier")
    return name


def check_schema(data, expected, where):
    if data.get("schema") != expected:
        fail(where, f"schema must be {expected!r}")


def unique(values, where):
    items = tuple(values)
    if len(set(items)) != len(items):
        fail(where, "must not contain duplicates")
    return items


def tag(value, where, *, strict=False):
    value = string(value, where)
    return value if strict else value.lower().removeprefix(".")


def domains(value, where, *, strict=False):
    names = []
    for index, item in enumerate(array(value, where)):
        at = f"{where}[{index}]"
        name = tag(item, at, strict=strict)
        if strict:
            if not name.startswith("."):
                fail(at, "capability domains must start with '.'")
            name = name[1:]
        if name not in DOMAINS:
            fail(at, f"unknown capability domain {name!r}")
        names.append(name)
    return frozenset(unique(names, where))


def display_domains(values):
    return [f".{name}" for name in sorted(set(values))]


def check_boundary(boundary):
    if boundary not in BOUNDARIES:
        raise AuthorityError(f"unknown boundary {boundary!r}")


def boundary_set(value, where):
    names = []
    for index, item in enumerate(array(value, where, nonempty=True)):
        at = f"{where}[{index}]"
        name = string(item, at)
        if name not in BOUNDARIES:
            fail(at, f"unknown execution boundary {name!r}")
        names.append(name)
    return frozenset(unique(names, where))


def port_number(value, where):
    if not (
        (isinstance(value, int) and not isinstance(value, bool))
        or (isinstance(value, float) and value.is_integer())
        or (isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value())
    ):
        fail(where, "must be an integer")
    if not 1 <= value <= 65535:
        fail(where, "must be in [1, 65535]")
    return int(value)


def _path(value, where, concrete):
    if not value.startswith("/"):
        fail(where, "must be an absolute POSIX path")
    if "\\" in value:
        fail(where, "must use '/' separators")
    tree = value.endswith("/**")
    if tree and concrete:
        fail(where, "subtree wildcard '/**' is not allowed here")
    if value in ("/", "/**"):
        return value
    base = value[:-3] if tree else value
    if base.endswith("/") and base != "/":
        fail(where, "must not end with '/'")
    segments = base[1:].split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        fail(where, "must be a canonical path without empty, '.', or '..' segments")
    if "*" in base:
        fail(where, "only a terminal '/**' wildcard is supported")
    return value


def _host(value, where, concrete):
    value = value.lower()
    if "/" in value or any(char.isspace() for char in value):
        fail(where, "must be a bare host name or address")
    if value == "*" or value.startswith("*."):
        if concrete:
            fail(where, "wildcard host is not allowed here")
        if value == "*":
            return value
        labels = value[2:].split(".")
        if len(labels) < 2 or not all(DNS_LABEL.fullmatch(label) for label in labels):
            fail(where, "must be '*.' followed by a fully qualified domain name")
        return value
    try:
        return str(ip_address(value))
    except ValueError:
        if not all(DNS_LABEL.fullmatch(label) for label in value.split(".")):
            fail(where, "must be a DNS name, IP address, or '*.<domain>'")
        return value


def resource(kind, value, where, *, concrete=False, port=None):
    value = string(value, where)
    if kind == "path":
        value = _path(value, where, concrete)
    elif kind == "host":
        value = _host(value, where, concrete)
    elif kind == "network":
        try:
            value = str(ip_network(value))
        except ValueError:
            fail(where, "must be a canonical CIDR network")
    elif kind == "program":
        if value.startswith("/"):
            _path(value, where, False)
            if concrete and value.endswith("/**"):
                fail(where, "must name one program")
        elif not re.fullmatch(r"[A-Za-z0-9_+.@-]+", value):
            fail(where, "must be an absolute program path, subtree, or bare command")
    elif kind == "key":
        if "=" in value:
            fail(where, "must not contain '='")
        if value != "*" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*\*?", value):
            fail(where, "must be an environment key, optionally ending with '*'")
        if concrete and value.endswith("*"):
            fail(where, "must name one environment key")
    return Resource(kind, value, port)


@dataclass(frozen=True)
class Resource:
    kind: str
    value: str
    port: int | None = None

    def to_dict(self):
        result = {"type": self.kind, RESOURCE_FIELDS[self.kind]: self.value}
        if self.port is not None:
            result["port"] = self.port
        return result


@dataclass(frozen=True)
class Capability:
    domain: str
    action: str
    resource: Resource

    def to_dict(self):
        return {
            "domain": self.domain,
            "action": self.action,
            "resource": self.resource.to_dict(),
        }


def ordered(capabilities):
    def sort_key(atom):
        scope = atom.resource
        return atom.domain, atom.action, scope.kind, scope.value, scope.port or -1

    return sorted(capabilities, key=sort_key)


def supports(boundary, capability):
    return capability.action in BOUNDARY_SUPPORT[boundary].get(capability.domain, ())


def flatten_scope(domain, value, where, *, strict=False):
    fields = SCOPE_FIELDS[domain]
    scope = object_value(value, where)
    if "actions" not in scope:
        fail(where, "missing actions")
    actions = []
    for index, item in enumerate(array(scope["actions"], f"{where}.actions", nonempty=True)):
        at = f"{where}.actions[{index}]"
        action = tag(item, at, strict=strict)
        if action not in ACTIONS[domain]:
            fail(at, f"action {action!r} is not valid for {domain}")
        actions.append(action)
    unique(actions, f"{where}.actions")
    object_value(scope, where, fields.keys() | {"actions"} | ({"ports"} if domain == "net" else set()))

    selectors = []
    for field, kind in fields.items():
        at = f"{where}.{field}"
        if domain == "net" and field not in scope:
            continue
        items = array(scope.get(field), at, nonempty=strict or domain != "net")
        parsed = [resource(kind, item, f"{at}[{index}]") for index, item in enumerate(items)]
        if strict:
            unique(items, at)
        selectors.extend(parsed)
    if not selectors:
        fail(where, "net scopes require hosts and/or cidrs")

    ports = (None,)
    if domain == "net":
        if scope.get("ports") is not None or (strict and "ports" in scope):
            at = f"{where}.ports"
            ports = unique(
                (port_number(item, f"{at}[{index}]")
                 for index, item in enumerate(array(scope["ports"], at, nonempty=True))),
                at,
            )
        elif PORT_ACTIONS.intersection(actions):
            fail(where, "connect/listen scopes require ports")
    return frozenset(
        Capability(domain, action, Resource(selector.kind, selector.value, port))
        for selector in selectors for port in ports for action in actions
    )


def flatten_map(value, where, *, strict=False):
    scopes = object_value(value, where, set(DOMAINS))
    return frozenset(
        capability
        for domain in DOMAINS if domain in scopes
        for index, entry in enumerate(array(scopes[domain], f"{where}.{domain}"))
        for capability in flatten_scope(domain, entry, f"{where}.{domain}[{index}]", strict=strict)
    )


def request_resource(domain, value, *, strict=False):
    where = "request.resource"
    data = object_value(value, where)
    kind = string(data.get("type"), f"{where}.type")
    expected, = SCOPE_FIELDS[domain].values() if domain != "net" else ("host",)
    if kind != expected:
        if domain != "net":
            fail(f"{where}.type", f"must be {expected!r} for {domain}")
        if kind == "network" and not strict:
            object_value(data, where, {"type", "cidr", "port"})
            if data.get("port") is not None:
                port_number(data["port"], f"{where}.port")
            fail(f"{where}.type", "concrete requests must name a host")
        fail(f"{where}.type", "must be 'host' for net")
    field = RESOURCE_FIELDS[kind]
    allowed = {"type", field} | ({"port"} if domain == "net" else set())
    object_value(data, where, allowed)
    port = None
    if data.get("port") is not None or (strict and "port" in data):
        port = port_number(data["port"], f"{where}.port")
    return resource(kind, data.get(field), f"{where}.{field}", concrete=True, port=port)


def _path_covers(parent, child):
    if not parent.endswith("/**"):
        return parent == child
    base = parent[:-3]
    child_base = child.removesuffix("/**")
    return child_base == base or child_base.startswith(base + "/")


def _host_covers(parent, child):
    if parent == "*" or parent == child:
        return True
    if not parent.startswith("*.") or not child.endswith(parent[1:]):
        return False
    return DNS_LABEL.fullmatch(child[:-len(parent[1:])]) is not None


def _address(value):
    try:
        return ip_address(value)
    except ValueError:
        return None


def resource_covers(parent, child):
    if parent.port != child.port:
        return False
    p, c = parent.value, child.value
    if parent.kind == "network":
        network = ip_network(p)
        if child.kind == "network":
            subnet = ip_network(c)
            return subnet.version == network.version and subnet.subnet_of(network)
        if child.kind == "host":
            address = _address(c)
            return address is not None and address in network
    if parent.kind == "host" and child.kind == "network":
        return p == "*"
    if parent.kind != child.kind:
        return False
    if parent.kind in ("path", "program"):
        return _path_covers(p, c)
    if parent.kind == "host":
        return _host_covers(p, c)
    return c.startswith(p[:-1]) if p.endswith("*") else p == c


def _numeric_suffix(host):
    """The last three octets of a numeric wildcard, if it can match IPv4."""
    if not host.startswith("*."):
        return None
    try:
        return int(IPv4Address("0" + host[1:]))
    except ValueError:
        return None


def resource_intersects(left, right):
    if left.port != right.port:
        return False
    if left.kind == right.kind == "network":
        return ip_network(left.value).overlaps(ip_network(right.value))
    if {left.kind, right.kind} == {"host", "network"}:
        host, network = (left, right) if left.kind == "host" else (right, left)
        suffix = _numeric_suffix(host.value)
        subnet = ip_network(network.value)
        if suffix is not None and subnet.version == 4:
            first_octet = int(subnet.network_address) & 0xFF000000
            return IPv4Address(first_octet | suffix) in subnet
    return resource_covers(left, right) or resource_covers(right, left)


def covers(parent, child):
    return (parent.domain, parent.action) == (child.domain, child.action) and resource_covers(
        parent.resource, child.resource
    )


def intersects(left, right):
    return (left.domain, left.action) == (right.domain, right.action) and resource_intersects(
        left.resource, right.resource
    )


def capability_set_subset(parent: Iterable[Capability], child: Iterable[Capability]) -> bool:
    ceiling = tuple(parent)
    return all(any(covers(allowed, atom) for allowed in ceiling) for atom in child)
