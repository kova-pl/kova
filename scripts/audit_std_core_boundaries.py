#!/usr/bin/env python3
"""Audit the Core Std package boundary ratchet.

The contract is intentionally source-based: it checks the package-level import
graph and the checked-in manifest rather than compiler internals. This keeps
the gate independent of the stage1 -> compiler directory cutover.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys


DEFAULT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = Path("contracts/std_core_manifest.json")
PACKAGE_TREES = ("std", "x")
TIERS = frozenset({"core", "extract_r09", "extract_r10", "optional_sdk"})

IMPORT_RE = re.compile(
    r"(?m)^[ \t]*import[ \t]+(?P<package>(?:std|x)\.[A-Za-z_][A-Za-z0-9_]*)"
)
OPAQUE_IMPORT_RE = re.compile(
    r"(?m)^[ \t]*import[ \t]+std\.internal\.opaque\b"
)


@dataclass(frozen=True)
class Violation:
    kind: str
    message: str
    path: str | None = None
    package: str | None = None
    imported: str | None = None

    def as_dict(self) -> dict:
        row = {"kind": self.kind, "message": self.message}
        if self.path is not None:
            row["path"] = self.path
        if self.package is not None:
            row["package"] = self.package
        if self.imported is not None:
            row["imported"] = self.imported
        return row


@dataclass(frozen=True)
class Warning:
    kind: str
    message: str
    path: str | None = None
    package: str | None = None

    def as_dict(self) -> dict:
        row = {"kind": self.kind, "message": self.message}
        if self.path is not None:
            row["path"] = self.path
        if self.package is not None:
            row["package"] = self.package
        return row


def relative_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def mask_keel_source(source: str) -> str:
    """Blank comments and quoted literals while preserving line structure."""

    masked = list(source)

    def blank(start: int, end: int) -> None:
        for index in range(start, end):
            if masked[index] not in "\r\n":
                masked[index] = " "

    index = 0
    length = len(source)
    while index < length:
        if source.startswith("//", index):
            end = index + 2
            while end < length and source[end] not in "\r\n":
                end += 1
            blank(index, end)
            index = end
            continue
        if source.startswith("/*", index):
            depth = 1
            end = index + 2
            while end < length and depth:
                if source.startswith("/*", end):
                    depth += 1
                    end += 2
                elif source.startswith("*/", end):
                    depth -= 1
                    end += 2
                else:
                    end += 1
            blank(index, end)
            index = end
            continue
        if source[index] in "\"'":
            quote = source[index]
            end = index + 1
            while end < length and source[end] not in "\r\n":
                if source[end] == "\\":
                    end += 2
                elif source[end] == quote:
                    end += 1
                    break
                else:
                    end += 1
            blank(index, min(end, length))
            index = end
            continue
        index += 1
    return "".join(masked)


def read_masked(path: Path) -> str:
    return mask_keel_source(path.read_text(encoding="utf-8"))


def keel_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.keel")) if root.is_dir() else []


def discover_packages(repo_root: Path, tree: str) -> set[str]:
    tree_root = repo_root / tree
    if not tree_root.is_dir():
        return set()
    packages = set()
    for entry in tree_root.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            packages.add(f"{tree}.{entry.name}")
        elif entry.is_file() and entry.suffix == ".keel":
            packages.add(f"{tree}.{entry.stem}")
    return packages


def package_for_file(path: Path, repo_root: Path, tree: str) -> str:
    rel = path.relative_to(repo_root / tree)
    if len(rel.parts) == 1:
        return f"{tree}.{rel.stem}"
    return f"{tree}.{rel.parts[0]}"


def imported_packages(path: Path) -> list[str]:
    return [match.group("package") for match in IMPORT_RE.finditer(read_masked(path))]


def has_opaque_import(path: Path) -> bool:
    return bool(OPAQUE_IMPORT_RE.search(read_masked(path)))


def package_graph(repo_root: Path, packages: set[str]) -> dict[str, set[str]]:
    edges = {package: set() for package in packages}
    for tree in PACKAGE_TREES:
        for path in keel_files(repo_root / tree):
            source = package_for_file(path, repo_root, tree)
            if source not in edges:
                continue
            for imported in imported_packages(path):
                if imported in packages and imported != source:
                    edges[source].add(imported)
    return edges


def strongly_connected_components(edges: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(edges[node]):
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])
        if lowlinks[node] == indices[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            components.append(sorted(component))

    for node in sorted(edges):
        if node not in indices:
            visit(node)
    return components


def cycle_key(cycle: list[str]) -> tuple[str, ...]:
    return tuple(sorted(cycle))


def load_manifest(path: Path) -> tuple[dict | None, list[Violation]]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        return None, [Violation("manifest_unreadable", f"cannot read manifest: {error}")]
    except json.JSONDecodeError as error:
        return None, [Violation("manifest_invalid", f"manifest is not valid JSON: {error}")]

    errors = []
    if not isinstance(manifest, dict):
        return None, [Violation("manifest_invalid", "manifest root must be an object")]
    if manifest.get("schema_version") != 1:
        errors.append(Violation("manifest_invalid", "schema_version must be 1"))
    packages = manifest.get("packages")
    if not isinstance(packages, dict):
        errors.append(Violation("manifest_invalid", "packages must be an object"))
        packages = {}
    for package, row in packages.items():
        if not isinstance(package, str) or not isinstance(row, dict):
            errors.append(
                Violation(
                    "manifest_invalid",
                    "package entries must be objects",
                    package=package if isinstance(package, str) else None,
                )
            )
            continue
        if row.get("tier") not in TIERS:
            errors.append(
                Violation(
                    "manifest_invalid",
                    f"tier must be one of {', '.join(sorted(TIERS))}",
                    package=package,
                )
            )
        if not isinstance(row.get("target_repo"), str) or not row["target_repo"]:
            errors.append(
                Violation(
                    "manifest_invalid",
                    "target_repo must be a non-empty string",
                    package=package,
                )
            )
        allowlist = row.get("allow_internal_opaque")
        if not isinstance(allowlist, list) or not all(
            isinstance(path, str) for path in allowlist
        ):
            errors.append(
                Violation(
                    "manifest_invalid",
                    "allow_internal_opaque must be an array of relative file paths",
                    package=package,
                )
            )
    cycles = manifest.get("known_scc_cycles")
    if not isinstance(cycles, list) or not all(
        isinstance(cycle, list)
        and cycle
        and all(isinstance(member, str) for member in cycle)
        for cycle in cycles
    ):
        errors.append(
            Violation(
                "manifest_invalid",
                "known_scc_cycles must be an array of non-empty package arrays",
            )
        )
    return manifest, errors


def opaque_allowlist(manifest: dict) -> dict[str, set[str]]:
    allowed = {}
    for package, row in manifest["packages"].items():
        paths = set(row.get("allow_internal_opaque", []))
        if paths:
            allowed[package] = paths
    return allowed


def audit(root: Path, manifest_path: Path) -> dict:
    root = root.resolve()
    manifest_path = (
        manifest_path
        if manifest_path.is_absolute()
        else root / manifest_path
    ).resolve()
    manifest, manifest_violations = load_manifest(manifest_path)
    violations = list(manifest_violations)
    warnings: list[Warning] = []

    packages = set()
    for tree in PACKAGE_TREES:
        packages.update(discover_packages(root, tree))
    manifest_packages = set(manifest["packages"]) if manifest else set()
    unclassified = sorted(packages - manifest_packages)
    for package in unclassified:
        tree = package.split(".", 1)[0]
        violations.append(
            Violation(
                "unclassified_package",
                "top-level package is not classified in the Core Std manifest",
                path=package.replace(".", "/", 1),
                package=package,
            )
        )
    for package in sorted(manifest_packages - packages):
        warnings.append(
            Warning(
                "stale_manifest_package",
                "manifest package has no corresponding top-level package",
                package=package,
            )
        )

    runtime_root = None
    for name in ("rt", "runtime"):
        if (root / name).is_dir():
            runtime_root = root / name
            break
    if runtime_root is None:
        violations.append(Violation("runtime_root_missing", "neither rt/ nor runtime/ exists"))
        runtime_files: list[Path] = []
        runtime_imports = []
        runtime_ok = False
        runtime_name = None
    else:
        runtime_name = runtime_root.name
        runtime_files = keel_files(runtime_root)
        runtime_imports = []
        for path in runtime_files:
            for imported in imported_packages(path):
                runtime_imports.append(
                    {
                        "path": relative_posix(path, root),
                        "imported": imported,
                    }
                )
                violations.append(
                    Violation(
                        "runtime_std_import",
                        f"runtime imports {imported}; rt/ must remain below std/ and x/",
                        path=relative_posix(path, root),
                        imported=imported,
                    )
                )
        runtime_ok = not runtime_imports

    compiler_root = None
    for name in ("compiler", "stage1"):
        if (root / name).is_dir():
            compiler_root = root / name
            break
    if compiler_root is None:
        violations.append(Violation("compiler_root_missing", "neither compiler/ nor stage1/ exists"))
        compiler_files: list[Path] = []
        compiler_imports = []
        compiler_ok = False
        compiler_name = None
    else:
        compiler_name = compiler_root.name
        compiler_files = keel_files(compiler_root)
        compiler_imports = []
        for path in compiler_files:
            for imported in imported_packages(path):
                if imported.startswith("x."):
                    compiler_imports.append(
                        {
                            "path": relative_posix(path, root),
                            "imported": imported,
                        }
                    )
                    violations.append(
                        Violation(
                            "compiler_x_import",
                            f"compiler imports {imported}; compiler -> external repo -> compiler is forbidden",
                            path=relative_posix(path, root),
                            imported=imported,
                        )
                    )
        compiler_ok = not compiler_imports

    allowed_opaque = opaque_allowlist(manifest) if manifest else {}
    allowed_opaque_files = {
        path for paths in allowed_opaque.values() for path in paths
    }
    opaque_imports = []
    scan_trees = [
        (tree, root / tree) for tree in PACKAGE_TREES if (root / tree).is_dir()
    ]
    if compiler_root is not None:
        scan_trees.append((compiler_name, compiler_root))
    if runtime_root is not None:
        scan_trees.append((runtime_name, runtime_root))
    for tree_name, tree_root in scan_trees:
        for path in keel_files(tree_root):
            if not has_opaque_import(path):
                continue
            rel = relative_posix(path, root)
            package = None
            if tree_name in PACKAGE_TREES:
                package = package_for_file(path, root, tree_name)
            opaque_imports.append({"path": rel, "package": package})
            if rel not in allowed_opaque_files:
                violations.append(
                    Violation(
                        "internal_opaque_import",
                        "imports std.internal.opaque outside the manifest allowlist",
                        path=rel,
                        package=package,
                        imported="std.internal.opaque",
                    )
                )
    for path in sorted(allowed_opaque_files - {
        row["path"] for row in opaque_imports
    }):
        warnings.append(
            Warning(
                "stale_internal_opaque_allowlist",
                "allowlisted file no longer imports std.internal.opaque",
                path=path,
            )
        )
    opaque_ok = not any(
        violation.kind == "internal_opaque_import" for violation in violations
    )

    graph = package_graph(root, packages)
    components = strongly_connected_components(graph)
    actual_cycles = [
        component
        for component in components
        if len(component) > 1 or component[0] in graph[component[0]]
    ]
    allowed_cycles = (
        [sorted(cycle) for cycle in manifest["known_scc_cycles"]]
        if manifest
        else []
    )
    actual_keys = {cycle_key(cycle) for cycle in actual_cycles}
    allowed_keys = {cycle_key(cycle) for cycle in allowed_cycles}
    new_cycles = sorted(
        (list(cycle) for cycle in actual_keys - allowed_keys),
        key=lambda cycle: cycle,
    )
    stale_cycles = sorted(
        (list(cycle) for cycle in allowed_keys - actual_keys),
        key=lambda cycle: cycle,
    )
    for cycle in new_cycles:
        violations.append(
            Violation(
                "new_scc_cycle",
                "package-level SCC is not in the manifest allowlist: "
                + " <-> ".join(cycle),
            )
        )
    for cycle in stale_cycles:
        warnings.append(
            Warning(
                "stale_scc_allowlist",
                "manifest SCC no longer exists: " + " <-> ".join(cycle),
            )
        )
    cycles_ok = not new_cycles

    tier_counts = {}
    if manifest:
        for row in manifest["packages"].values():
            tier = row["tier"]
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
    checks = {
        "classification": {
            "ok": not unclassified,
            "unclassified": unclassified,
        },
        "runtime_boundary": {
            "ok": runtime_ok,
            "imports": runtime_imports,
        },
        "compiler_boundary": {
            "ok": compiler_ok,
            "x_imports": compiler_imports,
        },
        "internal_opaque": {
            "ok": opaque_ok,
            "imports": opaque_imports,
        },
        "package_cycles": {
            "ok": cycles_ok,
            "actual": actual_cycles,
            "allowed": allowed_cycles,
            "new": new_cycles,
            "stale": stale_cycles,
        },
    }
    return {
        "schema_version": 1,
        "ok": not violations,
        "roots": {
            "packages": list(PACKAGE_TREES),
            "runtime": runtime_name,
            "compiler": compiler_name,
        },
        "manifest": relative_posix(manifest_path, root),
        "inventory": {
            "top_level_packages": len(packages),
            "std_packages": len(discover_packages(root, "std")),
            "x_packages": len(discover_packages(root, "x")),
            "tiers": tier_counts,
            "keel_files": {
                "std": len(keel_files(root / "std")),
                "x": len(keel_files(root / "x")),
                "runtime": len(runtime_files),
                "compiler": len(compiler_files),
            },
        },
        "checks": checks,
        "warnings": [warning.as_dict() for warning in warnings],
        "violations": [violation.as_dict() for violation in violations],
        "summary": {"violations": len(violations), "warnings": len(warnings)},
    }


def print_text_report(report: dict, *, stdout=None) -> None:
    stream = stdout or sys.stdout
    if report["ok"]:
        print(
            "std core boundary audit: PASS "
            f"({report['inventory']['top_level_packages']} packages, "
            f"runtime={report['roots']['runtime']}, "
            f"compiler={report['roots']['compiler']})",
            file=stream,
        )
    else:
        print("std core boundary audit: FAIL", file=stream)
    for violation in report["violations"]:
        location = violation.get("path")
        prefix = f"{location}: " if location else ""
        print(f"ERROR [{violation['kind']}] {prefix}{violation['message']}", file=stream)
    for warning in report["warnings"]:
        location = warning.get("path")
        prefix = f"{location}: " if location else ""
        print(f"WARN [{warning['kind']}] {prefix}{warning['message']}", file=stream)
    print(
        f"summary: {report['summary']['violations']} violation(s), "
        f"{report['summary']['warnings']} warning(s)",
        file=stream,
    )


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="repository root (defaults to the script's parent repository)",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help="manifest path, relative to --root unless absolute",
    )
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = audit(args.root, args.manifest)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_text_report(report)
    if report["violations"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
