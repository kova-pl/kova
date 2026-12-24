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

    def test_kova_suites(self):
        for suite, count in (("all_recipes", 5), ("extensible_custom_derive", 2),
                             ("meta_primitives", 3), ("json_policy", 2),
                             ("binary_frames", 1), ("reflection_counts", 1),
                             ("none_default", 1)):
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
@derive(Eq)
struct Cycle {{ {fields} }}
struct Link {{ back: Cycle }}
""", "E0826")

    def test_inline_container_cycles(self):
        for name in ("Box", "Vec", "DomainVec"):
            with self.subTest(name=name):
                self.check(f"""
import std.derive.{{derive_eq}}
struct {name}[T] {{ value: T }}
@derive(Eq)
struct Cycle {{ next: {name}[Cycle] }}
""", "E0826")

    def test_vec_indirection(self):
        self.check("""
import std.collections.{Vec}
import std.derive.{derive_eq}
@derive(Eq)
struct Node { children: Vec[Node] }
""")

    def test_member_bounds(self):
        for args in ("Missing, Member", "Member, Missing"):
            with self.subTest(args=args):
                output = self.check(f"""
import std.derive.{{Ord, Ordering, derive_ord}}
struct Missing {{ id: i64 }}
@derive(Ord)
struct Member {{ id: i64 }}
@derive(Ord)
struct Pair[A, B] {{ a: A, b: B }}
fn compare(p: Pair[{args}]) -> Ordering {{ return p.cmp(p) }}
""", "E0210")
                self.assertIn("Missing", output)
                self.assertIn("Ord", output)

    def test_eq_member_bound(self):
        # Give the prelude recipe a nominal trait for bound checking.
        output = self.check("""
import std.derive.{derive_eq}
trait Eq { fn eq(self, other: Self) -> bool }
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


if __name__ == "__main__":
    unittest.main()
