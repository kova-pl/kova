#!/usr/bin/env python3
"""Audit stage1 import acyclicity, facade direction, and repository layering."""

import argparse
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path


COMPILER_ROOT = "compiler"
DEFAULT_ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT_FACADES = frozenset({"kova_s1"})
ENTRYPOINT_ROLE_SUFFIXES = ("s1", "vm")
TEMPLATE_TAGS = frozenset({"f", "sql", "cmd", "log"})
DECLARATION_KEYWORDS = frozenset(
    {"fn", "struct", "enum", "const", "let", "trait", "impl", "extern"}
)


@dataclass(frozen=True)
class Token:
    text: str
    line: int


@dataclass(frozen=True)
class ImportRecord:
    name: str
    line: int


@dataclass(frozen=True)
class SourceFacts:
    imports: tuple
    has_declarations: bool
    is_main: bool


def read_text(path):
    return path.read_text(encoding="utf-8")


def identifier_start(char):
    return char == "_" or "A" <= char <= "Z" or "a" <= char <= "z"


def identifier_continue(char):
    return identifier_start(char) or "0" <= char <= "9"


def identifier(text):
    return bool(text) and identifier_start(text[0]) and all(
        identifier_continue(char) for char in text[1:]
    )


def advance_newline(text, index):
    if text[index] == "\r" and index + 1 < len(text) and text[index + 1] == "\n":
        return index + 2
    return index + 1


def skip_line_comment(text, index):
    index += 2
    while index < len(text) and text[index] not in "\r\n":
        index += 1
    return index


def skip_block_comment(text, index, line):
    depth = 1
    index += 2
    while index < len(text) and depth:
        if text.startswith("/*", index):
            depth += 1
            index += 2
        elif text.startswith("*/", index):
            depth -= 1
            index += 2
        elif text[index] in "\r\n":
            line += 1
            index = advance_newline(text, index)
        else:
            index += 1
    return index, line


def skip_quoted(text, index, line, quote):
    index += 1
    while index < len(text) and text[index] not in "\r\n":
        if text[index] == "\\":
            index += 1
            if index < len(text) and text[index] not in "\r\n":
                index += 1
        elif text[index] == quote:
            return index + 1, line
        else:
            index += 1
    return index, line


def skip_template_hole(text, index, line):
    closers = []
    while index < len(text):
        char = text[index]
        if char in "\r\n":
            return index, line
        if char in "\"'":
            index, line = skip_quoted(text, index, line, char)
        elif text.startswith("//", index):
            index = skip_line_comment(text, index)
        elif text.startswith("/*", index):
            index, line = skip_block_comment(text, index, line)
        elif char in "([{":
            closers.append({"(": ")", "[": "]", "{": "}"}[char])
            index += 1
        elif char in ")]}":
            if not closers and char == "}":
                return index + 1, line
            if closers and char == closers[-1]:
                closers.pop()
            index += 1
        elif char == ":" and not closers:
            while index < len(text) and text[index] not in "\r\n}":
                index += 1
            if index < len(text) and text[index] == "}":
                return index + 1, line
            return index, line
        else:
            index += 1
    return index, line


def skip_template(text, index, line):
    index += 1
    while index < len(text):
        char = text[index]
        if char in "\r\n":
            return index, line
        if char == "\\":
            index += 1
            if index < len(text) and text[index] not in "\r\n":
                index += 1
        elif char == '"':
            return index + 1, line
        elif char in "{}" and index + 1 < len(text) and text[index + 1] == char:
            index += 2
        elif char == "{":
            index, line = skip_template_hole(text, index + 1, line)
        else:
            index += 1
    return index, line


def scan_tokens(text):
    tokens = []
    index = 0
    line = 1
    while index < len(text):
        char = text[index]
        if char in " \t\f\v":
            index += 1
        elif char in "\r\n":
            line += 1
            index = advance_newline(text, index)
        elif text.startswith("//", index):
            index = skip_line_comment(text, index)
        elif text.startswith("/*", index):
            index, line = skip_block_comment(text, index, line)
        elif char in "\"'":
            index, line = skip_quoted(text, index, line, char)
        elif identifier_start(char):
            start = index
            index += 1
            while index < len(text) and identifier_continue(text[index]):
                index += 1
            word = text[start:index]
            if index < len(text) and text[index] == '"' and word in TEMPLATE_TAGS:
                index, line = skip_template(text, index, line)
            else:
                tokens.append(Token(word, line))
        else:
            if char in ".{}":
                tokens.append(Token(char, line))
            index += 1
    return tuple(tokens)


def parse_import(tokens, index):
    if index >= len(tokens) or not identifier(tokens[index].text):
        return None
    parts = [tokens[index].text]
    index += 1
    while index < len(tokens) and tokens[index].text == ".":
        if index + 1 >= len(tokens) or tokens[index + 1].text == "{":
            return ".".join(parts), index
        if not identifier(tokens[index + 1].text):
            return ".".join(parts), index
        parts.append(tokens[index + 1].text)
        index += 2
    return ".".join(parts), index


def source_facts(text):
    tokens = scan_tokens(text)
    imports = []
    depth = 0
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.text == "{":
            depth += 1
        elif token.text == "}":
            depth = max(0, depth - 1)
        elif depth == 0 and token.text == "import":
            parsed = parse_import(tokens, index + 1)
            if parsed:
                name, end = parsed
                imports.append(ImportRecord(name, token.line))
                index = end
                continue
        index += 1

    has_declarations = False
    depth = 0
    for token in tokens:
        if token.text == "{":
            depth += 1
        elif token.text == "}":
            depth = max(0, depth - 1)
        elif depth == 0 and token.text in DECLARATION_KEYWORDS:
            has_declarations = True
            break
    is_main = [token.text for token in tokens[:2]] == ["package", "main"] and (
        len(tokens) == 2 or tokens[2].text != "."
    )
    return SourceFacts(tuple(imports), has_declarations, is_main)


def keel_files(base):
    return sorted(base.rglob("*.kova")) if base.is_dir() else []


def module_name(path, base):
    return path.relative_to(base).with_suffix("").as_posix()


def first_module_path(candidates):
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def module_candidates(base, parts):
    flat = base.joinpath(*parts[:-1], parts[-1] + ".kova")
    nested = base.joinpath(*parts, parts[-1] + ".kova")
    return nested, flat


def relative_import_candidates(source, parts, stage1):
    leaf = parts[-1] + ".kova"
    return tuple(dict.fromkeys((
        source.parent.joinpath(*parts[:-1], leaf),
        stage1.joinpath(*parts[:-1], leaf),
        stage1 / leaf,
        source.parent.joinpath(*parts, leaf),
        stage1.joinpath(*parts, leaf),
    )))


def stage1_import_candidates(source, parts, stage1):
    relative = parts[1:]
    leaf = parts[-1] + ".kova"
    return tuple(dict.fromkeys((
        stage1.joinpath(*relative[:-1], leaf),
        *relative_import_candidates(source, parts, stage1),
    )))


def resolve_import(source, name, root):
    parts = tuple(name.split("."))
    if not parts or not all(identifier(part) for part in parts):
        return None

    stage1 = root / COMPILER_ROOT
    first = parts[0]
    if first == "std" and len(parts) > 1:
        return first_module_path(module_candidates(root / "std", parts[1:]))
    if first == "rt" and len(parts) > 1:
        for directory in (root / "runtime", root / "rt"):
            resolved = first_module_path(module_candidates(directory, parts[1:]))
            if resolved is not None:
                return resolved
        return None
    if first == "stage1" and len(parts) > 1:
        return first_module_path(stage1_import_candidates(source, parts, stage1))
    if first == "x" and len(parts) > 1:
        return None

    return first_module_path(relative_import_candidates(source, parts, stage1))


def module_in_stage1(path, root):
    try:
        path.relative_to(root / COMPILER_ROOT)
    except ValueError:
        return False
    return True


def resolve_stage1_import(source, name, root, stage1):
    resolved = resolve_import(source, name, root)
    if resolved is None or not module_in_stage1(resolved, root):
        return None
    return module_name(resolved, stage1)


def stage1_graph(root):
    stage1 = root / COMPILER_ROOT
    paths = keel_files(stage1)
    modules = {module_name(path, stage1): path for path in paths}
    graph = {module: set() for module in modules}
    facts = {}
    for module, path in modules.items():
        source = source_facts(read_text(path))
        facts[module] = source
        for record in source.imports:
            target = resolve_stage1_import(path, record.name, root, stage1)
            if target in graph:
                graph[module].add(target)
    return modules, graph, facts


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


def facade_children(module, graph, facts):
    dependencies = graph[module]
    if module in ENTRYPOINT_FACADES:
        return set(dependencies)

    thin = not facts[module].has_declarations and len(dependencies) >= 2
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


def detect_facades(graph, facts):
    facades = {}
    for module in sorted(graph):
        children = facade_children(module, graph, facts)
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
    resolved = resolve_import(source, name, root)
    return resolved is not None and module_in_stage1(resolved, root)


def layering_violations(root):
    violations = []
    manifest = root / "contracts/std_core_manifest.json"
    packages = json.loads(manifest.read_text())["packages"] if manifest.exists() else {}
    source_layers = (
        ("x", root / "x"),
        ("core", root / "core"),
        ("std", root / "std"),
        ("rt", root / "runtime"),
        ("rt", root / "rt"),
    )
    for layer, base in source_layers:
        for path in keel_files(base):
            facts = source_facts(read_text(path))
            # Query recipes are standalone programs that exercise public APIs.
            recipe = path.parent == root / "std/recipes" and facts.is_main
            for record in facts.imports:
                name, line = record.name, record.line
                reason = None
                package = ".".join(name.split(".")[:2])
                if packages and package.startswith(("std.", "x.")) and package not in packages:
                    reason = "unclassified package"
                elif layer == "std" and not recipe and in_namespace(name, "x"):
                    reason = "standard library imports extension"
                elif layer == "std" and in_namespace(name, "rt"):
                    reason = "imports rt namespace"
                elif layer == "core" and not in_namespace(name, "core"):
                    reason = "shared core imports outside core namespace"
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
    root = root.resolve()
    modules, graph, facts = stage1_graph(root)
    facades = detect_facades(graph, facts)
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
