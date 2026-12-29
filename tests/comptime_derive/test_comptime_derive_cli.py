"""RFC-07 public derive recipes, reflection, and compiler-only checks."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/local-dev/kova")).resolve()


class ComptimeDeriveTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="kova-derive-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT))
        self.env.setdefault("KOVA_CACHE_DIR", str(self.work / "cache"))

    def invoke(self, command, path, status=0):
        log = self.work / "compiler.log"
        with log.open("wb") as stream:
            proc = subprocess.run(
                [KOVA, command, path], cwd=self.work, env=self.env,
                stdout=stream, stderr=subprocess.STDOUT, timeout=240,
            )
        output = log.read_text(encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, status, "\n".join(output.splitlines()[-80:]))
        return output

    def check(self, source, error=None):
        path = self.work / "main.kova"
        path.write_text(f"package consumer\n{source}\nfn main() {{}}\n", encoding="utf-8")
        output = self.invoke("check", path, 1 if error else 0)
        if error:
            self.assertIn(f"[{error}]", output)
        return output

    def run_source(self, source):
        path = self.work / "run_main.kova"
        path.write_text(f"package consumer\n{source}\n", encoding="utf-8")
        return self.invoke("run", path, 0)

    def test_kova_suites(self):
        for suite, count in (("all_recipes", 5), ("extensible_custom_derive", 2),
                             ("meta_primitives", 3), ("json_policy", 2),
                             ("binary_frames", 1), ("reflection_counts", 1),
                             ("none_default", 1), ("proto_wire_custom_derive", 2)):
            with self.subTest(suite=suite):
                output = self.invoke("test", HERE / f"{suite}_test.kova")
                self.assertEqual(output.count("[PASS]"), count, output)

    def test_duplicate_codec_tags(self):
        for kind, declaration in (
            ("variant", "enum Wire { @codec(tag: 1) First, Second }"),
            ("variant", "enum Wire { @codec(tag: 7) First, @codec(tag: 7) Second }"),
            ("variant", "enum Wire { @codec(skip: true, tag: 1) First, Second }"),
            ("variant", "enum Wire { @codec(tag: 1) First, @codec(skip: true) Second }"),
            ("field", "struct Wire { @codec(tag: 2) pub a: i64, pub b: i64 }"),
            ("field", "struct Wire { pub a: i64, @codec(tag: 1) pub b: i64 }"),
            ("field", "struct Wire { @codec(tag: 7) pub a: i64, @codec(tag: 7) pub b: i64 }"),
        ):
            for call in ("w.encode_bytes()", "Wire.decode_bytes(raw)"):
                with self.subTest(declaration=declaration, call=call):
                    output = self.check(f"""
import std.derive.{{Codec, codec}}
@derive(Codec)
{declaration}
fn probe(w: Wire, raw: []u8) {{ let _ = {call} }}
""", "E0202")
                    self.assertIn(f"distinct_codec_{kind}_tag", output)

    def test_valid_codec_tags(self):
        self.check("""
import std.derive.{Codec, codec}
@derive(Codec)
struct Wire {
    pub first: i64,
    @codec(skip: true) pub ignored: i64,
    @codec(tag: 2) pub third: i64,
    @codec(tag: 3) pub fourth: i64,
}
@derive(Codec)
enum Event { @codec(tag: 1) Start, @codec(tag: 0) Stop }
fn probe(w: Wire, e: Event) {
    let record = w.encode_bytes()
    let event = e.encode_bytes()
    let _ = Wire.decode_bytes(record.as_slice())
    let _ = Event.decode_bytes(event.as_slice())
}
""")

    def test_value_cycles(self):
        for fields in ("next: Cycle", "next: Link"):
            with self.subTest(fields=fields):
                self.check(f"""
import std.derive.{{derive_eq}}
@derive(PartialEq, Eq)
struct Cycle {{ {fields} }}
struct Link {{ back: Cycle }}
""", "E0826")

    def test_inline_container_cycles(self):
        for name in ("Box", "Vec", "DomainVec"):
            with self.subTest(name=name):
                self.check(f"""
import std.derive.{{derive_eq}}
struct {name}[T] {{ value: T }}
@derive(PartialEq, Eq)
struct Cycle {{ next: {name}[Cycle] }}
""", "E0826")

    def test_vec_indirection(self):
        self.check("""
import std.collections.{Vec}
import std.derive.{derive_eq}
@derive(PartialEq, Eq)
struct Node { children: Vec[Node] }
""")

    def test_member_bounds(self):
        for args in ("Missing, Member", "Member, Missing"):
            with self.subTest(args=args):
                output = self.check(f"""
import std.cmp.{{Ord, Ordering}}
import std.derive.{{derive_ord}}
struct Missing {{ id: i64 }}
@derive(PartialEq, Eq, PartialOrd, Ord)
struct Member {{ id: i64 }}
@derive(PartialEq, Eq, PartialOrd, Ord)
struct Pair[A, B] {{ a: A, b: B }}
fn compare(p: Pair[{args}]) -> Ordering {{ return p.cmp(p) }}
""", "E0210")
                self.assertIn("Missing", output)
                self.assertIn("Ord", output)

    def test_eq_member_bound(self):
        # The local Eq has its own companion, independent of the standard marker.
        output = self.check("""
import std.derive.{comptime_derive}
trait Eq { fn eq(self, other: Self) -> bool }
@comptime_derive
fn derive_eq[T](a: T, b: T) -> bool { return true }
struct Missing { id: i64 }
@derive(Eq)
struct Pair[A, B] { a: A, b: B }
fn same(p: Pair[Missing, Missing]) -> bool { return p.eq(p) }
""", "E0210")
        self.assertIn("Missing", output)
        self.assertIn("Eq", output)

    def test_valid_layout(self):
        self.check("""
import std.mem.{BitwiseCopy, AnyBitPattern, NoPadding}
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
struct Wire { a: u32, b: u32 }
fn require[T: BitwiseCopy + AnyBitPattern + NoPadding](v: T) {}
fn consume(w: Wire) { require(w) }
""")

    def test_builtin_witness_rules(self):
        # The compiler supplies these witnesses for u32 without any impl.
        for trait, invalid in (
            ("BitwiseCopy", "String"),
            ("AnyBitPattern", "bool"),
            ("NoPadding", "Option[u32]"),
        ):
            with self.subTest(trait=trait):
                source = f"""
import std.mem.{{{trait}}}
fn require[T: {trait}](v: T) {{}}
"""
                self.check(source + "fn valid(v: u32) { require(v) }")
                output = self.check(
                    source + f"fn invalid(v: {invalid}) {{ require(v) }}", "E0210"
                )
                self.assertIn(trait, output)

    def test_witness_names_do_not_dispatch_to_custom_recipes(self):
        for trait, suffix in (
            ("BitwiseCopy", "bitwise_copy"),
            ("AnyBitPattern", "any_bit_pattern"),
            ("NoPadding", "no_padding"),
        ):
            with self.subTest(trait=trait):
                output = self.check(f"""
import std.derive.{{comptime_derive}}
@comptime_derive
trait {trait} {{ fn forged(self) -> bool }}
@comptime_derive
fn derive_{suffix}[T](value: T) -> bool {{ return true }}
@repr(.c)
@derive({trait})
struct Wire {{ word: u32 }}
fn probe(w: Wire) -> bool {{ return w.forged() }}
""", "E0201")
                self.assertIn("forged", output)

    def test_missing_layout_witnesses(self):
        for trait in ("BitwiseCopy", "AnyBitPattern", "NoPadding"):
            with self.subTest(trait=trait):
                self.check(f"""
import std.mem.{{{trait}}}
struct Wire {{ word: u32 }}
fn require[T: {trait}](v: T) {{}}
fn consume(w: Wire) {{ require(w) }}
""", "E0210")

    def test_custom_proto_comptime_error_diagnostic(self):
        output = self.check("""
import std.meta
import std.meta.{TypeKind}
import std.derive.{comptime_derive}

@annotation(targets: [.field])
pub struct proto { pub tag: i64 }

@comptime_derive
pub trait ProtoCheck { fn proto_ok(self) -> bool }

@comptime_derive
pub fn derive_proto_check[T](_v: T) -> bool {
    comptime if meta.kind[T]() == TypeKind.Struct {
        comptime for a in meta.fields[T]() {
            comptime for b in meta.fields[T]() {
                comptime if b.index > a.index && (a.attr_int("proto", "tag") ?? 0) == (b.attr_int("proto", "tag") ?? 0) {
                    meta.comptime_error("duplicate @proto tag on " + a.name + " and " + b.name)
                }
            }
        }
    }
    return true
}

@derive(ProtoCheck)
struct BadWire {
    @proto(tag: 5)
    pub first: i64,
    @proto(tag: 5)
    pub second: String,
}

fn probe(w: BadWire) -> bool { return w.proto_ok() }
""", "E0827")
        self.assertIn("duplicate @proto tag on first and second", output)

    def test_error_flat_status_provider_origin_span_and_custom_code(self):
        # Blocker 5: importing only ErrorStatus must not pull ErrorStatusProvider into scope.
        out1 = self.check("""
import std.err.{ErrorStatus}
@derive(Error)
struct MissingProvider { code: String, message: String, status: ErrorStatus }
""", "E0827")
        self.assertIn("ErrorStatusProvider", out1)

        # Blocker 7b: nested meta helper error must blame user file, not std/derive/error.kova.
        out2 = self.check("""
import std.bytes.{Bytes}
@derive(Error)
pub struct BadImportedKindErr { pub kind: Bytes, pub message: String }
""", "E0827")
        self.assertNotIn("std/derive/error.kova", out2)

        # Blocker 7c: custom error_code must still validate missing message: String via error_message.
        out3 = self.check("""
@derive(Error)
pub struct CustomCodeNoMsg { pub code: String }
impl CustomCodeNoMsg {
    pub fn error_code(self) -> String { return self.code }
}
""", "E0827")
        self.assertIn("message: String", out3)

    def test_error_generic_from_distinct_and_single_diag(self):
        # Blocker 7a: distinct generic instantiations in @from must not collide.
        self.check("""
pub struct Wrap[T] { pub value: T }
@derive(Error)
pub enum GenericFromErr {
    @from
    @error("INT_WRAP", "int")
    IntWrap(Wrap[i64]),
    @from
    @error("STR_WRAP", "str")
    StrWrap(Wrap[String]),
}
fn probe() -> GenericFromErr {
    let a = GenericFromErr.from(Wrap[i64] { value: 1 })
    let _ = a.error_code()
    return GenericFromErr.from(Wrap[String] { value: "ok" })
}
""")
        # Blocker 7d: unresolved argument to overloaded T.from(...) must emit E0200 only once.
        out = self.check("""
@derive(Error)
pub enum MultiErr {
    @from
    @error("A", "a")
    A(i64),
    @from
    @error("B", "b")
    B(String),
}
fn bad() -> MultiErr { return MultiErr.from(nonexistent_var) }
""", "E0200")
        self.assertEqual(out.count("unresolved identifier `nonexistent_var`"), 1, out)

    def test_sql_bare_json_flag_unsigned_and_flatten_guards(self):
        # Blocker 6a + 6b: bare @sql(json) preserves field name; negative i64 into u64 fails cleanly.
        sql_prelude = """
import std.collections.{Vec}
import std.json.{JsonBuilder, JsonCursor, JsonDecodeErr}

pub enum SqlValue { Null, Int(i64), Text(String) }
pub enum ScanErr { InvalidValue, MissingColumn(String), AmbiguousColumn(String) }
pub struct SqlRowField { pub name: String, pub nullable: bool }
pub trait SqlRowModel {
    fn sql_fields(mut fields: Vec[SqlRowField]) -> void
    @io
    fn sql_decode(columns: []i64, read: fn(i64) -> Result[SqlValue, ScanErr]) -> Result[Self, ScanErr]
}
impl i64 {
    pub fn scan_value(v: SqlValue) -> Result[i64, ScanErr] {
        return match v { SqlValue.Int(n) => Ok(n), _ => Err(ScanErr.InvalidValue) }
    }
}
impl String {
    pub fn scan_value(v: SqlValue) -> Result[String, ScanErr] {
        return match v { SqlValue.Text(s) => Ok(s), _ => Err(ScanErr.InvalidValue) }
    }
}
"""
        self.run_source(sql_prelude + """
@derive(Json)
pub struct Prefs { pub theme: String }

@derive(SqlRow)
pub struct AccountRow {
    @sql(json)
    pub prefs: Prefs,
    pub count: u64,
}

fn read_neg(idx: i64) -> Result[SqlValue, ScanErr] {
    if idx == 0 { return Ok(SqlValue.Text("{\\"theme\\":\\"dark\\"}")) }
    return Ok(SqlValue.Int(-1))
}

fn read_pos(idx: i64) -> Result[SqlValue, ScanErr] {
    if idx == 0 { return Ok(SqlValue.Text("{\\"theme\\":\\"dark\\"}")) }
    return Ok(SqlValue.Int(42))
}

@io
fn main() {
    let mut fields = Vec[SqlRowField].new()
    defer fields.drop()
    AccountRow.sql_fields(mut fields)
    assert_eq(fields.index_get(0).name, "prefs")
    assert_eq(fields.index_get(1).name, "count")
    let cols = [0, 1]
    match AccountRow.sql_decode(cols[0..2], read_neg) {
        Ok(_) => { assert(false) },
        Err(e) => { assert(e == ScanErr.InvalidValue) },
    }
    let ok = AccountRow.sql_decode(cols[0..2], read_pos) catch { assert(false); return }
    assert_eq(ok.prefs.theme, "dark")
    assert_eq(ok.count, 42)
}
""")
        # Nit 2: @sql(flatten: true) on non-struct or combined with rename emits E0827.
        self.check(sql_prelude + """
@derive(SqlRow)
pub struct BadFlat { @sql(flatten: true) pub x: i64 }
""", "E0827")
        self.check(sql_prelude + """
pub struct Sub { pub y: i64 }
@derive(SqlRow)
pub struct BadFlatCombo { @sql(flatten: true, name: "bad") pub s: Sub }
""", "E0827")

    def test_json_default_u128_alias_nested_clone_and_cmp_eq(self):
        self.run_source("""
import std.cmp.{Ordering}
import std.collections.{Vec}
import std.json.{JsonBuilder, JsonCursor, JsonDecodeErr}

@derive(PartialEq, Eq)
pub struct CmpPoint { pub x: i64, pub y: i64 }

@derive(Clone)
pub struct InnerVec { pub items: Vec[i64] }

@derive(Clone)
pub struct OuterVec { pub inner: InnerVec }

@derive(Json)
pub enum KindTag {
    @json(alias: "legacy_a")
    Alpha,
    Beta,
}

@derive(Json)
pub struct WideDto {
    @json(default: true)
    pub label: String,
    pub big: u128,
    pub neg: i128,
    pub tag: KindTag,
}

fn main() {
    assert(CmpPoint { x: 1, y: 2 } == CmpPoint { x: 1, y: 2 })
    let mut v = Vec[i64].new()
    v.push(7)
    let o = OuterVec { inner: InnerVec { items: move v } }
    let o2 = o.clone()
    assert_eq(o2.inner.items.index_get(0), 7)
    o.inner.items.drop()
    o2.inner.items.drop()

    let w = WideDto {
        label: "hi",
        big: 18446744073709551617,
        neg: -18446744073709551617,
        tag: KindTag.Alpha,
    }
    assert_eq(w.to_json(), "{\\"label\\":\\"hi\\",\\"big\\":18446744073709551617,\\"neg\\":-18446744073709551617,\\"tag\\":\\"Alpha\\"}")
    let d = WideDto.from_json_typed("{\\"big\\":18446744073709551617,\\"neg\\":-18446744073709551617,\\"tag\\":\\"legacy_a\\"}") catch {
        assert(false)
        return
    }
    assert_eq(d.label, "")
    assert(d.big == 18446744073709551617)
    assert(d.neg == -18446744073709551617)
    assert(d.tag == KindTag.Alpha)
}
""")

    def test_nested_generic_json_upstream_import_isolation_and_deprecated_from(self):
        # Round-2 B1: nested generic @derive(Json) structs & enums decode cleanly via T.decode_json.
        self.run_source("""
import std.collections.{Vec}
import std.json.{JsonBuilder, JsonCursor, JsonDecodeErr}

@derive(Json)
pub struct Inner[T] { pub v: T }

@derive(Json)
pub struct Outer[T] { pub inner: Inner[T] }

@derive(Json)
pub struct Boxed[T] { pub item: T }

@derive(Json)
pub struct Holder { pub boxed: Boxed[String] }

@derive(Json)
pub struct ListDto { pub items: Vec[Boxed[i64]] }

@derive(Json)
pub enum Maybe[T] { Empty, Just(T) }

@derive(Json)
pub struct Pair[A, B] { pub left: A, pub right: B }

fn main() {
    let o = Outer[i64].from_json_typed("{\\"inner\\":{\\"v\\":42}}") catch { assert(false); return }
    assert_eq(o.inner.v, 42)
    let h = Holder.from_json_typed("{\\"boxed\\":{\\"item\\":\\"hi\\"}}") catch { assert(false); return }
    assert_eq(h.boxed.item, "hi")
    let ld = ListDto.from_json_typed("{\\"items\\":[{\\"item\\":7},{\\"item\\":9}]}") catch { assert(false); return }
    defer ld.items.drop()
    assert_eq(ld.items.len(), 2)
    assert_eq(ld.items.index_get(1).item, 9)
    let p = Pair[Maybe[i64], String].from_json_typed("{\\"left\\":[\\"Just\\",13],\\"right\\":\\"ok\\"}") catch { assert(false); return }
    assert_eq(p.right, "ok")
    match p.left {
        Maybe.Just(x) => { assert_eq(x, 13) },
        Maybe.Empty => { assert(false) },
    }
}
""")
        # Round-2 B2: upstream std.io (which imports std.err) must NOT leak ErrorStatusProvider into current package.
        out_leak = self.check("""
import std.io
import std.err.{ErrorStatus}
@derive(Error)
pub struct LeakStatusErr { pub code: String, pub message: String, pub status: ErrorStatus }
""", "E0827")
        self.assertIn("ErrorStatusProvider", out_leak)

        # Round-2 B3: @deprecated warning inside overloaded T.from(arg) must not crash codegen or duplicate W0911.
        dep_src = """
@deprecated(reason: "old")
fn old_num() -> i64 { return 42 }

@derive(Error)
pub enum MultiErr {
    @from
    @error("a", "num={0}")
    A(i64),
    @from
    @error("b", "str={0}")
    B(String),
}
"""
        out_warn = self.check(dep_src + """
fn probe() -> String { return MultiErr.from(old_num()).error_message() }
""")
        self.assertEqual(out_warn.count("W0911"), 1, out_warn)
        self.run_source(dep_src + """
fn main() {
    let e = MultiErr.from(old_num())
    assert_eq(e.error_message(), "num=42")
}
""")

    def test_multipkg_trait_in_scope_no_upstream_tr_pkg_clobber(self):
        # Round-3 B1 Repro 1: multi-pkg workspace importing helper traits + std.err.ErrorStatusProvider must pass.
        ws1 = self.work / "ws_valid_status"
        (ws1 / "helper").mkdir(parents=True)
        (ws1 / "kova.toml").write_text('[package]\nname = "main"\nversion = "0.1.0"\n', encoding="utf-8")
        (ws1 / "helper" / "helper.kova").write_text(
            "package helper\n"
            "import std.cmp.{Eq}\n"
            "import std.fmt.{Display}\n"
            "import std.io\n"
            "pub trait MyTrait0 { fn f0(self) -> i64 }\n"
            "pub trait MyTrait1 { fn f1(self) -> i64 }\n"
            "pub fn hval() -> i64 { return 7 }\n",
            encoding="utf-8",
        )
        main1 = ws1 / "main.kova"
        main1.write_text(
            "package main\n"
            "import std.err.{ErrorStatus, ErrorStatusProvider}\n"
            "import std.cmp.{Eq}\n"
            "import helper.{hval, MyTrait0, MyTrait1}\n"
            "@derive(Error)\n"
            "pub struct ValidStatusErr { pub code: String, pub message: String, pub status: ErrorStatus }\n"
            "fn main() {\n"
            "    let e = ValidStatusErr { code: \"c\", message: \"m\", status: ErrorStatus.Permanent }\n"
            "    let _ = e.error_status()\n"
            "    assert_eq(hval(), 7)\n"
            "}\n",
            encoding="utf-8",
        )
        p1 = subprocess.run([KOVA, "run", main1], cwd=ws1, env=self.env, capture_output=True, text=True, timeout=240, encoding="utf-8")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)

        # Round-3 B1 Repro 2: upstream helper importing pkg_a.SecretTrait must NOT spoof meta.trait_in_scope("pkg_a.SecretTrait").
        ws2 = self.work / "ws_no_spoof"
        (ws2 / "pkg_a").mkdir(parents=True)
        (ws2 / "helper").mkdir(parents=True)
        (ws2 / "kova.toml").write_text('[package]\nname = "main"\nversion = "0.1.0"\n', encoding="utf-8")
        (ws2 / "pkg_a" / "a.kova").write_text(
            "package pkg_a\n"
            "pub trait SecretTrait { fn f(self) -> i64 }\n"
            "pub fn a_val() -> i64 { return 1 }\n",
            encoding="utf-8",
        )
        (ws2 / "helper" / "helper.kova").write_text(
            "package helper\n"
            "import pkg_a.{SecretTrait, a_val}\n"
            "pub fn hval() -> i64 { return a_val() }\n",
            encoding="utf-8",
        )
        main2 = ws2 / "main.kova"
        main2.write_text(
            "package main\n"
            "import helper.{hval}\n"
            "import std.meta\n"
            "pub trait SecretTrait { fn f(self) -> i64 }\n"
            "fn main() {\n"
            "    assert(!meta.trait_in_scope(\"pkg_a.SecretTrait\"))\n"
            "    assert(meta.trait_in_scope(\"SecretTrait\"))\n"
            "    assert(meta.trait_in_scope(\"main.SecretTrait\"))\n"
            "    assert_eq(hval(), 1)\n"
            "}\n",
            encoding="utf-8",
        )
        p2 = subprocess.run([KOVA, "run", main2], cwd=ws2, env=self.env, capture_output=True, text=True, timeout=240, encoding="utf-8")
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)


if __name__ == "__main__":
    unittest.main()
