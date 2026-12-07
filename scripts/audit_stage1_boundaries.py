#!/usr/bin/env python3
"""Audit stage1 import acyclicity, facade direction, and repository layering."""

import argparse
from collections import deque
import json
from pathlib import Path
import re


DEFAULT_ROOT = Path(__file__).resolve().parents[1]
IMPORT = re.compile(r"^import[ \t]+([\w.]*\w)", re.MULTILINE)
DECLARATION = re.compile(
    r"^(?:pub(?:\s*\([^)]*\))?\s+)?(?:unsafe\s+)?(?:async\s+)?"
    r"(?:fn|struct|enum|const|let|trait|impl|extern)\b",
    re.MULTILINE,
)
NON_CODE = re.compile(r'//[^\n]*|/\*.*?\*/|f?"(?:\\.|[^"\\])*"', re.DOTALL)
INTERPOLATION = re.compile(r"(?<!\{)\{([^{}]+)\}(?!\})")
ENTRYPOINT_ROLE_SUFFIXES = ("s1", "vm")


def read_text(path):
    return path.read_text(encoding="utf-8")


def clean_code(text):
    def mask(match):
        token = match[0]
        if token.startswith('f"'):
            return " ".join(INTERPOLATION.findall(token)) + "\n" * token.count("\n")
        return "\n" * token.count("\n") + " "

    return NON_CODE.sub(mask, text)


def import_records(path):
    code = clean_code(read_text(path))
    for match in IMPORT.finditer(code):
        line = code.count("\n", 0, match.start()) + 1
        yield match[1], line


def keel_files(base):
    return sorted(base.rglob("*.keel")) if base.is_dir() else []


def module_name(path, base):
    return path.relative_to(base).with_suffix("").as_posix()


def resolve_stage1_import(source, name, root, stage1):
    relative = name.replace(".", "/") + ".keel"
    for base in (source.parent, stage1, root):
        candidate = base / relative
        if candidate.is_file():
            try:
                return module_name(candidate, stage1)
            except ValueError:
                return None
    return None


def stage1_graph(root):
    stage1 = root / "stage1"
    paths = keel_files(stage1)
    modules = {module_name(path, stage1): path for path in paths}
    graph = {module: set() for module in modules}
    code = {}
    for module, path in modules.items():
        source = clean_code(read_text(path))
        code[module] = source
        for match in IMPORT.finditer(source):
            target = resolve_stage1_import(path, match[1], root, stage1)
            if target in graph:
                graph[module].add(target)
    return modules, graph, code


def strongly_connected_components(graph):
    index = {}
    lowlink = {}
    stack = []
    on_stack = set()
    components = []
    next_index = 0

    def visit(node):
        nonlocal next_index
        index[node] = lowlink[node] = next_index
        next_index += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(graph[node]):
            if neighbor not in index:
                visit(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], index[neighbor])
        if lowlink[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return components


def cycle_path(graph, component):
    members = set(component)
    start = min(component)

    def search(node, path, seen):
        for neighbor in sorted(graph[node] & members):
            if neighbor == start:
                return path + [start]
            if neighbor in seen:
                continue
            found = search(neighbor, path + [neighbor], seen | {neighbor})
            if found:
                return found
        return None

    return search(start, [start], {start})


def import_cycles(graph):
    cycles = []
    for component in strongly_connected_components(graph):
        self_loop = len(component) == 1 and component[0] in graph[component[0]]
        if len(component) > 1 or self_loop:
            cycles.append({
                "scc": sorted(component),
                "path": cycle_path(graph, component),
            })
    return sorted(cycles, key=lambda cycle: tuple(cycle["path"]))


def shortest_path(graph, start, target):
    if start == target:
        return [start]
    parents = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for neighbor in sorted(graph[node]):
            if neighbor in parents:
                continue
            parents[neighbor] = node
            if neighbor == target:
                path = []
                current = target
                while current is not None:
                    path.append(current)
                    current = parents[current]
                return list(reversed(path))
            queue.append(neighbor)
    return None


def facade_children(module, graph, code):
    dependencies = graph[module]
    thin = not DECLARATION.search(code[module]) and len(dependencies) >= 2
    children = set(dependencies) if thin else set()

    stem = Path(module).stem
    prefixes = {stem + "_"}
    for suffix in ENTRYPOINT_ROLE_SUFFIXES:
        marker = "_" + suffix
        if stem.endswith(marker):
            prefixes.add(stem[:-len(marker)] + "_")
    for prefix in sorted(prefixes, key=lambda value: (-len(value), value)):
        family = {
            dependency
            for dependency in dependencies
            if Path(dependency).parent == Path(module).parent
            and Path(dependency).stem.startswith(prefix)
        }
        if len(family) >= 2:
            children.update(family)
            break
    return children


def detect_facades(graph, code):
    facades = {}
    for module in sorted(graph):
        children = facade_children(module, graph, code)
        if children:
            facades[module] = children
    return facades


def facade_inversions(graph, facades):
    inversions = []
    for facade, children in sorted(facades.items()):
        for child in sorted(children):
            path = shortest_path(graph, child, facade)
            if path:
                inversions.append({
                    "facade": facade,
                    "child": child,
                    "path": path,
                })
    return sorted(
        inversions,
        key=lambda inversion: (inversion["facade"], inversion["child"], inversion["path"]),
    )


def in_namespace(name, namespace):
    return name == namespace or name.startswith(namespace + ".")


def resolves_to_stage1(source, name, root):
    relative = name.replace(".", "/") + ".keel"
    stage1 = root / "stage1"
    for base in (source.parent, root, stage1):
        candidate = base / relative
        if candidate.is_file():
            try:
                candidate.relative_to(stage1)
            except ValueError:
                return False
            return True
    return False


def layering_violations(root):
    violations = []
    for layer in ("std", "rt"):
        base = root / layer
        for path in keel_files(base):
            for name, line in import_records(path):
                reason = None
                if layer == "std" and in_namespace(name, "rt"):
                    reason = "imports rt namespace"
                elif in_namespace(name, "stage1"):
                    reason = "imports stage1 namespace"
                elif resolves_to_stage1(path, name, root):
                    reason = "imports local stage1 module"
                if reason:
                    violations.append({
                        "layer": layer,
                        "module": path.relative_to(root).as_posix(),
                        "import": name,
                        "line": line,
                        "reason": reason,
                    })
    return sorted(
        violations,
        key=lambda violation: (
            violation["layer"],
            violation["module"],
            violation["line"],
            violation["import"],
        ),
    )


def audit(root):
    modules, graph, code = stage1_graph(root)
    facades = detect_facades(graph, code)
    cycles = import_cycles(graph)
    inversions = facade_inversions(graph, facades)
    layering = layering_violations(root)
    return {
        "ok": not cycles and not inversions and not layering,
        "stage1_modules": len(modules),
        "stage1_edges": sum(len(dependencies) for dependencies in graph.values()),
        "facades": sorted(facades),
        "cycles": cycles,
        "facade_inversions": inversions,
        "layering_violations": layering,
    }


def print_report(report):
    status = "PASS" if report["ok"] else "FAIL"
    print(f"Stage-1 boundary audit: {status}")
    print(f"stage1 modules: {report['stage1_modules']}")
    print(f"stage1 import edges: {report['stage1_edges']}")
    print(f"facades: {len(report['facades'])}")
    if report["facades"]:
        print("  " + ", ".join(report["facades"]))
    for cycle in report["cycles"]:
        print("cycle: " + " -> ".join(cycle["path"]))
    for inversion in report["facade_inversions"]:
        print("facade inversion: " + " -> ".join(inversion["path"]))
    for violation in report["layering_violations"]:
        print(
            f"layering violation: {violation['module']}:{violation['line']} "
            f"{violation['import']} ({violation['reason']})"
        )
    if report["ok"]:
        print("violations: 0 cycles, 0 facade inversions, 0 layering violations")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    report = audit(args.root.expanduser().resolve())
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
