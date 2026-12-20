"""Audit the compiler's source imports against the M1 analysis boundary.

Paths are relative to compiler/. Keep the graph file-based even when several
files declare the same package. Kova resolves explicit imports file by file.
"""
import argparse
from collections import deque
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys

COMPILER = Path(__file__).resolve().parents[2] / "compiler"

# Start at analysis implementations and contracts, including detached PIR
# verification. Frontend and backend adapters are consumers. A helper need
# not be classified here for a dependency through it to count.
ANALYSIS = {
    "hir", "hir_cfg", "hir_frontend", "hir_modal", "hir_contracts", "hir_kir",
    "move_flow", "sema_lock_guard", "static_affine_disjoint", "pattern_coverage",
    "diag_perf_serial", "annotation_effects", "dyn_traits", "generics",
    "native_cleanup", "native_evidence", "kir_verify", "kpir_reads",
    "v2_verify", "v2_formal", "v2_optimize",
}
ANALYSIS_PREFIXES = (
    "analysis/", "hir_facts/", "cpa_", "fv_", "fv3_", "pir/pir_", "pir/kpir_",
    "capabilities/", "lifetime/", "effects/",
)
OUTER_PREFIXES = (
    "driver/", "driver_", "cli/", "cli_", "host/", "host_", "kova_s1", "v2_driver",
    "backend/", "backend_", "llvm_", "direct_", "v2_llvm", "v2_direct", "lld_",
)


@dataclass(frozen=True)
class Edge:
    source: str
    line: int
    target: str


def header_tokens(text):
    """Tokenize the package/import prefix only, excluding nested comments."""
    position = 0
    depth = 0
    while position < len(text):
        if depth:
            marker = BLOCK.search(text, position)
            if not marker:
                raise ValueError("unterminated block comment")
            depth += 1 if marker[0] == "/*" else -1
            position = marker.end()
            continue
        token = HEADER.match(text, position)
        if not token:
            break  # first declaration
        position = token.end()
        if token[0] == "/*":
            depth += 1
        elif token.lastgroup == "identifier":
            yield token[0], text.count("\n", 0, token.start()) + 1
        elif token[0] in (".", "{", "}", ",", ";"):
            yield token[0], 0
    if depth:
        raise ValueError("unterminated block comment")


BLOCK = re.compile(r"/\*|\*/")
HEADER = re.compile(r"\s+|//[^\n]*|/\*|[.{},;]|(?P<identifier>\w+)")


def imports(text):
    tokens = iter(header_tokens(text))
    token, line = next(tokens, ("", 0))
    while token in ("package", "import", ";"):
        if token == ";":
            token, line = next(tokens, ("", 0))
            continue
        kind = token
        name, _ = next(tokens, ("", 0))
        if not name.isidentifier():
            raise ValueError(f"line {line}: expected module name")
        token, next_line = next(tokens, ("", 0))
        while token == ".":
            part, _ = next(tokens, ("", 0))
            if part == "{":
                if not any(item == "}" for item, _ in tokens):
                    raise ValueError(f"line {line}: unterminated import list")
                token, next_line = next(tokens, ("", 0))
                break
            if not part.isidentifier():
                raise ValueError(f"line {line}: invalid import path")
            name += "." + part
            token, next_line = next(tokens, ("", 0))
        if token == "as":
            next(tokens, None)
            token, next_line = next(tokens, ("", 0))
        if kind == "import":
            yield line, name
        line = next_line


def resolve(source, name, modules, line):
    # Mirror loader.kova's logical Stage-1 and relative source lookup order.
    # Bundled packages are external to this compiler-source check.
    if name.startswith(("std.", "rt.", "x.")):
        return None
    path = name.replace(".", "/")
    if path.startswith("stage1/") and path[7:] in modules:
        return path[7:]
    directory = source.rpartition("/")[0]
    leaf = path.rpartition("/")[2]
    local = f"{directory}/{path}" if directory else path
    for candidate in (local, path, leaf, f"{local}/{leaf}", f"{path}/{leaf}"):
        if candidate in modules:
            return candidate
    if name.startswith("core."):
        return None
    raise ValueError(f"line {line}: unresolved compiler import {name}")


def graph(root):
    files = {p.relative_to(root).with_suffix("").as_posix(): p
             for p in sorted(root.rglob("*.kova"))}
    if not files:
        raise ValueError(f"no Kova modules under {root}")
    outgoing = {source: [] for source in files}
    for source, path in files.items():
        try:
            for line, name in imports(path.read_text(encoding="utf-8-sig")):
                target = resolve(source, name, files, line)
                if target is not None:
                    outgoing[source].append(Edge(source, line, target))
        except ValueError as exc:
            raise ValueError(f"{source}.kova: {exc}") from exc
    return outgoing


def violations(outgoing):
    # Multi-source BFS. Emit a shortest witness for every distinct first
    # crossing, without flooding the report with all routes into a cycle.
    roots = sorted(m for m in outgoing if m in ANALYSIS or m.startswith(ANALYSIS_PREFIXES))
    if not roots:
        raise ValueError("no compiler analysis modules found")
    queue = deque(roots)
    witnesses = {r: [] for r in roots}
    while queue:
        module = queue.popleft()
        for edge in outgoing[module]:
            if edge.target in {"driver", "backend", "host", "cli"} or edge.target.startswith(OUTER_PREFIXES):
                yield witnesses[module] + [edge]
            elif edge.target not in witnesses:
                witnesses[edge.target] = witnesses[module] + [edge]
                queue.append(edge.target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, default=COMPILER)
    parser.add_argument("--json", action="store_true", help="emit full graph and violations")
    args = parser.parse_args()
    try:
        outgoing = graph(args.compiler)
        failures = list(violations(outgoing))
    except ValueError as exc:
        sys.exit(str(exc))
    if args.json:
        print(json.dumps({"modules": list(outgoing),
                          "edges": [asdict(e) for edges in outgoing.values() for e in edges],
                          "violations": [[asdict(e) for e in path] for path in failures]}))
    else:
        for path in failures:
            nodes = [f"{e.source}.kova:{e.line}" for e in path]
            print("Forbidden analysis dependency", " -> ".join(nodes + [path[-1].target + ".kova"]))
        print(f"{len(outgoing)} modules, {sum(map(len, outgoing.values()))} local imports, "
              f"{len(failures)} forbidden imports")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
