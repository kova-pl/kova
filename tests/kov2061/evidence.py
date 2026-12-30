"""Replay KOV-2061 against the live semantic query, native lint and CBPIR."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tests/cli"))
from test_r35_wrapping_builtin import _parse_cbpir

MIXED = (HERE / "mixed.kova").read_text(encoding="utf-8")
DERIVED = MIXED.split("impl PartialEq")[0].replace("@derive(Hash", "@derive(PartialEq, Eq, PartialOrd, Hash") + """
fn main() {
    let a = User { id: 1, label: 2 }
    let b = User { id: 1, label: 3 }
    assert(a != b)
    let hasher = XxHash3Builder.new()
    assert(hasher.hash_one[User](a) != hasher.hash_one[User](b))
    assert(a.cmp(b) == Ordering.Less)
}
"""
GENERIC = """package main
import std.cmp.{PartialEq}
import std.derive.{derive_eq}
@derive(PartialEq, Hash)
pub struct User[T] { pub id: T, pub label: i64 }
fn main() {
    let a = User[TYPE] { id: 1, label: 2 }
    let b = User[TYPE] { id: builtin.lossy_to[TYPE](4294967297), label: 2 }
    if a == b { println("equal") } else { println("different") }
}
"""


def exercise(exe, root, mode):
    source = root / "main.kova"
    (root / "mod.kova").write_text('Mod { name: "compare" }\n', encoding="utf-8", newline="\n")
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
               KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
               KOVA_CACHE_DIR=str(root / "cache"), KEEL_FRONTEND_CACHE="1",
               KEEL_CGU_CACHE="1", KOVA_NO_CACHE="0", KEEL_NO_CACHE="0")

    def invoke(*args, error=None):
        proc = subprocess.run([exe, *args], cwd=root, env=env, capture_output=True,
                              text=True, encoding="utf-8", timeout=120)
        log = proc.stdout + proc.stderr
        assert proc.returncode == (1 if error else 0), (args, log[:3000])
        if error:
            assert error in log, log
        return proc.stdout

    def query():
        args = ("query", "User", "--file", source, "--semantic")
        data = json.loads(invoke(*args, "--json"))
        rows = data["comparisons"]
        assert rows == data["results"][0]["comparisons"]
        assert rows == json.loads(invoke(*args).split("  comparisons: ")[1].splitlines()[0])
        for row in rows:
            assert Path(row["file"]).resolve() == source.resolve()
            assert row["tok_end"] > row["tok_start"]
            line = source.read_text(encoding="utf-8").splitlines()[row["line"] - 1]
            if row["origin"] == "manual":
                assert row["col"] == 1 and line.startswith("impl " + row["trait"])
                assert row["fields"] == row["field_basis"] == row["cost"] == "unknown"
                assert row["evidence_status"] == "impl_only"
            else:
                assert line.startswith("@derive") and row["origin"] == "derived"
                assert line[row["col"] - 1:].startswith(row["trait"]), row
                assert row["fields"] == ["id", "label"] and row["field_basis"] == "all_fields"
                assert row["cost"] != "unknown" and row["evidence_status"] == "structural_recipe"
        assert len(rows) == len({row["trait"] for row in rows})
        return {row["trait"]: row for row in rows}

    def lint(*options):
        report = json.loads(invoke("lint", source, "--format=json", *options))
        assert not report["errors"], report
        return [w for w in report["warnings"] if w["code"] == "W1214"]

    def dispatch():
        invoke("check", source, "--emit-cbpir=ops.pir", "--opt=0")
        ir = _parse_cbpir((root / "ops.pir").read_bytes())
        funcs = ir["funcs"]
        calls = [ir["function_names"][i["op2"]] for i in funcs["main"]["insts"] if i["opcode"] == 26]
        selected = [c for c in calls if c in ("User.eq", "User.partial_cmp")]
        assert selected == ["User.eq"] * 2 + ["User.partial_cmp"] * 4, calls
        trace = invoke("run", source, "--opt=0")
        assert trace.split() == ["eq"] * 2 + ["partial_cmp"] * 4, trace
        return selected, trace

    for declaration, trait in (("", "missing.PartialEq"), ("trait PartialEq {}", "PartialEq")):
        source.write_text(f"""package main
import std.derive.{{Ord}}
{declaration}
@derive(Hash, Ord)
pub struct User {{ pub id: i64, pub label: i64 }}
impl {trait} for User {{}}
fn main() {{}}
""", encoding="utf-8", newline="\n")
        if mode == "query":
            rows = query()
            assert {"Hash", "Ord"} <= set(rows) and "PartialEq" not in rows
        else:
            assert not lint()

    source.write_text(MIXED, encoding="utf-8", newline="\n")
    if mode == "lint":
        warnings = lint()
        assert len(warnings) == 2 and all(not w["denied"] for w in warnings), warnings
        for name in ("Hash", "Ord"):
            [item] = [w for w in warnings if "derived " + name in w["message"]]
            assert item["severity"] == "warning" and "manual PartialEq" in item["message"]
            assert item["offset"] == MIXED.index(name, MIXED.index("@derive"))
        before = dispatch()
        assert not lint("--preset=minimal")
        (root / "mod.kova").write_text(
            'Mod { name: "compare", lint: { allow: ["W1214"] } }\n', encoding="utf-8", newline="\n")
        assert not lint()
        assert dispatch() == before
        (root / "mod.kova").write_text('Mod { name: "compare" }\n', encoding="utf-8", newline="\n")
        assert len(lint()) == 2
        source.write_text(DERIVED, encoding="utf-8", newline="\n")
        assert not lint()
        invoke("run", source, "--opt=0")
        source.write_text(MIXED.replace("@derive(Hash", "@derive(PartialEq, Hash"), encoding="utf-8", newline="\n")
        invoke("check", source, error="E0721")

        # A cycle leaves the comparison collector without entry HIR.
        for pkg, dep in (("x", "y"), ("y", "x")):
            (root / pkg).mkdir()
            (root / pkg / f"{pkg}.kova").write_text(f"""package compare.{pkg}
import compare.{dep}.{{from_{dep}}}
@derive(Hash)
pub struct Key {{ pub id: i64 }}
pub fn from_{pkg}() -> i64 {{ return from_{dep}() }}
""", encoding="utf-8", newline="\n")
        cycle = root / "x/x.kova"
        invoke("check", cycle, error="E0152")
        report = json.loads(invoke("lint", cycle, "--format=json", "--preset=minimal"))
        assert report["checked"] == 1 and not report["errors"], report
        assert not any(w["code"] == "W1214" for w in report["warnings"]), report
    else:
        assert mode == "query"

        def compiled(cache, repeat=False):
            binary = root / ("app.exe" if os.name == "nt" else "app")
            binary.unlink(missing_ok=True)
            env["KOVA_CACHE_DIR"] = str(root / cache)
            timings = json.loads(invoke("build", source, "--opt=0", "--timings",
                                        "--format=json", "-o", binary).splitlines()[-1])
            if repeat:
                assert timings["cgu_hits"] > 0 or timings["noop_fastpath"], timings
            else:
                assert timings["cgu_misses"] > 0 and not timings["noop_fastpath"], timings
                if cache != "cache":
                    assert timings["cgu_hits"] == 0, timings
            return subprocess.run([binary], cwd=root, env=env, check=True, timeout=30,
                                  text=True, encoding="utf-8", capture_output=True).stdout.split()

        def compare_builds(case, expected):
            warm = compiled("cache")
            assert warm == expected, (case, warm)
            assert compiled("cache", repeat=True) == warm
            assert compiled("cold-" + case) == warm
            cold_rows = query()
            env["KOVA_CACHE_DIR"] = str(root / "cache")
            warm_rows = query()
            assert cold_rows == warm_rows
            return warm_rows

        trace = ["eq"] * 2 + ["partial_cmp"] * 4
        mixed = compare_builds("manual", trace)
        assert set(mixed) == {"PartialEq", "Eq", "PartialOrd", "Hash", "Ord"}
        assert mixed["PartialEq"]["origin"] == "manual" and mixed == query()
        source.write_text(DERIVED, encoding="utf-8", newline="\n")
        derived = compare_builds("derived", [])
        assert {"PartialEq", "Hash", "Ord"} <= set(derived)
        assert all(row["origin"] == "derived" for row in derived.values())
        assert derived == query()
        for ty in ("i64", "i32"):
            source.write_text(GENERIC.replace("TYPE", ty), encoding="utf-8", newline="\n")
            current = compare_builds(ty, ["equal" if ty == "i32" else "different"])
            assert current == query()
            assert current["PartialEq"]["observed_types"].count("main.User[" + ty + "]") == 1
            if ty == "i32":
                assert "main.User[i64]" not in current["PartialEq"]["observed_types"]
        source.write_text(MIXED, encoding="utf-8", newline="\n")
        assert compiled("cache", repeat=True) == trace
        assert query() == mixed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kov2061-") as tmp:
        exercise(str(Path(sys.argv[1]).resolve()), Path(tmp), sys.argv[2])
    print("PASS KOV-2061", sys.argv[2])
