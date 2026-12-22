"""Exercise v0.4.7 borrow and layout rules through the compiler CLI."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class SliceEscapeAndAlignTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-v047-p0-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def test_string_bytes_place(self):
        source = self.kova.source("place.kova", """
@no_alloc
fn verify(text: String) {
    let a = text.as_bytes()
    let b = text.as_bytes()
    assert(a.len() == text.len())
    assert(builtin.addr(a.as_ptr()) == builtin.addr(b.as_ptr()))
    assert(a[0] == 97)
}
fn main() -> i64 {
    verify("abc")
    verify("abcdefghijkl")
    verify("abcdefghijklm")
    return 0
}
""")
        self.kova.run("run", source)

    def test_string_bytes_direct_escape(self):
        for expression in ('text.as_bytes()', '"abc".as_bytes()'):
            with self.subTest(expression=expression):
                source = self.kova.source("escape.kova", f"""
fn leak(text: String) -> []u8 {{ return {expression} }}
""")
                self.assertIn("E0712", [d["code"] for d in self.kova.diagnostics(source)])

    def test_open_string_slice_escape(self):
        for bounds in ("1..", ".."):
            with self.subTest(bounds=bounds):
                source = self.kova.source("open.kova", f"""
fn leak() -> []u8 {{
    let s = "abc"
    return s.as_bytes()[{bounds}]
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_mutable_call_result_escape(self):
        for ty, result in (("[]u8", "input"), ("Wrap", "Wrap { data: input }")):
            with self.subTest(ty=ty):
                source = self.kova.source("result.kova", f"""
struct Wrap {{ data: []u8 }}
fn pass_through(mut count: i64, input: []u8) -> {ty} {{
    count += 1
    return {result}
}}
fn leak() -> {ty} {{
    let mut count = 0
    let s = "abc"
    return pass_through(mut count, s.as_bytes())
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_mutable_writeback_escape(self):
        for body in ("""
    if true {
        let s = "abc"
        stash(mut dest, s.as_bytes())
    }
""", """
    let s = "abc"
    stash(mut dest, s.as_bytes())
    return dest
"""):
            with self.subTest(body=body):
                result = " -> []u8" if "return" in body else ""
                source = self.kova.source("writeback.kova", f"""
fn stash(mut out: []u8, input: []u8) {{ out = input }}
fn leak(initial: []u8){result} {{
    let mut dest = initial
    {body}
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_mutable_writeback_through_managed_reference_cannot_escape(self):
        for target in ("r.data", "r.child.data"):
            with self.subTest(target=target):
                source = self.kova.source("managed_writeback.kova", f"""\
struct Child {{ data: []u8 }}
struct Wrap {{ data: []u8, child: Child }}
fn stash(mut out: []u8, input: []u8) {{ out = input }}
fn leak(target: ref mut Wrap) {{
    let mut r = target
    let s = "abc"
    stash(mut {target}, s.as_bytes())
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_mutable_writeback_to_local_field_can_borrow_locally(self):
        source = self.kova.source("local_writeback.kova", """\
struct Wrap { data: []u8 }
fn stash(mut out: []u8, input: []u8) { out = input }
fn use_locally(initial: []u8) -> u8 {
    let s = "abc"
    let mut local = Wrap { data: initial }
    stash(mut local.data, s.as_bytes())
    return local.data[0]
}
""")
        self.kova.run("check", source)

    def test_aggregate_string_slice_escape(self):
        for ty, value in (("[2][]u8", "[s.as_bytes(); 2]"),
                          ("Packet", "Packet.Data { bytes: s.as_bytes() }")):
            with self.subTest(ty=ty):
                source = self.kova.source("aggregate.kova", f"""
enum Packet {{ Data {{ bytes: []u8 }} }}
fn leak() -> {ty} {{
    let s = "abc"
    return {value}
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_stack_slice_cannot_escape_inside_struct(self):
        for expression in ("return Wrap { s: items[..] }", "Wrap { s: items[..] }"):
            with self.subTest(expression=expression):
                source = self.kova.source("stack_slice.kova", f"""\
struct Wrap {{ s: []u8 }}
fn leak() -> Wrap {{
    let items: [2]u8 = [1, 2]
    {expression}
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_struct_parameters_cannot_launder_borrows(self):
        for field_type in ("[]u8", "ref Entry"):
            with self.subTest(field_type=field_type):
                source = self.kova.source("borrowed_parameter.kova", f"""\
struct Entry {{ value: i64 }}
struct Wrap {{ item: Option[{field_type}] }}
fn leak(input: Wrap) -> Option[Wrap] {{ Some(input) }}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_struct_slice_can_be_read_locally(self):
        source = self.kova.source("local_slice.kova", """\
struct Wrap { s: []u8 }
fn copy_first(input: Wrap) -> u8 { input.s[0] }
fn main() -> i64 {
    let items: [2]u8 = [1, 2]
    let wrapped = Wrap { s: items[..] }
    assert(copy_first(wrapped) == 1)
    return 0
}
""")
        self.kova.run("run", source)

    def test_struct_slice_cannot_be_stored_in_longer_lived_arena(self):
        source = self.kova.source("arena_slice.kova", """\
import std.mem.{ByteSize, ArenaMgr}

struct Wrap { s: []u8 }
fn store(arena: ArenaMgr) {
    let items: [2]u8 = [1, 2]
    let _ = new(arena) Wrap { s: items[..] }
}
""")
        self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_struct_parameter_cannot_outlive_call_in_caller_storage(self):
        for target, place in (("Holder", "target.w"), ("Wrap", "*target")):
            with self.subTest(place=place):
                source = self.kova.source("store_parameter.kova", f"""\
struct Wrap {{ s: []u8 }}
struct Holder {{ w: Wrap }}
fn stash(target: ref mut {target}, input: Wrap) {{ {place} = input }}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_borrowed_slice_cannot_be_stored_in_caller_slice(self):
        source = self.kova.source("store_indexed_parameter.kova", """\
struct Wrap { s: []u8 }
fn stash(out: []mut Wrap, s: []u8) { out[0] = Wrap { s: s } }
""")
        self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_conditional_arena_result_cannot_be_stored_in_caller_slice(self):
        source = self.kova.source("store_indexed_arena_result.kova", """\
import std.bytes.{BytesErr}
import std.mem.{ByteSize, ArenaMgr}

fn stash(out: []mut Result[Bytes, BytesErr]) {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    with (mem: scratch) { out[0] = Bytes.from_str("arena") }
}
""")
        self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0707"])

    def test_custom_manager_adapter_cannot_escape_through_parameter(self):
        source = self.kova.source("adapter_escape.kova", """\
import std.mem.{ByteSize, MemManager, QuotaArenaMgr}
import std.collections.{Vec}

fn escape(mgr: QuotaArenaMgr) -> Vec[i64] {
    return with (mem: mgr) { Vec[i64].new() }
}
""")
        self.assertIn("E0707", [d["code"] for d in self.kova.diagnostics(source)])

    def test_borrowed_slice_can_be_stored_in_local_array(self):
        source = self.kova.source("store_local_array.kova", """\
struct Wrap { s: []u8 }
fn use_locally(s: []u8) -> u8 {
    let mut items: [1]Wrap = [Wrap { s: s }]
    items[0] = Wrap { s: s }
    return items[0].s[0]
}
""")
        self.kova.run("check", source)

    def test_repr_alignment_controls_layout(self):
        source = self.kova.source("repr_alignment.kova", """\
import std.meta

@repr(align: 64)
struct Aligned { value: u8 }

@repr(.c, align: 64)
struct CAligned { value: u8 }

@repr(align: 64, .c)
struct CAlignedReversed { value: u8 }

@repr(align: 2)
struct NaturallyAligned { value: i64 }

@repr(align: 1)
struct MinAligned { value: u8 }

@repr(.c, align: 4096)
struct MaxAligned { value: u8 }

@repr(.c)
struct FieldAligned {
    prefix: u8,
    @repr(align: 64)
    value: u8,
}

fn main() -> i64 {
    assert_eq(std.meta.align_of[Aligned](), 64)
    assert_eq(std.meta.align_of[CAligned](), 64)
    assert_eq(std.meta.align_of[CAlignedReversed](), 64)
    assert_eq(std.meta.align_of[NaturallyAligned](), 8)
    assert_eq(std.meta.align_of[MinAligned](), 1)
    assert_eq(std.meta.align_of[MaxAligned](), 4096)
    assert_eq(std.meta.align_of[FieldAligned](), 64)
    assert_eq(builtin.size_of[Aligned](), 64)
    assert_eq(builtin.size_of[CAligned](), 64)
    assert_eq(builtin.size_of[CAlignedReversed](), 64)
    assert_eq(builtin.size_of[MinAligned](), 1)
    assert_eq(builtin.size_of[MaxAligned](), 4096)
    assert_eq(builtin.size_of[FieldAligned](), 128)
    assert_eq(builtin.size_of[[2]Aligned](), 128)
    let value = FieldAligned { prefix: 11, value: 31 }
    assert(value.prefix + value.value == 42)
    return 0
}
""")
        self.kova.run("run", source)

    def test_overaligned_tag_cannot_derive_no_padding(self):
        source = self.kova.source("padded_tag.kova", """
@repr(.u8, align: 8)
@derive(NoPadding)
enum PaddedTag { First, Second }
""")
        diagnostics = self.kova.diagnostics(source)
        self.assertEqual([d["code"] for d in diagnostics], ["E0946"])
        self.assertIn("padding", diagnostics[0]["message"])

    def test_invalid_alignment_reports_e0816(self):
        for alignment in ("0", "3", "8192", "-8", '"64"'):
            with self.subTest(alignment=alignment):
                source = self.kova.source("invalid_alignment.kova", f"""\
@repr(align: {alignment})
struct Aligned {{ value: i64 }}
""")
                diagnostics = self.kova.diagnostics(source)
                self.assertEqual([d["code"] for d in diagnostics], ["E0816"])
                self.assertIn("power of two", diagnostics[0]["message"])

    def test_legacy_align_has_migration_diagnostic(self):
        source = self.kova.source("legacy_align.kova", "@align(64)\nstruct Aligned { value: u8 }\n")
        diagnostics = self.kova.diagnostics(source)
        self.assertEqual([d["code"] for d in diagnostics], ["E0920"])
        self.assertIn("@repr(align: 64)", diagnostics[0]["message"])

    def test_bindgen_emits_public_alignment_syntax(self):
        header = self.kova.source("aligned.h", """\
struct C11Field { char prefix; _Alignas(64) char value; };
struct GNUField { char prefix; char value __attribute__((aligned(64))); };
struct __attribute__((aligned(64))) GNURecord { char value; };
""")
        self.kova.run("bindgen", header, "-o", "bindings.kova")
        generated = (self.kova.directory / "bindings.kova").read_text(encoding="utf-8")
        self.assertEqual(generated.count("@repr(align: 64)"), 2, generated)
        self.assertIn("@repr(.c, align: 64)\npub struct GNURecord", generated)
        self.kova.run("check", "bindings.kova")
        source = self.kova.source("generated_layout.kova", "import std.meta\n\n" + generated + """\
fn main() -> i64 {
    assert_eq(std.meta.align_of[C11Field](), 64)
    assert_eq(std.meta.align_of[GNUField](), 64)
    assert_eq(std.meta.align_of[GNURecord](), 64)
    assert_eq(builtin.size_of[C11Field](), 128)
    assert_eq(builtin.size_of[GNUField](), 128)
    assert_eq(builtin.size_of[GNURecord](), 64)
    return 0
}
""")
        self.kova.run("run", source)
