"""Stage-1 package import and artifact conformance."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from migrated_l3.compiler_sidecar import stage_distribution_compiler


KOVA = Path(sys.argv.pop(1)).resolve()


class PackageConformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory(prefix="kova-bc01-distribution-")
        cls.addClassCleanup(directory.cleanup)
        distribution = Path(directory.name)
        cls.compiler = stage_distribution_compiler(KOVA, distribution)
        cls.std = distribution / "std"
        cls.std.mkdir()
        cls.env = dict(os.environ, KEEL_NO_CACHE="1", KEEL_FRONTEND_CACHE="0",
                       KOVA_STD_DIR=str(cls.std), KEEL_STD_DIR=str(cls.std),
                       KEEL_INSTALLED_ROOT=str(distribution))
        for build in (KOVA.parent, KOVA.parent.parent):
            response = build / "keel_backend_libs.rsp"
            if response.is_file():
                cls.env.setdefault("KEEL_BACKEND_RSP", str(response))
                break

    def setUp(self):
        # Qualified import mode is a compiler distribution feature.
        directory = TemporaryDirectory(prefix="bc01-", dir=self.std)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def source(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def kova(self, *args, error=None, stdout=subprocess.PIPE):
        result = subprocess.run(
            [self.compiler, *args], cwd=self.root, env=self.env,
            text=True, stdout=stdout, stderr=subprocess.PIPE, timeout=120,
        )
        if error is None:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
        return result

    def test_file_local_import_and_same_package_visibility(self):
        self.source("dep.kova", "@qualified_imports\npackage dep\npub fn parse() -> i64 { return 41 }\n")
        self.source("main.kova", """\
@qualified_imports
package app
import dep as input
fn main() { print_i64(input.parse() + one()) }
""")
        sibling = self.source("helper.kova", "package app\nfn one() -> i64 { return 1 }\n")
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "42")
        sibling.write_text("package app\nfn one() -> i64 { return input.parse() }\n")
        self.kova("check", "main.kova", error="undefined")
        self.kova("check", "helper.kova", error="undefined")
        sibling.write_text("package app\nfn one() -> i64 { return parse() }\n")
        self.kova("check", "main.kova", error="undefined function")

    def test_public_package_and_file_scope(self):
        self.source("dep.kova", """@qualified_imports
package dep
fn hidden() -> i64 { return 1 }
pub fn exported() -> i64 { return hidden() }
""")
        prefix = "@qualified_imports\npackage app\nimport dep as api\n"
        self.source("main.kova", prefix + "fn main() -> i64 { return local() + api.exported() }\n")
        helper = self.source("helper.kova", "package app\nfn local() -> i64 { return 0 }\n")
        self.kova("check", "main.kova")
        helper.write_text("package app\nfn local() -> i64 { return api.exported() }\n")
        self.kova("check", "main.kova", error="undefined")
        helper.write_text("package app\nfn local() -> i64 { return 0 }\n")
        self.source("main.kova", prefix + "fn main() -> i64 { return api.hidden() }\n")
        self.kova("check", "main.kova", error="E0211")

    def test_trait_impl_requires_one_local_owner_and_unique_pair(self):
        self.source("dep.kova", """@qualified_imports
package dep
pub trait ForeignTrait {}
pub struct ForeignValue {}
""")
        prefix = "@qualified_imports\npackage app\nimport dep\ntrait LocalTrait {}\nstruct LocalValue {}\n"
        valid = "impl LocalTrait for dep.ForeignValue {}\nimpl dep.ForeignTrait for LocalValue {}\n"
        self.source("main.kova", prefix + valid)
        self.kova("check", "main.kova")
        for extra, diagnostic in (
            ("impl dep.ForeignTrait for dep.ForeignValue {}", "E0720"),
            ("type Alias = dep.ForeignValue\nimpl dep.ForeignTrait for Alias {}", "E0720"),
            ("impl dep.ForeignTrait for LocalValue {}", "E0721"),
        ):
            with self.subTest(extra=extra):
                self.source("main.kova", prefix + valid + extra + "\n")
                self.kova("check", "main.kova", error=diagnostic)

    def test_duplicate_import_bindings_require_alias_at_import(self):
        self.source("a/dep.kova", "package a.dep\npub fn first() -> i64 { return 1 }\n")
        self.source("b/dep.kova", "package b.dep\npub fn second() -> i64 { return 2 }\n")
        text = """\
@qualified_imports
package app
import a.dep
import b.dep
fn main() { print_i64(dep.first() + other.second()) }
"""
        self.source("main.kova", text)
        error = self.kova("check", "main.kova", error="use `as`").stderr
        self.assertIn("main.kova:4:1:", error)
        self.source("main.kova", text.replace("import b.dep", "import b.dep as other"))
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "3")
        self.source("helper.kova", "package app\nfn dep() -> i64 { return 3 }\n")
        self.kova("check", "main.kova", error="conflicts with a same-package declaration")

    def test_selective_types_traits_and_enum_constructors(self):
        self.source("dep.kova", """\
@qualified_imports
package dep
pub trait Measure { fn measure(self) -> i64 }
pub enum Choice { Number(i64) }
pub struct Value { pub number: i64 }
impl Measure for Value { pub fn measure(self) -> i64 { return self.number } }
""")
        source = """\
@qualified_imports
package app
import dep.{Value as V, Measure as M, Choice.Number as Num}
fn main() {
    let value = V { number: 7 }
    let choice = Num(value.measure())
    match choice { Num(n) => { print_i64(n) } }
}
"""
        self.source("main.kova", source)
        self.kova("check", "main.kova")
        self.source("main.kova", source.replace("dep.{Value as V, Measure as M, Choice.Number as Num}", "dep.*"))
        self.kova("check", "main.kova", error="wildcard imports")

    def test_qualified_patterns_and_generic_methods(self):
        self.source("dep.kova", """\
@qualified_imports
package dep
pub struct Box[T] { pub value: T }
impl[T] Box[T] { pub fn get(self) -> T { return self.value } }
pub enum Choice { Number(i64) }
""")
        self.source("main.kova", """\
@qualified_imports
package app
import dep
fn main() {
    let box = dep.Box[i64] { value: 42 }
    let choice = dep.Choice.Number(box.get())
    match choice { dep.Choice.Number(n) => { print_i64(n) } }
}
""")
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "42")

    def test_generic_trait_bounds_resolve_in_the_defining_file(self):
        self.source("dep.kova", """\
@qualified_imports
package dep
pub trait Bound { fn measure(self) -> i64 }
pub struct Value { pub number: i64 }
impl Bound for Value { pub fn measure(self) -> i64 { return self.number } }
""")
        self.source("helpers.kova", """\
package app
import dep as input
import dep.{Bound as Measure}
fn imported[T: input.Bound](value: T) -> i64 { return value.measure() }
fn forward[T: Measure](value: T) -> i64 { return imported(value) }
""")
        self.source("main.kova", """\
@qualified_imports
package app
import dep.{Value}
trait Bound { fn local(self) -> i64 }
struct Local { number: i64 }
impl Bound for Local { fn local(self) -> i64 { return self.number } }
fn id[T: Bound](value: T) -> T { return value }
fn read[T: Bound](value: T) -> i64 { return value.local() }
fn main() {
    print_i64(read(id(Local { number: 20 })) + forward(Value { number: 22 }))
}
""")
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "42")

    def test_explicit_c_exports_share_the_external_namespace(self):
        for name in ("a", "b"):
            self.source(f"{name}.kova", f"""\
@qualified_imports
package {name}
@export("same_external_name")
pub fn parse() -> i64 {{ return 1 }}
""")
        self.source("main.kova", """\
@qualified_imports
package app
import a
import b
fn main() { print_i64(a.parse() + b.parse()) }
""")
        self.kova("build", "main.kova", error="duplicate exported symbol `same_external_name`")
        for name in ("a", "b"):
            path = self.root / f"{name}.kova"
            path.write_text(path.read_text().replace('@export("same_external_name")', "@export"))
        self.kova("build", "main.kova", error="duplicate exported symbol `parse`")

        for name, argument in (("a", "i32"), ("b", "i64")):
            self.source(f"{name}.kova", f"""\
@qualified_imports
package {name}
pub extern "C" fn external_parse(value: {argument}) -> i64
""")
        self.source("main.kova", "@qualified_imports\npackage app\nimport a\nimport b\nfn main() {}\n")
        self.kova("check", "main.kova", error="duplicate function definition `external_parse`")

    def package_artifact(self, name, source, *, object_file=False):
        path = self.source(f"{name}.kova", source)
        entry = str(path.relative_to(self.root))
        metadata = path.with_suffix(".bmeta")
        with metadata.open("w", encoding="utf-8") as output:
            self.kova("check", entry, "--emit-bmeta", stdout=output)
        if object_file:
            self.kova("build", entry, "--emit-obj", "-o", f"{name}.o")
        path.unlink()
        return json.loads(metadata.read_text(encoding="utf-8"))["summary"]

    def test_metadata_only_functions_link_without_name_collisions(self):
        a = self.package_artifact("a", """\
@qualified_imports
package a
pub fn parse() -> i64 { return 10 }
pub fn b_c() -> i64 { return 1 }
""", object_file=True)
        a_b = self.package_artifact("a_b", """\
@qualified_imports
package a_b
pub fn parse() -> i64 { return 20 }
pub fn c() -> i64 { return 2 }
""", object_file=True)
        self.assertEqual(
            {record["symbol"] for package in (a, a_b) for record in package["fns"]},
            {"$pkg.1_a5_parse", "$pkg.1_a3_b_c", "$pkg.3_a_b5_parse", "$pkg.3_a_b1_c"},
        )
        self.source("main.kova", """\
@qualified_imports
package downstream
import a
import a_b
fn main() { print_i64(a.parse() + a_b.parse() + a.b_c() + a_b.c()) }
""")
        self.kova("build", "main.kova", "--link-lib=a.o", "--link-lib=a_b.o", "-o", "downstream")
        result = subprocess.run(
            [self.root / ("downstream.exe" if os.name == "nt" else "downstream")],
            cwd=self.root, text=True, capture_output=True, timeout=30, check=True,
        )
        self.assertEqual(result.stdout.strip(), "33")

    def test_trait_methods_and_coherence_survive_metadata(self):
        dep = self.package_artifact("dep", """\
@qualified_imports
package dep
pub trait Measure {
    fn measure(self) -> i64
    fn offset(self) -> i64
}
pub struct Value { pub number: i64 }
impl Measure for Value {
    pub fn measure(self) -> i64 { return self.number }
    pub fn offset(self) -> i64 { return 1 }
}
pub fn value() -> Value { return Value { number: 41 } }
""", object_file=True)
        self.assertEqual({record["trait"] for record in dep["methods"]}, {"dep.Measure"})
        prelude = "@qualified_imports\npackage consumer\nimport dep\n"
        self.source("main.kova", prelude + """\
fn main() {
    let value = dep.value()
    print_i64(value.measure() + value.offset())
}
""")
        self.kova("build", "main.kova", "--link-lib=dep.o", "-o", "consumer")
        executable = self.root / ("consumer.exe" if os.name == "nt" else "consumer")
        result = subprocess.run([executable], cwd=self.root, text=True, capture_output=True, timeout=30, check=True)
        self.assertEqual(result.stdout.strip(), "42")
        self.source("main.kova", prelude + "impl dep.Measure for dep.Value {}\n")
        self.kova("check", "main.kova", error="trait or nominal receiver must be defined in the current package")

    def test_struct_dyn_dispatch_survives_metadata(self):
        self.package_artifact("dep", """\
@qualified_imports
package dep
pub trait Measure {
    fn measure(self, offset: i64) -> i64
    fn add(mut self, amount: i64)
}
pub struct Value { pub number: i64 }
impl Measure for Value {
    pub fn measure(self, offset: i64) -> i64 { return self.number + offset }
    pub fn add(mut self, amount: i64) { self.number = self.number + amount }
}
""", object_file=True)
        self.source("main.kova", """\
@qualified_imports
package consumer
import dep
fn main() {
    let mut erased: dyn dep.Measure = dep.Value { number: 30 }
    erased.add(10)
    print_i64(erased.measure(2))
}
""")
        self.assertEqual(self.kova("run", "main.kova", "--link-lib=dep.o").stdout.strip(), "42")

    def test_aggregate_constants_round_trip_through_metadata(self):
        self.package_artifact("types/shape", """\
@qualified_imports
package types.shape
pub enum Shape { Empty, Number(i64) }
""")
        records = self.package_artifact("dep", """\
@qualified_imports
package dep
import types.shape as shapes
pub enum Mode { Active, Idle }
pub struct Value { pub shape: shapes.Shape, pub mode: Mode }
pub const MODE: Mode = comptime Mode.Active
pub const VALUE: Value = comptime Value { shape: shapes.Shape.Number(42), mode: MODE }
""")
        constants = {record["name"]: record["value"] for record in records["consts"]}
        self.assertEqual(constants["MODE"], "dep.Mode.Active")
        self.assertEqual(constants["VALUE"], "dep.Value { shape: types.shape.Shape.Number(42), mode: dep.Mode.Active, }")
        self.source("main.kova", """\
@qualified_imports
package consumer
import dep
import types.shape
fn main() {
    match dep.MODE {
        dep.Mode.Active => {
            match dep.VALUE.shape {
                shape.Shape.Number(n) => { print_i64(n) }
                shape.Shape.Empty => { print_i64(0) }
            }
        }
        dep.Mode.Idle => { print_i64(0) }
    }
}
""")
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "42")

    def test_private_comptime_closure_survives_metadata(self):
        helper_source = self.source("helpers.kova", """\
package dep
const FACTOR = 7
comptime fn scale(value: i64) -> i64 { return value * FACTOR }
comptime fn helper(value: i64) -> i64 { return scale(value) }
comptime fn unused(value: i64) -> i64 { return value - 1 }
""")
        summary = self.package_artifact("dep", """\
@qualified_imports
package dep
pub comptime fn answer(value: i64) -> i64 { return helper(value) }
""")
        helper_source.unlink()
        self.assertNotIn("private_comptime_fns", summary)
        companion = (self.root / "dep.comptime").read_text(encoding="utf-8")
        _, payload = companion.split("\n", 1)
        helpers = json.loads(payload)["summary"]["private_comptime_fns"]
        self.assertEqual([record["name"] for record in helpers], ["helper", "scale"])
        for record in helpers:
            self.assertTrue(record["source"].startswith(f'comptime fn {record["name"]}('))
        prelude = "@qualified_imports\npackage consumer\nimport dep\n"
        self.source("main.kova", prelude + "fn main() { print_i64(comptime dep.answer(6)) }\n")
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "42")
        self.source("main.kova", prelude + "fn main() { print_i64(comptime dep.helper(6)) }\n")
        self.kova("check", "main.kova", error="E0211")

    def test_transparent_reexport_and_opaque_newtype(self):
        a = self.package_artifact("a", """\
@qualified_imports
package a
struct Hidden { data: i32 }
@invariant(self.value > 0)
pub struct T { secret: Hidden, pad: i64, pub value: i64 }
@invariant(self.value > 0)
pub struct Sealed { pub value: i64 }
pub fn checked(value: i64) -> T { return T { secret: Hidden { data: 1 }, pad: 0, value: value } }
pub fn checked_forward(value: i64) -> T { return checked(value) }
""", object_file=True)
        b = self.package_artifact("b", """\
@qualified_imports
package b
import a
pub type T = a.T
pub type Sealed = a.Sealed
pub struct Wrapped { inner: a.T }
pub fn checked(value: i64) -> T { return a.checked(value) }
""", object_file=True)
        aliases = {record["name"]: record for record in b["aliases"]}
        wrapped, = b["structs"]
        original = next(record for record in a["structs"] if record["name"] == "T")
        self.assertEqual(aliases["T"]["identity_kind"], "transparent")
        self.assertEqual(aliases["T"]["canonical_id"], original["canonical_id"])
        self.assertEqual(wrapped["identity_kind"], "opaque")
        self.assertNotEqual(wrapped["canonical_id"], original["canonical_id"])
        self.assertNotIn("secret", json.dumps(original["layout"]))

        prelude = "@qualified_imports\npackage consumer\nimport b\n"
        self.source("main.kova", prelude + """\
pub fn forward(value: b.T) -> b.T { return value }
fn main() { print_i64(forward(b.checked(42)).value) }
""")
        self.kova("build", "main.kova", "--link-lib=a.o", "--link-lib=b.o", "-o", "consumer")
        result = subprocess.run(
            [self.root / ("consumer.exe" if os.name == "nt" else "consumer")],
            cwd=self.root, text=True, capture_output=True, timeout=30, check=True,
        )
        self.assertEqual(result.stdout.strip(), "42")
        for body, diagnostic in (
            ("fn main() { let x = b.T { value: 1 } }", "private field"),
            ("fn bad(x: b.T) { match x { b.T { secret, .. } => {} } }", "struct pattern field"),
            ("fn main() { let x = bind[b.Sealed](value: 1) }", "E0920"),
            ("fn main() { let x = b.Sealed { value: 1 } }", "INVARIANT_SEAL"),
            ("fn bad(x: b.T) -> b.Wrapped { return x }", "expected"),
            ("fn bad(x: b.Wrapped) -> b.T { return x }", "expected"),
        ):
            with self.subTest(body=body):
                self.source("main.kova", prelude + body + "\n")
                self.kova("check", "main.kova", error=diagnostic)

    def test_public_contract_cannot_expose_private_nominal_type(self):
        header = "@qualified_imports\npackage api\nstruct Hidden { value: i64 }\n"
        for declaration in (
            "pub type Leaked = Hidden",
            "pub fn leak(value: Option[Hidden]) -> Option[Hidden] { return value }",
            "pub struct Leak { pub value: Hidden }",
            "pub enum Leak { Entry(Hidden) }",
        ):
            with self.subTest(declaration=declaration):
                self.source("api.kova", header + declaration + "\n")
                self.kova("check", "api.kova", "--emit-bmeta", error="public contract exposes private type")

    def test_tidy_fixes_only_resolved_imported_calls(self):
        self.source("tools.kova", """\
package tools
pub enum Choice { Number(i64) }
pub fn parse() -> i64 { return 40 }
""")
        self.source("extras.kova", "package extras\npub fn one() -> i64 { return 1 }\n")
        before = """\
package app
import tools.{Choice, /* Keep this comment. */ parse as read}
import extras
fn main() {
    let parse = || -> i64 { return 1 }
    // read() and one() stay here.
    print_i64(read() + parse() + one())
}
"""
        path = self.source("main.kova", before)
        preview = subprocess.run(
            [self.compiler, "tidy", "--fix", "main.kova", "--check", "--json"],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(preview.returncode, 1, preview.stderr)
        self.assertTrue(json.loads(preview.stdout)["changed"])
        self.assertEqual(path.read_text(), before)
        self.assertTrue(json.loads(self.kova("tidy", "--fix", "main.kova", "--json").stdout)["changed"])
        after = path.read_text()
        self.assertIn("import tools\n", after)
        self.assertIn("import tools.{Choice}", after)
        self.assertIn("/* Keep this comment. */", after)
        self.assertIn("// read() and one() stay here.", after)
        self.assertIn("print_i64(tools.parse() + parse() + extras.one())", after)
        self.assertFalse(json.loads(self.kova("tidy", "--fix", "main.kova", "--check", "--json").stdout)["changed"])
        path.write_text("@qualified_imports\n" + after)
        self.assertEqual(self.kova("run", "main.kova").stdout.strip(), "42")


if __name__ == "__main__":
    unittest.main()
