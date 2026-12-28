"""Shared RFC 0032 identity cases for 190, 246 and 302."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


FIX = Path(__file__).parent / "fixtures" / "kov2024"
EXPECTED = json.loads((FIX / "expected.json").read_text())


def stage(work, *groups):
    for group in groups:
        for source in (FIX / group).glob("*.kova"):
            shutil.copy(source, work / source.name)


def cli(work, *args, ok=True):
    result = subprocess.run([os.environ["KOVA_BIN"], *args], cwd=work,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode >= 0 and (result.returncode == 0) == ok, result
    return result.stdout + ("" if ok else result.stderr)


def test_same_package_multiple_files(tmp_path):
    stage(tmp_path, "origin_a", "same_package")
    cli(tmp_path, "check", "helper.kova")


@pytest.mark.parametrize("reverse", [False, True])
def test_order_and_aliases(tmp_path, reverse):
    stage(tmp_path, "origin_a")
    imports = ["import identity as first", "import identity as second"]
    (tmp_path / "main.kova").write_text(
        "package app\n" + "\n".join(imports[::-1] if reverse else imports)
        + "\nfn main() -> i64 {\n    let v: first.Token = second.make()\n"
        "    let w: second.Token = v\n    return first.read(w) - second.read(v)\n}\n")
    cli(tmp_path, "check", "main.kova")


def assert_origin(work):
    record = json.loads(cli(work, "query", EXPECTED["symbol"], "--file", "main.kova", "--json"))
    assert record["reexport_of"] == record["canonical_symbol"] == EXPECTED["canonical_symbol"]
    assert record["defining_package"] == "identity"
    assert record["definition"]["col"] > 0
    assert EXPECTED["definition"].items() <= record["definition"].items()
    direct = json.loads(cli(work, "query", "identity.Token", "--file", "main.kova", "--json"))
    assert record["defining_package_id"] == direct["defining_package_id"]
    return record["defining_package_id"]


def test_query_and_diagnostic_origin(tmp_path):
    stage(tmp_path, "origin_a", "forward_b", "consumer_c")
    assert assert_origin(tmp_path)


def test_reexport_visibility(tmp_path):
    stage(tmp_path, "origin_a", "forward_b", "consumer_c")
    cli(tmp_path, "check", "main.kova")
    for name, expression in [("main", "forward.issue()"), ("forward", "identity.make()")]:
        src = tmp_path / f"{name}.kova"
        original = src.read_text()
        src.write_text(original + f"fn breach() -> i64 {{ return {expression}.secret }}\n")
        err = cli(tmp_path, "check", "--format=json", src.name, ok=False)
        assert "private" in err and "identity.kova:3" in err
        src.write_text(original)


@pytest.mark.parametrize("declaration", [
    "pub type Leak = Hidden",
    "pub struct Leak { pub field: Option[Hidden] }",
    "pub enum Leak { Item(Hidden) }",
    "pub fn leak(t: (Hidden, i64)) -> i64 { return 0 }",
    "pub fn leak(t: fn(Hidden) -> i64) -> i64 { return 0 }",
    "pub fn leak() -> Hidden { return Hidden {} }",
])
def test_private_representation(tmp_path, declaration):
    source = tmp_path / "library.kova"
    opaque = "package library\nstruct Hidden {}\npub struct Opaque { hidden: Hidden }\n"
    source.write_text(opaque)
    cli(tmp_path, "check", source.name)
    source.write_text(opaque + declaration + "\n")
    assert "E0986" in cli(tmp_path, "check", source.name, ok=False)


@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_origins(tmp_path, reverse):
    for name, group in [("left", "origin_a"), ("right", EXPECTED["distinct_origin"])]:
        (tmp_path / name).mkdir()
        stage(tmp_path / name, group)
    imports = ["import left.identity as a", "import right.identity as b"]
    header = "package app\n" + "\n".join(imports[::-1] if reverse else imports)
    src = tmp_path / "main.kova"
    for expr, ok in [("a.read(a.make()) + b.read(b.make())", True),
                     ("a.read(b.make())", False), ("b.read(a.make())", False),
                     ("read(a.make())", False)]:
        src.write_text(header + f"\nfn main() -> i64 {{ return {expr} }}\n")
        cli(tmp_path, "check", "--format=json", src.name, ok=ok)


@pytest.mark.parametrize("selection", ["labs", "labs.sibling", "labs.preview"])
def test_exact_experimental_opt_in(tmp_path, selection):
    (tmp_path / "labs").mkdir()
    stage(tmp_path / "labs", "experimental")
    (tmp_path / "mod.kova").write_text(
        f'Mod {{ name: "app", version: "0.1.0", allow_experimental: ["{selection}"] }}\n')
    src = tmp_path / "main.kova"
    header = '@allow(experimental, reason: "migration")\npackage app\nimport labs.preview as p\n'
    src.write_text(header + "fn main() -> i64 { return 0 }\n")
    cli(tmp_path, "check", src.name)
    src.write_text(header + "fn main() -> i64 { return p.sample() }\n")
    exact = selection == EXPECTED["experimental"]
    result = cli(tmp_path, "check", src.name, ok=exact)
    if not exact:
        assert "E0987" in result and "labs.preview" in result


def test_untrusted_origin(tmp_path, monkeypatch):
    root = tmp_path / "sdk"
    (root / "std").mkdir(parents=True)
    monkeypatch.setenv("KOVA_SOURCE_ROOT", str(root))
    monkeypatch.setenv("KOVA_INSTALLED_ROOT", str(root))
    monkeypatch.setenv("KOVA_STD_DIR", str(root / "std"))
    src = root / "std" / "contracts.kova"
    src.write_text("package std.contracts\npub fn forall_range() -> i64 { return 1 }\n")
    assert "E0925" in cli(tmp_path, "check", str(src), ok=False)
