"""Static manifest validation and resolved package graph aggregation."""

from dataclasses import dataclass, field
from typing import Mapping

from .scopes import (
    AuthorityError, Capability, check_schema, display_domains, domains, fail,
    flatten_map, identifier, object_value, ordered, string,
)

MANIFEST_SCHEMA = "kovar.mod/v1"
GRAPH_SCHEMA = "kovar.authority.graph/v1"
AUDIT_REPORT_SCHEMA = "kovar.authority.audit-report/v1"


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
    def from_dict(cls, value, where="manifest", *, strict=False):
        data = object_value(value, where, {"schema", "name", "version", "capabilities", "requires", "deps"})
        check_schema(data, MANIFEST_SCHEMA, where)
        name = identifier(data.get("name"), f"{where}.name")
        version = string(data.get("version"), f"{where}.version")
        declared = domains(data.get("capabilities"), f"{where}.capabilities", strict=strict)
        default_requirements = None if strict else {}
        requirements = flatten_map(
            data.get("requires", default_requirements), f"{where}.requires", strict=strict
        )
        missing = {atom.domain for atom in requirements} - declared
        if missing:
            fail(
                f"{where}.capabilities",
                "must include domains used by direct requirements: "
                + ", ".join(display_domains(missing)),
            )

        dependencies = {}
        for alias, value in object_value(data.get("deps", {}), f"{where}.deps").items():
            identifier(alias, f"{where}.deps key")
            at = f"{where}.deps.{alias}"
            if isinstance(value, str) and not strict:
                dependencies[alias] = Dependency(identifier(value, at))
                continue
            dep = object_value(value, at, {"package", "version"})
            package = identifier(dep.get("package", None if strict else alias), f"{at}.package")
            dep_version = dep.get("version")
            if dep_version is not None or (strict and "version" in dep):
                dep_version = string(dep_version, f"{at}.version")
            dependencies[alias] = Dependency(package, dep_version)
        return cls(name, version, declared, requirements, dependencies)


@dataclass(frozen=True)
class PackageGraph:
    root: str
    packages: Mapping[str, Manifest]

    @classmethod
    def from_dict(cls, value, where="graph", *, strict=False):
        data = object_value(value, where, {"schema", "root", "packages"})
        check_schema(data, GRAPH_SCHEMA, where)
        root = identifier(data.get("root"), f"{where}.root")
        raw_packages = object_value(data.get("packages"), f"{where}.packages")
        if not raw_packages:
            fail(f"{where}.packages", "must not be empty")
        packages = {}
        for name, value in raw_packages.items():
            identifier(name, f"{where}.packages key")
            manifest = Manifest.from_dict(value, f"{where}.packages.{name}", strict=strict)
            if manifest.name != name:
                fail(f"{where}.packages.{name}.name", f"must match package key {name!r}")
            packages[name] = manifest
        if root not in packages:
            fail(f"{where}.root", f"unknown root package {root!r}")
        return cls(root, packages)


def _postorder(graph):
    def edges(name):
        manifest = graph.packages.get(name)
        if manifest is None:
            raise AuthorityError(f"missing dependency package {name!r}", "missing_dependency")
        return iter(sorted(manifest.dependencies.items()))

    # A frame holds the remaining dependency edges of an active package.
    order = []
    done = set()
    active = {graph.root: 0}
    stack = [(graph.root, edges(graph.root))]
    while stack:
        name, dependencies = stack[-1]
        edge = next(dependencies, None)
        if edge is None:
            stack.pop()
            del active[name]
            done.add(name)
            order.append(name)
            continue
        _, dep = edge
        target = graph.packages.get(dep.package)
        if target is None:
            raise AuthorityError(f"missing dependency package {dep.package!r}", "missing_dependency")
        if dep.version is not None and dep.version != target.version:
            raise AuthorityError(
                f"dependency version mismatch: {name!r} requires "
                f"{dep.package!r} {dep.version!r}, resolved {target.version!r}",
                "dependency_version_mismatch",
            )
        if dep.package in active:
            cycle = [package for package, _ in stack[active[dep.package]:]] + [dep.package]
            raise AuthorityError("dependency cycle: " + " -> ".join(cycle), "dependency_cycle")
        if dep.package not in done:
            active[dep.package] = len(stack)
            stack.append((dep.package, edges(dep.package)))
    return order


def _domains(atoms):
    return display_domains(atom.domain for atom in atoms)


def _audit_graph(graph):
    order = _postorder(graph)
    subtree = {}
    packages = {}
    provenance = {}
    diagnostics = []
    for name in order:
        manifest = graph.packages[name]
        direct = manifest.requirements
        aggregate = direct.union(
            *(subtree[dep.package] for dep in manifest.dependencies.values())
        )
        subtree[name] = aggregate
        declared = display_domains(manifest.capabilities)
        expected = _domains(aggregate)
        packages[name] = {
            "direct_domains": _domains(direct),
            "aggregate_domains": expected,
            "declared_capabilities": declared,
            "declaration_matches": expected == declared,
            "direct_requirements": [atom.to_dict() for atom in ordered(direct)],
            "subtree_requirements": [atom.to_dict() for atom in ordered(aggregate)],
        }
        if expected != declared:
            diagnostics.append({
                "code": "capability_aggregation_mismatch",
                "package": name,
                "message": "declared capabilities must equal the transitive domain closure",
                "details": {"declared": declared, "expected": expected},
            })
        for atom in direct:
            provenance.setdefault(atom, []).append(name)

    closure = ordered(subtree[graph.root])
    report = {
        "schema": AUDIT_REPORT_SCHEMA,
        "root": graph.root,
        "topological_order": order,
        "packages": packages,
        "aggregate": {
            "domains": _domains(closure),
            "capabilities": [atom.to_dict() for atom in closure],
        },
        "provenance": [
            {"capability": atom.to_dict(), "packages": sorted(provenance[atom])}
            for atom in closure
        ],
        "diagnostics": diagnostics,
    }
    return report, closure


def audit_package_graph(graph: PackageGraph) -> dict:
    """Return a deterministic report on the root's resolved dependency closure."""
    report, _ = _audit_graph(graph)
    return report
