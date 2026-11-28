"""Normalize registry locks and versioned dependency graphs."""

from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter

from tools.registry.index_format import SemVer, normalize_sha256, validate_package_name
from tools.registry.lock_trust import (
    LOCK_FORMAT, LockedPackage, canonical_json_bytes, lockfile_from_mapping,
    locked_package_from_mapping, sha256_bytes,
)

GRAPH_FORMAT = "kovar.manager.audit.lock-graph/v1"


class AuditInputError(ValueError):
    """Malformed audit input."""


def fields(value, where, required, optional=()):
    if not isinstance(value, dict):
        raise AuditInputError(f"{where} must be an object")
    missing = sorted(set(required) - value.keys())
    unknown = sorted(value.keys() - set(required) - set(optional))
    if missing:
        raise AuditInputError(f"{where} is missing {missing[0]!r}")
    if unknown:
        raise AuditInputError(f"{where} has unknown field {unknown[0]!r}")
    return value


def package_id(package):
    return f"{package.name}@{package.version}"


def validate_package_id(value, where):
    name, separator, version = value.partition("@")
    if not separator:
        raise AuditInputError(f"{where} must be an exact name@version")
    validate_package_name(name, path=where)
    SemVer.parse(version, path=where)


@dataclass
class LockGraph:
    digest: str
    packages: dict[str, LockedPackage]
    entry_points: frozenset[str] | None = None
    parents: dict[str, list[str]] = field(init=False)
    order: tuple[str, ...] = field(init=False)
    roots: dict[str, set[str]] = field(init=False)

    def __post_init__(self):
        if not self.packages:
            raise AuditInputError("lock graph must contain at least one package")
        self.parents = {identity: [] for identity in self.packages}
        for identity, package in self.packages.items():
            for edge in package.dependencies:
                target = package_id(edge)
                if target not in self.parents:
                    raise AuditInputError(f"locked edge {identity} -> {target} has no target")
                self.parents[target].append(identity)
        try:
            self.order = tuple(TopologicalSorter(self.parents).static_order())
        except CycleError as error:
            raise AuditInputError("locked dependency graph contains a cycle") from error

        if self.entry_points is None:
            self.entry_points = frozenset(identity for identity in self.parents if not self.parents[identity])
        self.roots = {}
        for identity in self.order:
            reachable_from = set()
            for parent in self.parents[identity]:
                reachable_from.update(self.roots[parent])
            if identity in self.entry_points:
                reachable_from.add(identity)
            if not reachable_from:
                raise AuditInputError(f"locked package {identity} is unreachable from the declared roots")
            self.roots[identity] = reachable_from

    def paths(self, identity, root=None):
        """Yield every path to an affected package, optionally within one root."""
        path = []
        stack = [iter((identity,))]
        while stack:
            node = next(stack[-1], None)
            if node is None:
                stack.pop()
                if path:
                    path.pop()
                continue
            if root is not None and root not in self.roots[node]:
                continue
            path.append(node)
            stack.append(iter(self.parents[node]))
            if node in self.entry_points and (root is None or root == node):
                yield tuple(reversed(path))


def parse_graph(value):
    if not isinstance(value, dict):
        raise AuditInputError("lock must be a JSON object")
    if value.get("format") == LOCK_FORMAT:
        lock = lockfile_from_mapping(value, require_signatures=False)
        return LockGraph(lock.digest, {package_id(pkg): pkg for pkg in lock.packages})

    obj = fields(value, "lock graph", ("format", "digest", "packages"), ("roots",))
    if obj["format"] != GRAPH_FORMAT:
        raise AuditInputError(f"unsupported lock format {obj['format']!r}")
    if not isinstance(obj["packages"], list):
        raise AuditInputError("lock graph packages must be an array")

    packages = {}
    for index, entry in enumerate(obj["packages"]):
        package = locked_package_from_mapping(
            entry, path=f"packages[{index}]", require_signature=False,
        )
        identity = package_id(package)
        if identity in packages:
            raise AuditInputError(f"duplicate locked identity {identity}")
        packages[identity] = package

    packages = dict(sorted(packages.items(), key=lambda entry: entry[1].key))
    body = {"format": GRAPH_FORMAT, "packages": [pkg.to_mapping() for pkg in packages.values()]}
    roots = None
    if "roots" in obj:
        if not isinstance(obj["roots"], list) or not obj["roots"]:
            raise AuditInputError("lock graph roots must be a nonempty array")
        roots = set()
        for identity in obj["roots"]:
            if not isinstance(identity, str) or identity not in packages:
                raise AuditInputError(f"lock graph root {identity!r} is not a locked identity")
            if identity in roots:
                raise AuditInputError(f"duplicate lock graph root {identity}")
            roots.add(identity)
        body["roots"] = sorted(roots)
    digest = sha256_bytes(canonical_json_bytes(body))
    if normalize_sha256(obj["digest"], path="lock graph digest") != digest:
        raise AuditInputError("lock graph digest does not match its canonical body")
    return LockGraph(digest, packages, frozenset(roots) if roots is not None else None)
