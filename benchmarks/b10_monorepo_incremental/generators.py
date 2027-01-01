"""Generate equivalent Keel, Go and Rust workspaces and their checksum oracle.

The DAG and Keel package template come from scripts/bench_incremental_monorepo.py.
They are kept here so the benchmark suite can run independently of that script.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MIX_COUNT = 24
GO_MODULE = "example.com/bench-monorepo"

KEEL_MANIFEST = """Mod {
    name: "bench_monorepo",
    version: "0.1.0",
    kova: "0.2.0",
    paths: ["src", "mod.kova"],
    capabilities: [],
}
"""

def package_name(index: int) -> str:
    return f"pkg{index:02d}"


def dependencies(index: int) -> list[int]:
    if index == 0:
        return []
    deps = [(index - 1) // 2]
    if index % 5 == 0 and index > 2:
        deps.append(index - 2)
    if index % 7 == 0 and index > 3:
        deps.append(index - 3)
    return sorted(set(deps))


def package_graph(count: int) -> tuple[list[int], ...]:
    return tuple(dependencies(index) for index in range(count))


def leaf_packages(graph: tuple[list[int], ...]) -> list[int]:
    imported = {dep for deps in graph for dep in deps}
    return [index for index in range(len(graph)) if index not in imported]


def keel_package(index: int, deps: list[int]) -> str:
    n = f"p{index:02d}"
    pkg = package_name(index)
    parent = deps[0] if deps else None
    inherited_field = [f"    pub parent: S{parent:02d}Pair,"] if parent is not None else []
    inherited_value = (
        f"parent: p{parent:02d}_pair(a + {index + 3}, b + {index * 2 + 7}), "
        if parent is not None
        else ""
    )
    pair_root_body = (
        f"    return (pair.left * 7 + pair.right * 19) + p{parent:02d}_pair_root(pair.parent)"
        if parent is not None
        else "    return pair.left * 13 + pair.right * 29"
    )
    lines: list[str] = [
        f"// Package {index}: layered/diamond imports, structs, enums, closures.",
        f"package bench.{pkg}",
        "",
    ]
    for dep in deps:
        lines.append(f"import {package_name(dep)}")
    if deps:
        lines.append("")
    lines += [
        f"pub struct S{index:02d}State {{",
        "    pub total: i64,",
        "    pub count: i64,",
        "}",
        "",
        f"pub struct S{index:02d}Pair {{",
        *inherited_field,
        "    pub left: i64,",
        "    pub right: i64,",
        "}",
        "",
        f"pub enum E{index:02d}Kind {{",
        "    Zero,",
        "    Positive,",
        "    Negative,",
        "}",
        "",
        f"const P{index:02d}_COMPTIME: i64 = comptime 3 * 7;",
        "",
        f"fn {n}_secret_bias() -> i64 {{",
        "    return 3",
        "}",
        "",
        f"pub fn {n}_make(total: i64) -> S{index:02d}State {{",
        f"    return S{index:02d}State {{ total: total, count: 1 }}",
        "}",
        "",
        f"pub fn {n}_add(state: S{index:02d}State, value: i64) -> S{index:02d}State {{",
        f"    return S{index:02d}State {{ total: state.total + value, count: state.count + 1 }}",
        "}",
        "",
        f"pub fn {n}_pair(a: i64, b: i64) -> S{index:02d}Pair {{",
        f"    return S{index:02d}Pair {{ {inherited_value}left: a, right: b }}",
        "}",
        "",
        f"pub fn {n}_pair_root(pair: S{index:02d}Pair) -> i64 {{",
        pair_root_body,
        "}",
        "",
        f"pub fn {n}_classify(value: i64) -> bool {{",
        f"    let mut kind: E{index:02d}Kind = E{index:02d}Kind.Zero",
        "    if value > 0 {",
        f"        kind = E{index:02d}Kind.Positive",
        "    } else if value < 0 {",
        f"        kind = E{index:02d}Kind.Negative",
        "    }",
        "    let ok = match kind {",
        f"        E{index:02d}Kind.Negative => false,",
        "        _ => true,",
        "    }",
        "    return ok",
        "}",
        "",
        f"pub fn {n}_closure(seed: i64) -> i64 {{",
        "    let scale = |x: i64| -> i64 { return x * 3 }",
        "    let bump = |x: i64| -> i64 { return x + 7 }",
        "    return bump(scale(seed))",
        "}",
        "",
        f"pub fn {n}_literal(seed: i64) -> i64 {{",
        '    let marker = "$tmp.0 \\"$closure.0\\" \\\\ $trap.0"',
        "    println(marker)",
        "    let scale = |x: i64| -> i64 { return x * 3 }",
        "    return scale(seed)",
        "}",
        "",
        f"pub fn {n}_loop(limit: i64) -> i64 {{",
        "    let mut acc: i64 = 0",
        "    let mut i: i64 = 0",
        "    while i < limit {",
        "        acc += i * 2",
        "        if acc > 100000 { acc = acc % 100000 }",
        "        i += 1",
        "    }",
        "    return acc",
        "}",
        "",
        f"pub fn {n}_value(seed: i64) -> i64 {{",
        "    let mut acc: i64 = seed",
    ]

    for step in range(MIX_COUNT):
        lines.append(
            f"    acc = {n}_mix_{step:02d}(acc, {step + 1})",
        )
    for dep in deps:
        d = f"p{dep:02d}"
        lines += [
            f"    acc += {d}_value(acc + {dep + 1})",
            f"    acc = {d}_mix_00(acc, {index + 1})",
        ]
    lines += [
        f"    acc += {n}_secret_bias()",
        "    return acc",
        "}",
        "",
    ]

    for step in range(MIX_COUNT):
        lines += [
            f"pub fn {n}_mix_{step:02d}(value: i64, salt: i64) -> i64 {{",
            "    let mut acc: i64 = value + salt",
            f"    acc += {step * 7 + 3}",
            "    acc *= 2",
            f"    if acc > {1000 + step * 37} {{ acc = acc % {1000 + step * 37} }}",
            "    if acc < 0 { acc = -acc }",
            "    return acc",
            "}",
            "",
        ]

    return "\n".join(lines)



def go_package(index: int, deps: list[int]) -> str:
    pkg = package_name(index)
    imports = "".join(f'import "{GO_MODULE}/{package_name(dep)}"\n' for dep in deps)
    parent = package_name(deps[0]) if deps else None
    inherited_field = f"    Parent {parent}.Pair\n" if parent else ""
    inherited_value = (
        f"Parent: {parent}.MakePair(a + {index + 3}, b + {index * 2 + 7}), "
        if parent
        else ""
    )
    pair_root_body = (
        f"    return (pair.Left * 7 + pair.Right * 19) + {parent}.PairRoot(pair.Parent)"
        if parent
        else "    return pair.Left * 13 + pair.Right * 29"
    )
    lines = [
        f"// Package {index}: layered/diamond imports, structs, enums, closures.",
        f"package {pkg}",
        "",
        imports.rstrip("\n") + "\n" if imports else "",
        f'''type State struct {{
    Total int64
    Count int64
}}

type Pair struct {{
{inherited_field}    Left int64
    Right int64
}}

type Kind int

const (
    Zero Kind = iota
    Positive
    Negative
)

const comptimeValue int64 = 3 * 7

func secretBias() int64 {{
    return 3
}}

func Make(total int64) State {{
    return State{{Total: total, Count: 1}}
}}

func Add(state State, value int64) State {{
    return State{{Total: state.Total + value, Count: state.Count + 1}}
}}

func MakePair(a int64, b int64) Pair {{
    return Pair{{{inherited_value}Left: a, Right: b}}
}}

func PairRoot(pair Pair) int64 {{
{pair_root_body}
}}

func Classify(value int64) bool {{
    kind := Zero
    if value > 0 {{
        kind = Positive
    }} else if value < 0 {{
        kind = Negative
    }}
    switch kind {{
    case Negative:
        return false
    default:
        return true
    }}
}}

func Closure(seed int64) int64 {{
    scale := func(x int64) int64 {{ return x * 3 }}
    bump := func(x int64) int64 {{ return x + 7 }}
    return bump(scale(seed))
}}

func Literal(seed int64) int64 {{
    marker := "$tmp.0 \\"$closure.0\\" \\\\ $trap.0"
    println(marker)
    scale := func(x int64) int64 {{ return x * 3 }}
    return scale(seed)
}}

func Loop(limit int64) int64 {{
    var acc int64
    var i int64
    for i < limit {{
        acc += i * 2
        if acc > 100000 {{ acc %= 100000 }}
        i++
    }}
    return acc
}}

func Value(seed int64) int64 {{
    acc := seed''',
    ]
    for step in range(MIX_COUNT):
        lines.append(f"    acc = Mix{step:02d}(acc, {step + 1})")
    for dep in deps:
        name = package_name(dep)
        lines.extend([
            f"    acc += {name}.Value(acc + {dep + 1})",
            f"    acc = {name}.Mix00(acc, {index + 1})",
        ])
    lines.extend(["    acc += secretBias()", "    return acc", "}", ""])
    for step in range(MIX_COUNT):
        limit = 1000 + step * 37
        lines.append(f'''func Mix{step:02d}(value int64, salt int64) int64 {{
    acc := value + salt
    acc += {step * 7 + 3}
    acc *= 2
    if acc > {limit} {{ acc %= {limit} }}
    if acc < 0 {{ acc = -acc }}
    return acc
}}
''')
    return "\n".join(lines)


def rust_package(index: int, deps: list[int]) -> str:
    parent = package_name(deps[0]) if deps else None
    inherited_field = f"    pub parent: {parent}::Pair,\n" if parent else ""
    inherited_value = (
        f"parent: {parent}::pair(a + {index + 3}, b + {index * 2 + 7}), "
        if parent
        else ""
    )
    pair_root_body = (
        f"    (pair.left * 7 + pair.right * 19) + {parent}::pair_root(pair.parent)"
        if parent
        else "    pair.left * 13 + pair.right * 29"
    )
    lines = [f'''// Package {index}: layered/diamond imports, structs, enums, closures.
pub struct State {{
    pub total: i64,
    pub count: i64,
}}

#[repr(C)]
pub struct Pair {{
{inherited_field}    pub left: i64,
    pub right: i64,
}}

pub enum Kind {{
    Zero,
    Positive,
    Negative,
}}

#[allow(dead_code)]
const COMPTIME_VALUE: i64 = 3 * 7;

fn secret_bias() -> i64 {{
    return 3;
}}

pub fn make(total: i64) -> State {{
    State {{ total, count: 1 }}
}}

pub fn add(state: State, value: i64) -> State {{
    State {{ total: state.total + value, count: state.count + 1 }}
}}

pub fn pair(a: i64, b: i64) -> Pair {{
    Pair {{ {inherited_value}left: a, right: b }}
}}

pub fn pair_root(pair: Pair) -> i64 {{
{pair_root_body}
}}

pub fn classify(value: i64) -> bool {{
    let mut kind = Kind::Zero;
    if value > 0 {{
        kind = Kind::Positive;
    }} else if value < 0 {{
        kind = Kind::Negative;
    }}
    match kind {{
        Kind::Negative => false,
        _ => true,
    }}
}}

pub fn closure(seed: i64) -> i64 {{
    let scale = |x: i64| x * 3;
    let bump = |x: i64| x + 7;
    bump(scale(seed))
}}

pub fn literal(seed: i64) -> i64 {{
    let marker = "$tmp.0 \\"$closure.0\\" \\\\ $trap.0";
    println!("{{marker}}");
    let scale = |x: i64| x * 3;
    scale(seed)
}}

pub fn loop_sum(limit: i64) -> i64 {{
    let mut acc: i64 = 0;
    let mut i: i64 = 0;
    while i < limit {{
        acc += i * 2;
        if acc > 100000 {{ acc %= 100000; }}
        i += 1;
    }}
    acc
}}

pub fn value(seed: i64) -> i64 {{
    let mut acc = seed;''']
    for step in range(MIX_COUNT):
        lines.append(f"    acc = mix_{step:02d}(acc, {step + 1});")
    for dep in deps:
        name = package_name(dep)
        lines.extend([
            f"    acc += {name}::value(acc + {dep + 1});",
            f"    acc = {name}::mix_00(acc, {index + 1});",
        ])
    lines.extend(["    acc += secret_bias();", "    acc", "}", ""])
    for step in range(MIX_COUNT):
        limit = 1000 + step * 37
        lines.append(f'''pub fn mix_{step:02d}(value: i64, salt: i64) -> i64 {{
    let mut acc = value + salt;
    acc += {step * 7 + 3};
    acc *= 2;
    if acc > {limit} {{ acc %= {limit}; }}
    if acc < 0 {{ acc = -acc; }}
    acc
}}
''')
    return "\n".join(lines)


def keel_main(leaves: list[int]) -> str:
    lines = ["package bench.main", ""]
    lines.extend(f"import {package_name(index)}" for index in leaves)
    lines.extend(["", "pub fn main() -> i64 {", "    let mut acc: i64 = 0"])
    for index in leaves:
        n = f"p{index:02d}"
        state = f"state{index:02d}"
        lines.extend([
            f"    let {state} = {n}_add({n}_make(acc), {index + 1})",
            f"    let pair{index:02d} = {n}_pair({index + 1}, {(index + 1) * 2 + 5})",
            f"    acc = {state}.total + {n}_value(acc) + {n}_closure({index + 2}) + {n}_pair_root(pair{index:02d})",
        ])
    lines.extend(['    println(f"{acc}")', "    return 0", "}", ""])
    return "\n".join(lines)


def go_main(leaves: list[int]) -> str:
    lines = ["package main", "", 'import "fmt"']
    lines.extend(f'import "{GO_MODULE}/{package_name(index)}"' for index in leaves)
    lines.extend(["", "func main() {", "    var acc int64"])
    for index in leaves:
        name = package_name(index)
        state = f"state{index:02d}"
        lines.extend([
            f"    {state} := {name}.Add({name}.Make(acc), {index + 1})",
            f"    pair{index:02d} := {name}.MakePair({index + 1}, {(index + 1) * 2 + 5})",
            f"    acc = {state}.Total + {name}.Value(acc) + {name}.Closure({index + 2}) + {name}.PairRoot(pair{index:02d})",
        ])
    lines.extend(["    fmt.Println(acc)", "}", ""])
    return "\n".join(lines)


def rust_main(leaves: list[int]) -> str:
    lines = ["fn main() {", "    let mut acc: i64 = 0;"]
    for index in leaves:
        name = package_name(index)
        state = f"state{index:02d}"
        lines.extend([
            f"    let {state} = {name}::add({name}::make(acc), {index + 1});",
            f"    let pair{index:02d} = {name}::pair({index + 1}, {(index + 1) * 2 + 5});",
            f"    acc = {state}.total + {name}::value(acc) + {name}::closure({index + 2}) + {name}::pair_root(pair{index:02d});",
        ])
    lines.extend(['    println!("{acc}");', "}", ""])
    return "\n".join(lines)


@dataclass(frozen=True)
class Workspace:
    language: str
    root: Path
    package_files: tuple[Path, ...]
    package_lines: int


def write_source(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def cargo_package(name: str, deps: list[int]) -> str:
    lines = [
        "[package]",
        f'name = "{name}"',
        'version = "0.1.0"',
        'edition = "2021"',
        "",
        "[dependencies]",
    ]
    for index in deps:
        dep = package_name(index)
        lines.append(f'{dep} = {{ path = "../{dep}" }}')
    return "\n".join([*lines, ""])


def write_workspace(language: str, root: Path, graph: tuple[list[int], ...]) -> Workspace:
    leaves = leaf_packages(graph)
    if language == "keel":
        write_source(root / "mod.kova", KEEL_MANIFEST)
        write_source(root / "src/main.kova", keel_main(leaves))
        generate_package = keel_package
    elif language == "go":
        write_source(root / "go.mod", f"module {GO_MODULE}\n\ngo 1.20\n")
        write_source(root / "cmd/app/main.go", go_main(leaves))
        generate_package = go_package
    elif language == "rust":
        members = ["app", *(package_name(index) for index in range(len(graph)))]
        members_toml = ",\n".join(f'    "{name}"' for name in members)
        write_source(
            root / "Cargo.toml",
            f'[workspace]\nresolver = "2"\nmembers = [\n{members_toml}\n]\n',
        )
        write_source(root / "app/Cargo.toml", cargo_package("app", leaves))
        write_source(root / "app/src/main.rs", rust_main(leaves))
        generate_package = rust_package
    else:
        raise ValueError(f"unknown language {language!r}")

    paths = []
    package_lines = 0
    for index, deps in enumerate(graph):
        name = package_name(index)
        if language == "keel":
            path = root / "src" / name / f"{name}.kova"
        elif language == "go":
            path = root / name / f"{name}.go"
        else:
            write_source(root / name / "Cargo.toml", cargo_package(name, deps))
            path = root / name / "src/lib.rs"
        source = generate_package(index, deps)
        write_source(path, source)
        paths.append(path)
        package_lines += source.count("\n")
    return Workspace(language, root, tuple(paths), package_lines)


def replace_once(path: Path, old: str, new: str) -> None:
    source = path.read_text(encoding="utf-8")
    if source.count(old) != 1:
        raise ValueError(f"expected one edit marker in {path}: {old!r}")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def edit_leaf_body(workspace: Workspace, leaf: int) -> None:
    path = workspace.package_files[leaf]
    old = "    return 3;\n" if workspace.language == "rust" else "    return 3\n"
    replace_once(path, old, old.replace("3", "5"))


def edit_root_interface(workspace: Workspace) -> None:
    path = workspace.package_files[0]
    if workspace.language == "keel":
        replace_once(path, "    pub left: i64,\n    pub right: i64,\n",
                     "    pub left: i64,\n    pub extra: i64,\n    pub right: i64,\n")
        replace_once(path, "return S00Pair { left: a, right: b }",
                     "return S00Pair { left: a, extra: a * 3 + b * 5 + 11, right: b }")
        replace_once(path, "    return pair.left * 13 + pair.right * 29\n",
                     "    return pair.left * 13 + pair.right * 29 + pair.extra * 43\n")
    elif workspace.language == "go":
        replace_once(path, "    Left int64\n    Right int64\n",
                     "    Left int64\n    Extra int64\n    Right int64\n")
        replace_once(path, "return Pair{Left: a, Right: b}",
                     "return Pair{Left: a, Extra: a * 3 + b * 5 + 11, Right: b}")
        replace_once(path, "    return pair.Left * 13 + pair.Right * 29\n",
                     "    return pair.Left * 13 + pair.Right * 29 + pair.Extra * 43\n")
    else:
        replace_once(path, "    pub left: i64,\n    pub right: i64,\n",
                     "    pub left: i64,\n    pub extra: i64,\n    pub right: i64,\n")
        replace_once(path, "Pair { left: a, right: b }",
                     "Pair { left: a, extra: a * 3 + b * 5 + 11, right: b }")
        replace_once(path, "    pair.left * 13 + pair.right * 29\n",
                     "    pair.left * 13 + pair.right * 29 + pair.extra * 43\n")


def expected_checksum(
    graph: tuple[list[int], ...],
    *,
    edited_leaf: int | None = None,
    edited_root: bool = False,
) -> int:
    def mix(value: int, salt: int, step: int) -> int:
        value = (value + salt + step * 7 + 3) * 2
        limit = 1000 + step * 37
        return value % limit if value > limit else abs(value)

    def package_value(index: int, seed: int) -> int:
        acc = seed
        for step in range(MIX_COUNT):
            acc = mix(acc, step + 1, step)
        for dep in graph[index]:
            acc += package_value(dep, acc + dep + 1)
            acc = mix(acc, index + 1, 0)
        return acc + (5 if index == edited_leaf else 3)

    def pair_root_value(index: int, a: int, b: int) -> int:
        if index == 0:
            extra = (a * 3 + b * 5 + 11) if edited_root else 0
            return a * 13 + b * 29 + extra * 43
        parent = graph[index][0]
        return (a * 7 + b * 19) + pair_root_value(
            parent, a + index + 3, b + index * 2 + 7
        )

    acc = 0
    for index in leaf_packages(graph):
        root_val = pair_root_value(index, index + 1, (index + 1) * 2 + 5)
        acc += index + 1 + package_value(index, acc) + 3 * (index + 2) + 7 + root_val
    return acc


def verify_checksum(stdout: str, expected: int, label: str) -> int:
    if stdout != f"{expected}\n":
        raise ValueError(f"{label}: expected checksum {expected}, got {stdout[:300]!r}")
    return expected
