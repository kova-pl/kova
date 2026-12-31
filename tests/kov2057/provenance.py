"""Sema and live queries must identify the same source declarations."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
EXE = Path(sys.argv[1]).resolve()
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
           KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
           KEEL_FRONTEND_CACHE="1")


def invoke(*args, status=0):
    result = subprocess.run([EXE, *args], cwd=ROOT, env=ENV, capture_output=True,
                            text=True, timeout=300, encoding="utf-8")
    assert result.returncode == status, result.stdout + result.stderr
    return result.stdout


def query(path, name):
    return json.loads(invoke("query", name, "--file", path, "--json"))["results"][0]


with tempfile.TemporaryDirectory(prefix="kov2057-provenance-") as folder:
    root = Path(folder).resolve()
    ENV.update(KOVA_CACHE_DIR=str(root / "cache"), KOVA_GLOBAL_CACHE_DIR=str(root / "global"))
    path = root / "main.kova"
    path.write_text("""package main
import std.cmp.{PartialEq}
@derive(PartialEq, Eq)
@derive(PartialOrd, Ord, Hash)
pub struct Subject[T] { pub field: T }
@derive(Hash)
struct Hidden { item: i64 }
struct Manual {}
impl PartialEq for Manual { @no_suspend pub fn eq(self, other: Manual) -> bool { return true } }
fn main() {}
""", encoding="utf-8")
    other = root / "other.kova"
    other.write_text("""package main
@derive(Hash)
enum Second { A = 90, B { id: i64 } }
""", encoding="utf-8")
    report = json.loads(invoke("check", path, "--emit-sema-json"))
    rows = report["derived_impls"]
    assert len(rows) == 7 and all(row["owner"] != "main.Manual" for row in rows)
    subject = [row for row in rows if row["owner"] == "main.Subject"]
    assert subject == query(path, "Subject")["derived_impls"]
    assert len(subject) == 5
    assert len([m for m in report["derived_declarations"] if m["owner"] == "main.Subject"]) == 4
    expected = [
        ("PartialEq", ["eq"], 3, 9), ("Eq", [], 3, 20),
        ("PartialOrd", ["partial_cmp"], 4, 9), ("Ord", ["cmp"], 4, 21),
        ("Hash", ["hash_into"], 4, 26),
    ]
    for row, (recipe, methods, line, col) in zip(subject, expected):
        assert row["recipe"] == recipe and row["methods"] == methods
        assert row["trait"] == ("std.hash." if recipe == "Hash" else "std.cmp.") + recipe
        assert Path(row["file"]).resolve() == path.resolve() and row["owner_visibility"] == "public"
        assert (row["line"], row["column"]) == (line, col)
        assert row["members"] == [dict(name="field", index=0, line=5, column=25)]
    hidden = next(row for row in rows if row["owner"] == "main.Hidden")
    assert hidden["line"] == 6 and hidden["owner_visibility"] == "private"
    second = next(row for row in rows if row["owner"] == "main.Second")
    assert Path(second["file"]).resolve() == other.resolve()
    assert second["members"] == [dict(name="id", variant="B", index=0, line=3, column=27)]
    method = query(path, "Subject.eq")
    assert (method["origin"], method["recipe"], method["line"], method["column"]) == (
        "derived", "PartialEq", 3, 9)
    path.write_text("package main\n@derive(Hash)\nstruct Bad {\n    invalid: f64,\n}\n", encoding="utf-8")
    output = invoke("check", "--format=agent", path, status=1)
    errors = [json.loads(line) for line in output.splitlines()]
    assert any(d.get("code") == "E0210" and d["loc"].endswith(":4:5") and
               Path(d["loc"].rsplit(":", 2)[0]).resolve() == path.resolve()
               for d in errors), output

    other.unlink()
    path.write_text("""package main
@derive(Error)
pub enum Cause {
    @error("cause", "cause")
    Failed,
}
@derive(Error)
pub enum Failure {
    @from
    @error("wrapped", "wrapped {0}")
    Wrapped(Cause),
}
fn main() {}
""", encoding="utf-8")
    report = json.loads(invoke("check", path, "--emit-sema-json"))
    failure = [row for row in report["derived_impls"] if row["owner"] == "main.Failure"]
    assert len(failure) == 2 and any("from" in row["methods"] for row in failure), failure
    for row in failure:
        assert (row["recipe"], row["line"], row["column"]) == ("Error", 7, 9), row
    for cache in ("0", "1", "1"):
        ENV["KEEL_FRONTEND_CACHE"] = cache
        assert query(path, "Failure")["derived_impls"] == failure

    domain = root / "domain" / "domain.kova"
    domain.parent.mkdir()
    domain.write_text("""package domain
@derive(PartialEq, Eq, PartialOrd, Ord, Hash)
pub enum Priority { A = 90, B = 10 }
""", encoding="utf-8")
    path.write_text("""package main
import domain.{Priority}
fn main() {
    if Priority.A.cmp(Priority.B).is_lt() { println("less") } else { println("greater") }
}
""", encoding="utf-8")
    for _ in range(2):
        assert invoke("run", path).strip() == "greater"
    before = query(domain, "Priority")
    domain.write_text(domain.read_text(encoding="utf-8").replace("90", "9"), encoding="utf-8")
    assert invoke("run", path).strip() == "less"
    after = query(domain, "Priority")
    assert before["evidence"]["source_digest"] != after["evidence"]["source_digest"]
    assert before["derived_impls"] == after["derived_impls"]
