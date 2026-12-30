"""KOV-2082 access checks at source package boundaries."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SEED = """package seed
@open pub enum State { Ready }
@closed pub enum Color { Red, Blue }
@open pub struct Point { pub x: i64 = 0 }
@closed pub struct Fixed { pub x: i64 }
@closed pub struct Hidden { pub x: i64, y: i64 }
pub fn make() -> Point { return Point { x: 1 } }
"""


class OpenAccess(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        (self.work / "seed.kova").write_text(SEED)

    def check(self, source, diagnostic=None, detail=None):
        (self.work / "main.kova").write_text(source)
        result = subprocess.run(
            [os.environ["KOVA_BIN"], "check", "main.kova"], cwd=self.work,
            env=dict(os.environ, KOVA_NO_CACHE="1"), text=True, timeout=90,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        if diagnostic is None:
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("W0105", result.stdout)
        else:
            self.assertGreater(result.returncode, 0, result.stdout)
            self.assertIn(diagnostic, result.stdout)
            if detail:
                self.assertIn(detail, result.stdout)

    def test_same_package_sibling(self):
        self.check("""package seed
fn read(s: State) -> i64 {
    let p = Point {}
    let Point { x } = Point { x: 1, ..p }
    let Hidden { y, .. } = Hidden { x: x, y: 2 }
    return match s { State.Ready => y, }
}
""")

    def test_unconditional_coverage(self):
        prefix = """package app
import seed.{State}
type Local = State
fn read(s: Local, flag: bool) -> i64 {
    return match s { Local.Ready => 1,
"""
        for arm in ("", "_ if flag => 2,", "other if flag => 2,"):
            with self.subTest(arm=arm):
                self.check(prefix + arm + "\n} }", "E0846", "missing witness")
        for arm in ("_ => 2,", "other => 2,"):
            with self.subTest(arm=arm):
                self.check(prefix + arm + "\n} }")

    def test_nested_domains(self):
        for ty, arms, fallback in (
            ("Option[State]", "Some(State.Ready) => 1, None => 2,", "Some(_)"),
            ("Result[State, i64]", "Ok(State.Ready) => 1, Err(_) => 2,", "Ok(_)"),
            ("(State, Color)", "(State.Ready, _) => 1,", "(_, _)"),
        ):
            with self.subTest(ty=ty):
                prefix = ("package app\nimport seed.{State, Color}\n"
                          f"fn read(s: {ty}) -> i64 {{ return match s {{ {arms}")
                self.check(prefix + " } }", "E0846")
                self.check(prefix + fallback + " => 0, } }")

    def test_reexport_and_local_alias(self):
        (self.work / "relay.kova").write_text("""package relay
import seed as src
pub type Event = src.State
pub type Record = src.Point
""")
        prefix = """package app
import relay.{Event, Record}
type Local = Record
"""
        self.check(prefix + """fn read(s: Event, p: Local) -> i64 {
    let Local { x, .. } = p
    return match s { Event.Ready => x, _ => 0, }
}""")
        self.check(prefix + "fn f(s: Event) -> i64 { return match s { Event.Ready => 1, } }",
                   "E0846")
        self.check(prefix + "fn f() -> Local { return Local { x: 1 } }",
                   "E0212", "outside package `seed`")
        self.check(prefix + "fn f(p: Record) { let Record { x } = p }", "E0841", "`..`")

    def test_generic_definitions_and_clients(self):
        (self.work / "generic.kova").write_text("""package generic
@open pub enum Remote[T] { Item(T) }
@open pub struct Boxed[T] { pub value: T }
pub fn wrap[T](v: T) -> Boxed[T] { return Boxed[T] { value: v } }
pub fn read[T](e: Remote[T]) -> i64 { return match e { Remote.Item(_) => 1, } }
""")
        prefix = "package app\nimport generic.{Remote, Boxed, wrap, read}\n"
        self.check(prefix + """fn f(e: Remote[i64]) -> i64 {
    let Boxed { value, .. } = wrap[i64](1)
    return match e { Remote.Item(_) => read[i64](e), _ => value, }
}""")
        self.check(prefix + "fn f(e: Remote[i64]) -> i64 { return match e { Remote.Item(_) => 1, } }",
                   "E0846")
        self.check(prefix + "fn f() { let _ = Boxed[i64] { value: 1 } }", "E0212", "@open")
        self.check(prefix + "fn f(p: Boxed[i64]) { let Boxed { value } = p }", "E0841", "`..`")

    def test_factory_updates_and_field_defaults(self):
        prefix = "package app\nimport seed.{Point, make}\n"
        self.check(prefix + "fn f() -> i64 { let Point { x, .. } = make(); return x }")
        for literal in ("Point { x: 1 }", "Point {}", "Point { x: 1, ..p }", "Point { ..p }"):
            with self.subTest(literal=literal):
                self.check(prefix + f"fn f(p: Point) -> Point {{ return {literal} }}",
                           "E0212", "public constructor")
        self.check(prefix + "struct Holder { point: Point = Point {} }", "E0212", "@open")
        self.check(prefix + "fn f(p: Point) { let Point { x } = p }", "E0841", "`..`")

    def test_derived_default(self):
        (self.work / "derived.kova").write_text("""package derived
import std.derive.{Default}
@open @derive(Default) pub struct Auto { pub x: i64 = 1 }
pub fn make_auto() -> Auto { return Auto.default() }
""")
        prefix = "package app\nimport derived.{Auto, make_auto}\n"
        self.check(prefix + "fn f() -> Auto { return make_auto() }")
        self.check(prefix + "fn f() -> Auto { return Auto.default() }", "E0201", "default")
        self.check(prefix + "import std.derive.{derive_default}\n"
                   "fn f() -> Auto { return derive_default[Auto]() }", "E0210", "Default")

        bounds = prefix + "import std.derive.{Default}\n"
        self.check(bounds + """fn require_default[T: Default]() -> i64 { return 1 }
fn f() -> i64 { return require_default[Auto]() }""", "E0210", "Default")
        self.check(bounds + """fn construct[T: Default]() -> T { return T.default() }
fn f() -> Auto { return construct[Auto]() }""", "E0210", "Default")

    def test_closed_and_private_fields(self):
        prefix = "package app\nimport seed.{Color, Fixed, Hidden}\n"
        self.check(prefix + """fn f(c: Color, p: Hidden) -> i64 {
    let Hidden { x, .. } = p
    let Fixed { x: value } = Fixed { x: x }
    return match c { Color.Red => value, Color.Blue => 2, _ => 0, }
}""")
        self.check(prefix + "fn f(p: Hidden) { let Hidden { y, .. } = p }", "E0212", "private")
        self.check(prefix + "fn f() { let _ = Hidden { x: 1, y: 2 } }", "E0212", "private")
        self.check(prefix + "fn f() { let _ = Fixed {} }", "E0202", "missing field")

    def test_deferred_match(self):
        prefix = """package app
import seed.{State}
import std.meta
fn read[T](s: State, flag: bool) -> i64 {
    let _ = meta.type_name[T]()
    return match s { State.Ready => 1,
"""
        suffix = "} }\nfn use_it(s: State) -> i64 { return read[i64](s, true) }"
        for arm in ("", "_ if flag => 2,"):
            with self.subTest(arm=arm):
                self.check(prefix + arm + suffix, "E0846", "missing witness")
        self.check(prefix + "_ => 2," + suffix)

    def test_builder_uses_template_package(self):
        (self.work / "helper.kova").write_text("""package helper
import std.meta
pub fn build[T]() -> T {
    let mut b = meta.builder[T]()
    return b.finish()
}
""")
        self.check("""package owner
import helper.{build}
@open pub struct Token { secret: i64 = 7 }
fn make() -> Token { return build[Token]() }
""", "E0212", "@open")

    def test_generic_literal_default(self):
        holder = 'struct Holder[T] { pub value: T = "{}" }\n'
        (self.work / "defaults.kova").write_text("package defaults\n@closed pub " + holder)
        for decl in (holder, "import defaults.{Holder}\n"):
            with self.subTest(decl=decl):
                prefix = "package app\nimport seed.{Point}\n" + decl
                self.check(prefix + "fn f() { let _ = Holder[Point] {} }",
                           "E0202", "field default type mismatch")
                self.check(prefix + "fn f() { let _ = Holder[String] {} }")

    def test_shape_result_identity(self):
        (self.work / "mod.kova").write_text(
            'Mod { name: "app", allow_experimental: ["std.meta"] }\n')
        fields = "{ pub a: String, pub b: String, pub c: String, pub d: i64, pub e: String }"
        (self.work / "records.kova").write_text("package records\n@open pub struct Record " + fields)
        prefix = "package app\nimport records.{Record}\nimport std.meta\nstruct Local { x: i64 }\n"
        for op in ("serialize_shape", "deserialize_shape"):
            with self.subTest(op=op):
                call = f"meta.{op}[Local]()"
                self.check(prefix + f"fn f() -> Record {{ return {call} }}", "E0202", "WireShape")
                self.check(prefix + "struct WireShape " + fields +
                           f"\nfn f() -> WireShape {{ return {call} }}", "E0202", "WireShape")
                self.check(prefix + f"fn f() -> meta.WireShape {{ return {call} }}")

    def test_literal_visibility(self):
        (self.work / "api.kova").write_text("""package api
@closed pub struct Visible { pub x: i64 }
type Handle = Visible
struct Hidden { pub x: i64 }
""")
        prefix = "package app\nimport api as a\nstruct Visible { x: i64 }\n"
        self.check(prefix + "fn f() { let _ = a.Visible { x: 1 } }")
        for name in ("Handle", "Hidden"):
            with self.subTest(name=name):
                self.check(prefix + f"fn f() {{ let _ = a.{name} {{ x: 1 }} }}", "E0986")
        self.check(prefix + "fn f() { let _ = missing.Visible { x: 1 } }",
                   "E0201", "missing.Visible")

    def test_generic_alias_literal(self):
        prefix = """package app
struct Box[T] { value: T }
type MaybeBox[T] = Box[Option[T]]
"""
        self.check(prefix + """fn make() -> MaybeBox[i64] {
    return MaybeBox[i64] { value: Some(1) }
}""")
        self.check(prefix + "fn f() { let _ = MaybeBox[i64] { value: 1 } }", "E0202")
