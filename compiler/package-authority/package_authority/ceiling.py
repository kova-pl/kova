"""Project boundary-specific effective host grants onto runtime ceiling bits."""

from ipaddress import ip_address, ip_network
from string import ascii_letters, digits

from .host import Grant
from .scopes import _numeric_suffix, check_boundary, resource_covers, supports

# These values mirror include/keel/runtime/rt_core.h.
KEEL_CAP_FS_READ = 1 << 0
KEEL_CAP_FS_WRITE = 1 << 1
KEEL_CAP_NET_EGRESS = 1 << 2
KEEL_CAP_NET_LISTEN = 1 << 3
KEEL_CAP_SPAWN = 1 << 4
KEEL_CAP_ENV = 1 << 6

_RUNTIME_BITS = {
    ("fs", "read"): KEEL_CAP_FS_READ,
    ("fs", "write"): KEEL_CAP_FS_WRITE,
    ("net", "connect"): KEEL_CAP_NET_EGRESS,
    ("net", "resolve"): KEEL_CAP_NET_EGRESS,
    ("net", "listen"): KEEL_CAP_NET_LISTEN,
    ("proc", "spawn"): KEEL_CAP_SPAWN,
    ("env", "read"): KEEL_CAP_ENV,
}


def _denied_addresses(denied, version):
    if denied.kind == "network":
        subnet = ip_network(denied.value)
        if subnet.version == version:
            yield int(subnet.network_address), int(subnet.broadcast_address)
    elif denied.value.startswith("*."):
        suffix = _numeric_suffix(denied.value)
        if version == 4 and suffix is not None:
            for first_octet in range(256):
                address = (first_octet << 24) | suffix
                yield address, address
    else:
        try:
            address = ip_address(denied.value)
        except ValueError:
            return
        # IPv6 networks also cover zone-qualified spellings. An exact IPv6
        # host deny cannot exhaust the spellings of any address in a CIDR.
        if version == 4 and address.version == version:
            yield int(address), int(address)


def _network_has_remaining(scope, denies):
    network = ip_network(scope.value)
    cursor = int(network.network_address)
    end = int(network.broadcast_address)
    intervals = sorted(
        interval for denied in denies for interval in _denied_addresses(denied, network.version)
    )
    for start, stop in intervals:
        if start > cursor:
            return True
        cursor = max(cursor, stop + 1)
        if cursor > end:
            return False
    return True


def _key_has_remaining(scope, denies):
    prefix = scope.value[:-1]
    exact = {deny.value for deny in denies if not deny.value.endswith("*")}
    prefixes = {deny.value[:-1] for deny in denies if deny.value.endswith("*")}
    # An exact key remains unless explicitly denied. Search its extensions
    # only when needed. A denied prefix prunes all descendants.
    pending = [prefix]
    while pending:
        key = pending.pop()
        if key in prefixes:
            continue
        if key and key not in exact:
            return True
        alphabet = ascii_letters + "_"
        if key:
            alphabet += digits + ".-"
        pending.extend(key + char for char in alphabet)
    return False


def _has_remaining(scope, denies):
    if any(resource_covers(deny, scope) for deny in denies):
        return False
    if scope.kind == "network":
        return _network_has_remaining(scope, denies)
    if scope.kind == "key" and scope.value.endswith("*"):
        return _key_has_remaining(scope, denies)
    # Paths, commands and DNS patterns have an unbounded choice of segments,
    # command names or labels. Finitely many narrower denies leave a witness.
    return True


def runtime_ceiling(grant: Grant, boundary: str) -> int:
    """Set an action bit only when some concrete host scope remains at the boundary."""
    check_boundary(boundary)
    if not grant.applies_to(boundary):
        return 0
    denied = {}
    for rule in grant.denies:
        if boundary in rule.boundaries:
            for atom in rule.capabilities:
                denied.setdefault((atom.domain, atom.action, atom.resource.port), set()).add(atom.resource)
    mask = 0
    for atom in grant.allow:
        if not supports(boundary, atom):
            continue
        bit = _RUNTIME_BITS[atom.domain, atom.action]
        if mask & bit:
            continue
        relevant = denied.get((atom.domain, atom.action, atom.resource.port), ())
        if _has_remaining(atom.resource, relevant):
            mask |= bit
    return mask
