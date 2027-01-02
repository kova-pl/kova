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
TIERS = frozenset({"TIER1_FREEZE", "STD_EXPERIMENTAL", "MOVE_TO_X", "INTERNAL_ONLY"})

IDENTIFIER_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*$"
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


def keel_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.kova")) if root.is_dir() else []


def locate_source_roots(
    root: Path, candidates: tuple[str, ...]
) -> tuple[list[str], list[Path], bool]:
    """Find populated source roots and expose legacy/new coexistence."""

    populated = []
    for name in candidates:
        files = keel_files(root / name)
        if files:
            populated.append((name, files))
    names = [name for name, _files in populated]
    files = [path for _name, paths in populated for path in paths]
    return names, files, len(names) > 1


def tokenize_keel_source(source: str) -> list[str]:
    """Tokenize masked Keel source into identifiers and punctuation."""

    masked = mask_keel_source(source)
    identifier = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    tokens = []
    index = 0
    while index < len(masked):
        char = masked[index]
        if char.isspace():
            index += 1
            continue
        if char.isascii() and (char.isalpha() or char == "_"):
            match = identifier.match(masked, index)
            if match is None:
                index += 1
                continue
            tokens.append(match.group(0))
            index = match.end()
            continue
        tokens.append(char)
        index += 1
    return tokens


def _parse_import_path(tokens: list[str], index: int) -> tuple[str | None, int]:
    if index >= len(tokens) or IDENTIFIER_RE.fullmatch(tokens[index]) is None:
        return None, index
    parts = [tokens[index]]
    index += 1
    while (
        index + 1 < len(tokens)
        and tokens[index] == "."
        and IDENTIFIER_RE.fullmatch(tokens[index + 1]) is not None
    ):
        parts.append(tokens[index + 1])
        index += 2
    return ".".join(parts), index


def _skip_braced_import_items(tokens: list[str], index: int) -> int:
    if index >= len(tokens) or tokens[index] != "{":
        return index
    depth = 0
    while index < len(tokens):
        if tokens[index] == "{":
            depth += 1
        elif tokens[index] == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return index


def _parse_import_at(tokens: list[str], index: int) -> tuple[str | None, int]:
    if tokens[index] == "lazy":
        if index + 1 >= len(tokens) or tokens[index + 1] != "import":
            return None, index
        index += 1
    if index >= len(tokens) or tokens[index] != "import":
        return None, index
    module, index = _parse_import_path(tokens, index + 1)
    if module is None:
        return None, index
    if (
        index + 1 < len(tokens)
        and tokens[index] == "as"
        and IDENTIFIER_RE.fullmatch(tokens[index + 1]) is not None
    ):
        index += 2
    elif index + 1 < len(tokens) and tokens[index] == "." and tokens[index + 1] == "{":
        index = _skip_braced_import_items(tokens, index + 1)
    elif index < len(tokens) and tokens[index] == "{":
        index = _skip_braced_import_items(tokens, index)
    while index < len(tokens) and tokens[index] == ";":
        index += 1
    return module, index


def keel_imports(source: str) -> list[str]:
    """Return fully qualified module paths from top-level import statements."""

    tokens = tokenize_keel_source(source)
    modules = []
    depth = 0
    delimiter_depth = 0
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"(", "["}:
            delimiter_depth += 1
            index += 1
            continue
        if token in {")", "]"}:
            delimiter_depth = max(0, delimiter_depth - 1)
            index += 1
            continue
        if token == "{":
            depth += 1
            index += 1
            continue
        if token == "}":
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and delimiter_depth == 0 and token in {"import", "lazy"}:
            module, end = _parse_import_at(tokens, index)
            if module is not None:
                modules.append(module)
                index = max(end, index + 1)
                continue
        index += 1
    return modules


def imported_packages(path: Path) -> list[str]:
    packages = []
    for module in keel_imports(path.read_text(encoding="utf-8")):
        parts = module.split(".")
        if parts[0] in PACKAGE_TREES and len(parts) > 1:
            packages.append(f"{parts[0]}.{parts[1]}")
    return packages


def has_opaque_import(path: Path) -> bool:
    return any(
        module in ("std.internal.opaque", "internal.opaque")
        or module.startswith(("std.internal.opaque.", "internal.opaque."))
        for module in keel_imports(path.read_text(encoding="utf-8"))
    )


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
        elif entry.is_file() and entry.suffix == ".kova":
            packages.add(f"{tree}.{entry.stem}")
    return packages


def package_for_file(path: Path, repo_root: Path, tree: str) -> str:
    rel = path.relative_to(repo_root / tree)
    if len(rel.parts) == 1:
        return f"{tree}.{rel.stem}"
    return f"{tree}.{rel.parts[0]}"


def resolved_module_path(repo_root: Path, module: str) -> Path | None:
    parts = module.split(".")
    if len(parts) < 2 or parts[0] not in PACKAGE_TREES:
        return None
    tree = parts[0]
    relative = Path(*parts[1:])
    candidates = (
        repo_root / tree / relative / f"{parts[-1]}.kova",
        repo_root / tree / relative.with_suffix(".kova"),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def package_graph(repo_root: Path, packages: set[str]) -> dict[str, set[str]]:
    # Classify by top-level owner, but follow the actual package declarations.
    # For example, importing std.bytes.bytesize does not import std.bytes.
    edges = {package: set() for package in packages}
    declarations = {}
    imports = {}
    for tree in PACKAGE_TREES:
        for path in keel_files(repo_root / tree):
            owner = package_for_file(path, repo_root, tree)
            if owner not in packages:
                continue
            source = path.read_text(encoding="utf-8")
            tokens = tokenize_keel_source(source)
            declared = _parse_import_path(tokens, tokens.index("package") + 1)[0] if "package" in tokens else None
            name = declared or owner
            declarations[path.resolve()] = name
            edges.setdefault(name, set())
            imports[path] = (owner, name, keel_imports(source))

    for path, (owner, source, modules) in imports.items():
        for module in modules:
            parts = module.split(".")
            if len(parts) < 2 or parts[0] not in PACKAGE_TREES:
                continue
            target = resolved_module_path(repo_root, module)
            if target == path.resolve():
                edges[owner].add(owner)
                continue
            imported = declarations.get(target, module)
            while imported not in edges and "." in imported:
                imported = imported.rsplit(".", 1)[0]
            if imported in edges and imported != source:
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
        if (row.get("tier") == "INTERNAL_ONLY") != (row.get("visibility") == "internal"):
            errors.append(Violation("manifest_invalid", "internal visibility disagrees with tier", package=package))
        if package.startswith("x.") != (row.get("tier") == "MOVE_TO_X"):
            errors.append(Violation("manifest_invalid", "extension namespace disagrees with tier", package=package))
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


def declaration_body(masked: str, start: int) -> str:
    """Return a balanced block after its opening brace."""
    depth = 1
    for token in re.compile(r"[{}]").finditer(masked, start):
        depth += 1 if token.group() == "{" else -1
        if not depth:
            return masked[start:token.start()]
    return ""


def contract_violations(root: Path) -> list[Violation]:
    """Check source-level contracts within each package, including split impls."""
    packages = {}
    for tree in PACKAGE_TREES:
        for path in keel_files(root / tree):
            source = path.read_text(encoding="utf-8")
            masked = mask_keel_source(source)
            package = re.search(r"(?m)^package\s+([\w.]+)", masked)
            key = package[1] if package else path.parent
            packages.setdefault(key, []).append((relative_posix(path, root), source, masked))

    failures = []
    for files in packages.values():
        cleanup = set()
        reads = set()
        returns = {}
        struct_fields = {}
        functions = []
        for _, _, masked in files:
            for decl in re.finditer(r"\bstruct\s+(\w+)[^{]*\{", masked):
                sbody = declaration_body(masked, decl.end())
                for fname, ftype in re.findall(r"\b(\w+)\s*:\s*(\w+)\b", sbody):
                    struct_fields[(decl[1], fname)] = ftype
            impls = []
            for impl in re.finditer(r"\bimpl(?:\[[^\]]*\])?\s+(\w+)\b[^{}]*\{", masked):
                body = declaration_body(masked, impl.end())
                target = re.search(r"\bfor\s+(\w+)", impl[0])
                impls.append((impl.end(), impl.end() + len(body), target[1] if target else impl[1]))
                if target and impl[1] == "Drop" and re.search(r"\bfn\s+drop\s*\(\s*move\s+self\s*\)", body):
                    cleanup.add(target[1])
                elif not target and re.search(r"\bpub\s+fn\s+(?:destroy|close|release|drop|free)\s*\((?:move |mut )?self\b", body):
                    cleanup.add(impl[1])
            for fn in re.finditer(r"\bfn\s+(\w+)[^{};]*\{", masked):
                owner = next((name for start, end, name in impls if start <= fn.start() < end), None)
                result = re.search(r"\)\s*->\s*(\w+)", fn[0])
                if result:
                    returns[owner, fn[1]] = owner if result[1] == "Self" else result[1]
                functions.append((fn, owner))

        # Factories can be declared later or in another file in this package.
        for fn, owner in functions:
            body = declaration_body(fn.string, fn.end())
            receivers = dict(re.findall(r"\b(\w+)\s*:\s*(\w+)", fn[0].partition("(")[2]))
            if owner:
                receivers["self"] = owner
            # Resolve directly typed locals and struct initializers in source order.
            for access in re.finditer(
                r"\blet\s+(?:mut\s+)?(\w+)\s*(?::\s*(\w+)|=\s*(?=(\w+)))"
                r"|(?<![.\w])(\w+)\s*\.\s*(\w+)\b(?!\s*(?:=(?!=)|\())", body
            ):
                local, explicit, initializer, receiver, field = access.groups()
                if local:
                    if explicit:
                        receivers[local] = explicit
                    else:
                        suffix = body[access.end() + len(initializer):].lstrip()
                        method = re.match(r"\.\s*(\w+)\s*\(", suffix)
                        if method:
                            target = receivers.get(initializer, initializer)
                            receivers[local] = returns.get((target, method[1])) if target else None
                        elif suffix.startswith("("):
                            receivers[local] = returns.get((None, initializer))
                        elif suffix.startswith("."):
                            proj = re.match(r"\.\s*(\w+)\b", suffix)
                            base_ty = receivers.get(initializer)
                            receivers[local] = struct_fields.get((base_ty, proj[1])) if (proj and base_ty) else None
                        else:
                            receivers[local] = receivers.get(initializer, initializer)
                elif receiver in receivers:
                    cur_ty = receivers[receiver]
                    if cur_ty:
                        reads.add((cur_ty, field))
                        cur_ty = struct_fields.get((cur_ty, field))
                        pos = access.end()
                        while cur_ty:
                            nxt = re.match(r"\s*\.\s*(\w+)\b(?!\s*(?:=(?!=)|\())", body[pos:])
                            if not nxt:
                                break
                            reads.add((cur_ty, nxt[1]))
                            cur_ty = struct_fields.get((cur_ty, nxt[1]))
                            pos += nxt.end()

        for path, source, masked in files:
            for decl in re.finditer(r"((?:@\w+(?:\([^)]*\))?\s+)*)(pub\s+)?struct\s+(\w+)[^{]*\{", masked):
                attrs, public, name = decl.groups()
                body = declaration_body(masked, decl.end())
                if name.endswith(("Policy", "Config")):
                    for field in re.findall(r"\b(\w+)\s*:", body):
                        # LoadedConfig.value is decoded output for callers, not an input policy.
                        if (path, name, field) == ("x/config_core/config_core.kova", "LoadedConfig", "value"):
                            continue
                        # dns_parse_resolv_conf returns these decoded /etc/resolv.conf
                        # fields to callers. They aren't resolver policy inputs.
                        if (path, name) == ("std/net/dns.kova", "DnsResolvConfig") and field in {
                            "nameservers", "search_domains", "ndots", "timeout_secs", "attempts",
                        }:
                            continue
                        if (name, field) not in reads:
                            failures.append(Violation("LINT-STD-DEAD-POLICY",
                                                      f"{name}.{field} has no runtime read", path))
                if not public or "@unique" not in attrs or name in cleanup:
                    continue
                # Aggregate owners of auto-dropping fields need no manual destructor.
                if re.search(r":\s*(?:\*(?:mut|const)\b|(?:OpaqueHandle|Bytes|Vec|HashMap|File|Socket)\b)"
                             r"|\b(?:handle|fd|ptr|addr|raw)\s*:\s*[iu]\d+", body):
                    failures.append(Violation("LINT-STD-UNIQUE-DESTROY",
                                              f"{name} owns a resource without cleanup", path))

            for fn in re.finditer(r"\bpub\s+fn\s+(\w+)(?:\[[^\]]*\])?\s*\([^{};]*?\)\s*->\s*([^{};]+)\{", masked):
                if not re.fullmatch(r"(?:String|\[\](?:mut )?\w+|[iu]\d+|usize)", fn[2].strip()):
                    continue
                body = declaration_body(masked, fn.end())
                # Inspect original literal spelling only at a real, unmasked catch.
                for catch in re.finditer(r"\bcatch\b", body):
                    tail = source[fn.end() + catch.end():]
                    if re.match(r'\s*(?:(?:\|\w+\||\w+)\s*)?\{\s*(?:return\s+)?(?:""|\[\]|0)\s*;?\s*\}', tail):
                        failures.append(Violation("LINT-STD-NO-SILENT-EMPTY",
                                                  f"{fn[1]} swallows failure without Result or Option", path))
                        break
    return failures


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

    runtime_names, runtime_files, runtime_coexist = locate_source_roots(
        root, ("rt", "runtime")
    )
    if not runtime_names:
        violations.append(Violation("runtime_root_missing", "neither rt/ nor runtime/ exists"))
        runtime_imports = []
        runtime_ok = False
        runtime_name = None
    else:
        runtime_name = runtime_names[0]
        runtime_ok = True
        if runtime_coexist:
            runtime_ok = False
            violations.append(
                Violation(
                    "runtime_root_coexistence",
                    "both rt/ and runtime/ contain .kova files; "
                    "legacy and new runtime roots must not coexist",
                )
            )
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
        runtime_ok = runtime_ok and not runtime_imports

    compiler_names, compiler_files, compiler_coexist = locate_source_roots(
        root, ("compiler", "stage1")
    )
    if not compiler_names:
        violations.append(Violation("compiler_root_missing", "neither compiler/ nor stage1/ exists"))
        compiler_imports = []
        compiler_ok = False
        compiler_name = None
    else:
        compiler_name = compiler_names[0]
        compiler_ok = True
        if compiler_coexist:
            compiler_ok = False
            violations.append(
                Violation(
                    "compiler_root_coexistence",
                    "both compiler/ and stage1/ contain .kova files; "
                    "legacy and new compiler roots must not coexist",
                )
            )
        compiler_imports = []
        allowed_x_isa_prefixes = (
            "compiler/direct_aarch64/",
            "compiler/direct_x86_64/",
            "compiler/direct_common/",
            "compiler/ct_jit/",
            "compiler/v2/backend/",
        )
        for path in compiler_files:
            rel_path = relative_posix(path, root)
            for imported in imported_packages(path):
                if imported.startswith("x."):
                    # In-repo `packages/kova_isa` (`x.isa`) is governed by
                    # `audit_isa_boundaries.py` and `cmake/KovaIsaBootstrapSources.cmake`
                    # (strictly closed 7-file L1 allowlist for Stage-1, zero circular
                    # external repo dependency). Permit it only in direct ISA & CT-JIT modules.
                    if (imported == "x.isa" or imported.startswith("x.isa.")) and rel_path.startswith(
                        allowed_x_isa_prefixes
                    ):
                        continue
                    compiler_imports.append(
                        {
                            "path": rel_path,
                            "imported": imported,
                        }
                    )
                    violations.append(
                        Violation(
                            "compiler_x_import",
                            f"compiler imports {imported}; compiler -> external repo -> compiler is forbidden",
                            path=rel_path,
                            imported=imported,
                        )
                    )
        compiler_ok = compiler_ok and not compiler_imports

    scan_trees = [
        (tree, root / tree) for tree in PACKAGE_TREES if (root / tree).is_dir()
    ]
    for name in compiler_names:
        scan_trees.append((name, root / name))
    for name in runtime_names:
        scan_trees.append((name, root / name))

    core_imports = []
    if (root / "core").exists():
        violations.append(
            Violation(
                "legacy_core_root",
                "top-level core/ directory is retired; use std.* or runtime/ (rt.*)",
                path="core",
            )
        )
    for tree_name, tree_root in scan_trees:
        for path in keel_files(tree_root):
            rel = relative_posix(path, root)
            package = (
                package_for_file(path, root, tree_name)
                if tree_name in PACKAGE_TREES
                else None
            )
            for module in keel_imports(path.read_text(encoding="utf-8")):
                if module.startswith("core.") or (
                    module == "core" and not (path.parent / "core.kova").is_file()
                ):
                    core_imports.append(
                        {"path": rel, "package": package, "imported": module}
                    )
                    violations.append(
                        Violation(
                            "legacy_core_import",
                            f"imports retired core namespace `{module}`; use std.* or rt.*",
                            path=rel,
                            package=package,
                            imported=module,
                        )
                    )
    core_ok = not (root / "core").exists() and not core_imports

    allowed_opaque = opaque_allowlist(manifest) if manifest else {}
    allowed_opaque_files = {
        path for paths in allowed_opaque.values() for path in paths
    }
    opaque_imports = []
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
    contracts = contract_violations(root)
    violations.extend(contracts)
    checks = {
        "std_contracts": {"ok": not contracts},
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
        "core_retirement": {
            "ok": core_ok,
            "imports": core_imports,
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
            "runtime_dirs": runtime_names,
            "compiler_dirs": compiler_names,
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
