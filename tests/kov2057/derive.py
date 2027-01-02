"""Comparison and hash derives must check obligations even for unused impls."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

EXE = Path(sys.argv[1]).resolve()
HERE = Path(__file__).resolve().parent


def check(path, command="check", code=None, detail=""):
    result = subprocess.run([EXE, command, path], timeout=300, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
    if code:
        assert result.returncode == 1 and code in result.stdout and detail in result.stdout, (
            path.read_text(encoding="utf-8"), result.stdout)
    else:
        assert result.returncode == 0, result.stdout


def reject(source, code="E0210", detail=""):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "main.kova"
        path.write_text("package main\n" + source + "\n", encoding="utf-8")
        check(path, code=code, detail=detail)


# The test driver runs all four files in this package together.
check(HERE / "derive_relations.kova", "test")
for recipe in ("Eq", "PartialOrd", "Ord"):
    reject(f"@derive({recipe})\nstruct Bad {{ id: i64 }}", "E0723",
           "PartialEq" if recipe != "Ord" else "Eq")
for scalar in ("f32", "f64"):
    for recipes in ("Hash", "PartialEq, Eq", "PartialEq, Eq, PartialOrd, Ord"):
        for declaration in (f"struct Bad {{ value: {scalar} }}", f"enum Bad {{ A, B({scalar}) }}"):
            reject(f"@derive({recipes})\n{declaration}", detail=scalar)
for member in ("Option[f64]", "Vec[f64]", "Result[i64, f64]", "Wrapper[f64]"):
    reject(f"""import std.collections.{{Vec}}
@derive(Hash)
struct Wrapper[T] {{ value: T }}
@derive(Hash)
struct Bad {{ value: {member} }}""", detail="Hash")
reject("""import std.hash.{DefaultHasher}
@derive(Hash)
struct Wrapper[T] { value: T }
fn use_it(x: Wrapper[f64]) { let mut h = DefaultHasher.new(); x.hash_into(mut h) }
""", detail="f64")
reject("struct Missing {}\n@derive(PartialEq)\nstruct Bad { x: Missing }", detail="Missing")
for recipe in ("PartialEq", "Hash", "PartialEq, Eq, PartialOrd, Ord"):
    reject(f"""import std.hash.{{Hasher}}
import std.cmp.{{Ordering}}
struct Missing {{}}
impl Missing {{
    pub fn eq(self, other: Missing) -> bool {{ return true }}
    pub fn cmp(self, other: Missing) -> Ordering {{ return Ordering.Equal }}
    pub fn hash_into[H: Hasher](self, mut state: H) {{}}
}}
@derive({recipe})
struct Bad {{ x: Missing }}""", detail="Missing")
reject("""import std.cmp.{PartialEq}
@derive(PartialEq)
struct Bad[T] { x: T }
impl[T] PartialEq for Bad[T] {
    @no_suspend pub fn eq(self, other: Bad[T]) -> bool { return true }
}""", "E0721")
reject("@derive(Hash)\nstruct Cycle { x: Cycle }", "E0826")
reject("""import std.derive.{comptime_derive}
@comptime_derive
trait Describe { fn describe[A](self) -> i64 }
@comptime_derive
fn derive_describe[T](a: T) -> i64 { return 0 }
@derive(Describe)
struct Bad { x: i64 }""", "E0724")
with TemporaryDirectory() as folder:
    path = Path(folder) / "main.kova"
    path.write_text("""package main
import std.derive.{comptime_derive}
trait Eq { fn eq(self, other: Self) -> bool }
@comptime_derive
fn derive_eq[T](a: T, b: T) -> bool { return false }
@derive(Eq)
struct Local { value: i64 }
fn main() { let x = Local { value: 1 }; assert(!x.eq(x)) }
""", encoding="utf-8")
    check(path, "run")
    path.write_text("""package main
struct Ordering {}
trait Hasher {}
@derive(PartialEq, Eq, PartialOrd, Ord, Hash)
struct Local { value: i64 }
fn main() { let x = Local { value: 1 }; assert(x.cmp(x).is_eq()) }
""", encoding="utf-8")
    check(path, "run")


def accept(source):
    with TemporaryDirectory() as folder:
        path = Path(folder) / "main.kova"
        path.write_text("package main\n" + source + "\n", encoding="utf-8")
        check(path)


wrapper = """import std.cmp.{PartialEq, Eq}
@derive(PartialEq)
struct Wrapper[T0] { value: T0 }
"""
reject(wrapper + "impl[T0] Eq for Wrapper[T0] {}", "E0723", "PartialEq")
accept(wrapper + "impl[T0: PartialEq] Eq for Wrapper[T0] {}")

aliased_hash = """import std.hash.Hash as StdHash
trait Hash { fn hash(self) -> i64 }
@derive(StdHash)
struct Value { id: i64 }
"""
accept(aliased_hash + "fn require_hash[T: StdHash](x: T) {}\nfn main() { require_hash(Value { id: 1 }) }")
reject(aliased_hash.replace("id: i64", "id: f64"), detail="f64")

for annotation, explicit in [("", "impl Eq for Local {}"), ("@derive(Eq)", "")]:
    reject(f"""import std.cmp.{{Eq}}
trait PartialEq {{}}
{annotation}
struct Local {{}}
impl PartialEq for Local {{}}
{explicit}""", "E0723", "std.cmp.PartialEq")

conditional = """import std.cmp.{PartialEq}
struct Inner[T] { value: T }
impl[T: Copy] PartialEq for Inner[T] {
    @no_suspend pub fn eq(self, other: Inner[T]) -> bool { return true }
}
@derive(PartialEq)
struct Outer[T: Copy] { inner: Inner[T] }
"""
accept(conditional)
reject(conditional.replace("Outer[T: Copy]", "Outer[T]"), detail="Inner")

# Expanding Eq must supply the standard parent even with a local namesake.
accept("""import std.cmp.{Eq}
import std.cmp.PartialEq as StdPartialEq
trait PartialEq {}
fn needs_parent[T: StdPartialEq](x: T) {}
fn forwards[T: Eq](x: T) { needs_parent(x) }
""")
