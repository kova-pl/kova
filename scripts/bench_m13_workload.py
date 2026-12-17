"""Deterministic M12 workloads for Kova, Cargo path dependencies and Rust modules."""

from __future__ import annotations

from pathlib import Path


MANIFEST = """Mod {
    name: "bench_monorepo",
    version: "0.1.0",
    kova: "0.2.0",
    paths: ["src", "mod.kova"],
    capabilities: [],
}
"""
CASES = {"A": 0, "B": 1, "C": 32}


def expected_output(case: str) -> int:
    if case == "A":
        return 4 * (3 + sum(range(50)))
    x = 0
    for _ in range(12):
        for delta in range(32):
            for i in range(12):
                x = (x * 17 + delta) % 1000003 + i
        x += 3
    return x


def kova_library(j: int, types: int) -> str:
    source = f"package bench.pkg{j}\n"
    bias = f"fn bias{j}() -> i64 {{ return 3 }}\n"
    if not types:
        return (
            source + bias
            + "".join(f"fn f{j}_{i}(x: i64) -> i64 {{ return x + {i} }}\n" for i in range(50))
            + f"pub fn run{j}(v: i64) -> i64 {{\n    let mut x = v + bias{j}()\n"
            + "".join(f"    x = f{j}_{i}(x)\n" for i in range(50))
            + "    return x\n}\n"
        )
    source += f"""trait Step{j} {{ fn step(self, x: i64) -> i64 }}
fn fold{j}[T: Step{j}](op: T, start: i64) -> i64 {{
    let mut x = start
    for i in 0..12 {{ x = op.step(x) + i }}
    return x
}}
""" + bias
    # Cases B and C declare identical types and execute identical calls.
    # Only the number of distinct type arguments changes.
    for i in range(32):
        name = f"Op{j}N{i}"
        source += (
            f"struct {name} {{ delta: i64 }}\n"
            f"impl Step{j} for {name} {{ fn step(self, x: i64) -> i64 "
            "{ return (x * 17 + self.delta) % 1000003 } }\n"
        )
    source += f"pub fn run{j}(v: i64) -> i64 {{\n let mut x = v\n"
    for i in range(32):
        name = f"Op{j}N{i % types}"
        source += f" x = fold{j}[{name}]({name} {{ delta: {i} }}, x)\n"
    return source + f" return x + bias{j}()\n}}\n"


def rust_library(types: int) -> str:
    if not types:
        return (
            "fn bias() -> i64 { return 3 }\n"
            + "".join(f"fn f{i}(x:i64)->i64 {{ return x + {i} }}\n" for i in range(50))
            + "pub fn run(v:i64)->i64 {\n let mut x=v+bias();\n"
            + "".join(f"x=f{i}(x);\n" for i in range(50))
            + " x\n}\n"
        )
    source = """#![allow(dead_code)]
trait Step { fn step(&self, x:i64)->i64; }
fn fold<T:Step>(op:T,mut x:i64)->i64 {
 for i in 0..12 {x=op.step(x)+i;}
 x
}
fn bias()->i64 { return 3 }
"""
    for i in range(32):
        source += (
            f"struct Op{i} {{delta:i64}}\nimpl Step for Op{i} "
            "{fn step(&self,x:i64)->i64 { (x*17+self.delta)%1000003 } }\n"
        )
    source += "pub fn run(mut x:i64)->i64 {\n"
    for i in range(32):
        source += f"x=fold(Op{i % types}{{delta:{i}}},x);\n"
    return source + "x+bias()\n}\n"


def cargo_package(name: str) -> str:
    return f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2021"\n'


def generate(workspace: Path, case: str, layout: str) -> Path:
    """Return the last package's source, whose private bias changes the answer by two."""
    types = CASES[case]
    names = [f"pkg{i}" for i in range(12 if types else 4)]
    src = workspace / "src"
    src.mkdir()
    if layout == "kova":
        (workspace / "mod.kova").write_text(MANIFEST)
        for j, name in enumerate(names):
            leaf = src / name / (name + ".kova")
            leaf.parent.mkdir()
            leaf.write_text(kova_library(j, types))
        main = (
            "package bench.main\n"
            + "".join(f"import {name}\n" for name in names)
            + "@io\npub fn main() -> i64 {\n    let mut acc: i64 = 0\n"
            + "".join(f"    acc = run{j}(acc)\n" for j in range(len(names)))
            + '    println(f"{acc}")\n    return 0\n}\n'
        )
        (src / "main.kova").write_text(main)
    elif layout in ("rust", "mod"):
        cargo = cargo_package("app")
        imports = ""
        if layout == "rust":
            cargo += "[dependencies]\n"
        for name in names:
            leaf = workspace / name / "src/lib.rs"
            leaf.parent.mkdir(parents=True)
            leaf.write_text(rust_library(types))
            if layout == "mod":
                imports += f'#[path="../{name}/src/lib.rs"] mod {name};\n'
            else:
                (workspace / name / "Cargo.toml").write_text(cargo_package(name))
                cargo += f'{name}={{path="{name}"}}\n'
        (workspace / "Cargo.toml").write_text(cargo)
        main = (
            imports + "fn main(){\nlet mut acc:i64=0;\n"
            + "".join(f"acc = {name}::run(acc);\n" for name in names)
            + 'println!("{acc}");\n}\n'
        )
        (src / "main.rs").write_text(main)
    else:
        raise ValueError(layout)
    return leaf


def private_edit(leaf: Path) -> None:
    original = leaf.read_text()
    if original.count("return 3 }") != 1:
        raise ValueError(f"missing or ambiguous private edit in {leaf}")
    leaf.write_text(original.replace("return 3 }", "return 5 }"))
