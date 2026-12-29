"""RFC0033 acceptance tests at the compiler CLI boundary."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class DeriveAspectDecodeTest(unittest.TestCase):
    def invoke(self, path, *args, mode="compat", status=0, query_check=False):
        result = subprocess.run(
            [os.environ["KOVA_BIN"], *args, str(path)], cwd=path.parent,
            env={**os.environ, "KOVA_ASPECT_MODE": mode, "KOVA_QUERY_CHECK": "1" if query_check else "0"},
            text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=120,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def compile(self, source, *args, **options):
        with tempfile.TemporaryDirectory(prefix="kova-rfc0033-") as tmp:
            path = Path(tmp) / "main.kova"
            path.write_text(source, encoding="utf-8", newline="\n")
            return self.invoke(path, *args, **options)

    def test_aspect_compat_and_strict(self):
        source = (ROOT / "tests/conformance/comptime_hof_aspect_modal_effects.kova").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="kova-rfc0033-aspect-mode-") as tmp:
            path = Path(tmp) / "main.kova"
            path.write_text(source, encoding="utf-8", newline="\n")
            self.invoke(path, "run")
            strict = self.invoke(path, "run", mode="strict", status=1)
            self.assertIn("unmigrated behavioral @aspect", strict)

    def test_multiple_hooks_preserve_order_and_preview(self):
        source = """\
@pure
comptime fn stage(factor: i64) -> ComptimeClosure {
    return static_closure(update, factor)
}
fn update(factor: i64, mut number: i64) { number = number * 10 + factor }
@aspect(stage(2))
@aspect(stage(3))
fn work(mut number: i64) { number += 1 }
fn main() { let mut n = 1; work(mut n); assert_eq(n, 124) }
"""
        self.compile(source, "run")
        preview = self.compile(source, "check", mode="preview")
        first = preview.index("update(2, mut number)")
        self.assertGreater(preview.index("update(3, mut number)"), first)

    def test_query_check_preserves_client_aspect_mode(self):
        path = ROOT / "tests/conformance/comptime_hof_aspect_modal_effects.kova"
        for mode, status, diagnostic in (
            ("preview", 0, "W0812"),
            ("strict", 1, "unmigrated behavioral @aspect"),
        ):
            with self.subTest(mode=mode):
                args = ("check", "--format=json")
                normal = self.invoke(path, *args, mode=mode, status=status)
                query = self.invoke(path, *args, mode=mode, status=status, query_check=True)
                self.assertIn(diagnostic, query)
                self.assertEqual(json.loads(query), json.loads(normal))

    def test_user_comptime_closure_type_is_ordinary(self):
        self.compile("""
struct ComptimeClosure { n: i64 }
comptime fn build() -> ComptimeClosure { return ComptimeClosure { n: 5 } }
fn main() { assert_eq(build().n, 5) }
""", "run")

    def test_factory_parameter_cannot_shadow_hook(self):
        source = """
fn hook() {}
@pure
comptime fn stage(hook: i64) -> ComptimeClosure { return static_closure(hook) }
@aspect(stage(1))
fn work() {}
"""
        for mode in ("compat", "preview"):
            with self.subTest(mode=mode):
                result = self.compile(source, "check", mode=mode, status=1)
                self.assertIn("factory parameter shadows the hook", result)

    def test_strict_validates_aspect_on_factory(self):
        result = self.compile("""
fn hook() {}
@pure
@aspect(stage())
comptime fn stage() -> ComptimeClosure { return static_closure(hook) }
""", "check", mode="strict", status=1)
        self.assertIn("unmigrated behavioral @aspect", result)

    def test_unsupported_aspect_fails_closed(self):
        source = """\
@pure
comptime fn stage() -> ComptimeClosure { return static_closure(update) }
fn update() -> Result[void, String] { return Err("stop") }
@aspect(stage())
fn work() {}
"""
        result = self.compile(source, "check", mode="preview", status=1)
        self.assertIn("manual migration", result)
        self.assertNotIn("insert as the first statement", result)

    def test_hook_runs_between_argument_evaluation_and_body_cleanup(self):
        out = self.compile('''
fn hook() { println("hook") }
@pure
comptime fn stage() -> ComptimeClosure { return static_closure(hook) }
fn argument() -> i64 { println("argument"); return 3 }
@aspect(stage())
fn work(n: i64) -> Result[i64, String] {
    defer println("cleanup")
    println("body")
    if n == 3 { return Err("rejected") }
    return Ok(n)
}
fn main() {
    let _ = work(argument()) catch { println("caught"); return }
    assert(false)
}
''', "run")
        self.assertEqual(out.splitlines(), ["argument", "hook", "body", "cleanup", "caught"])

    def test_hook_effects_are_checked_on_the_decorated_function(self):
        result = self.compile('''
extern "C" fn keel_coro_yield()
fn hook() { unsafe { keel_coro_yield() } }
@pure
comptime fn stage() -> ComptimeClosure { return static_closure(hook) }
@aspect(stage())
@no_suspend
fn work() {}
''', "check", status=1)
        self.assertIn("E0971", result)
        self.assertIn("work -> hook", result)

    def test_duplicate_impl_is_rejected(self):
        source = """\
import std.cmp.{PartialEq}

@derive(PartialEq)
struct Key { n: i64 }
impl PartialEq for Key { fn eq(self, rhs: Key) -> bool { return false } }
"""
        result = self.compile(source, "check", status=1)
        self.assertIn("E0721", result)
        self.assertIn("duplicate implementation", result)

    def test_native_json_recipe_does_not_rebind_to_local_function(self):
        self.compile(r'''
import std.json.{JsonBuilder, JsonCursor, JsonDecodeErr}
fn derive_json_to_string[T](value: T) -> String { return "wrong" }
@derive(Json)
struct Row { pub n: i64 }
fn main() {
    assert_eq(derive_json_to_string[i64](3), "wrong")
    assert_eq(Row { n: 3 }.to_json(), "{\"n\":3}")
}
''', "run")

    def test_copy_cannot_be_derived_from_same_named_clone(self):
        result = self.compile('''
@comptime_derive
trait Copy { fn clone(self) -> Self { return self } }
@derive(Copy)
struct Row { n: i64 }
''', "check", status=1)
        self.assertIn("cannot grant Copy", result)

    def test_derived_body_must_keep_trait_effect_contract(self):
        result = self.compile('''
import std.derive.{comptime_derive}
@comptime_derive
trait Describe { @no_alloc fn describe(self, number: i64) -> String }
@comptime_derive
fn derive_describe[T](value: T, number: i64) -> String { return f"allocate {number}" }
@derive(Describe)
struct Row { n: i64 }
fn main() { let _ = Row { n: 3 }.describe(10) }
''', "check", status=1)
        self.assertRegex(result, r"E0219|E0724")

    def test_derive_cannot_use_undeclared_comptime_read(self):
        result = self.compile('''
extern "C" fn getenv(name: String) -> String
fn read_host() -> bool { return unsafe { getenv("UNDECLARED") } != "" }
trait Recipe {
    fn number(self) -> i64 {
        comptime if read_host() { return 1 }
        return 0
    }
}
@derive(Recipe)
struct Subject { n: i64 }
''', "check", status=1)
        self.assertIn("only declared metadata and constants", result)

    def test_derive_expansion_budget(self):
        fields = "\n".join(f"    f{i}: i64," for i in range(80))
        result = self.compile('''
import std.meta
trait Recipe {
    fn number(self) -> i64 {
        comptime for a in meta.fields[Self]() {
            comptime for b in meta.fields[Self]() { assert(true) }
        }
        return 0
    }
}
@derive(Recipe)
struct Subject {
''' + fields + "\n}\n", "check", status=1)
        self.assertIn("expansion exceeded its comptime budget", result)

    def test_default_cannot_bypass_checked_constructor(self):
        source = """\
import std.derive.{Default}
@derive(Default)
struct Positive { n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Positive { n: n })
    }
}
fn main() { let _ = Positive.default() }
"""
        result = self.compile(source, "check", status=1)
        self.assertIn("cannot prove a valid default", result)

    def test_inherent_default_does_not_authorize_checked_derive(self):
        source = '''
import std.derive.{Default}
@derive(Default)
struct Positive { n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Positive { n: n })
    }
    fn default() -> Positive { return Positive { n: 1 } }
}
fn main() { let _ = Positive.default() }
'''
        result = self.compile(source, "check", status=1)
        self.assertIn("E0827", result)
        self.assertIn("cannot prove a valid default", result)

    def test_codec_cannot_bypass_checked_constructor(self):
        source = r"""
import std.derive.{Codec}
@derive(Codec)
struct Positive { n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Positive { n: n })
    }
}
fn main() { let _ = Positive.decode_json("{\"n\":0}") }
"""
        result = self.compile(source, "check", status=1)
        self.assertIn("checked decoder", result)

    def test_checked_json_roundtrip_and_decode_comparisons(self):
        source = (ROOT / "tests/cli/rfc0033_checked_decode.kova").read_text(encoding="utf-8")
        self.compile(source, "run")

    def test_generic_default_rejects_checked_nested_payload(self):
        source = '''
import std.derive.{derive_default}
struct Positive { pub n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Positive { n: n })
    }
}
fn main() { let _ = derive_default[Result[Positive, String]]() }
'''
        for target in ("Result[Positive, String]", "Positive"):
            with self.subTest(target=target):
                result = self.compile(source.replace("Result[Positive, String]]()", target + "]()"), "check", status=1)
                self.assertIn("E0210", result)
                self.assertIn(target.split("[")[0], result)
                self.assertIn("Default", result)

    def test_result_has_no_generic_default(self):
        source = '''
import std.derive.{derive_default}
fn main() { let _ = derive_default[Result[i64, String]]() }
'''
        result = self.compile(source, "check", status=1)
        self.assertIn("E0210", result)
        self.assertIn("Result[i64,String]", result)
        self.assertIn("Default", result)

    def test_checked_constructor_only_guards_its_impl_head(self):
        domain = """
import std.derive.{Default}
pub struct Value[T] { pub n: T }
impl Value[i64] {
    fn try_new(n: i64) -> Result[Value[i64], String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Value[i64] { n: n })
    }
}
impl Default for Value[bool] {
    fn default() -> Self { return Value[bool] { n: false } }
}
"""
        imports = "import std.derive.{derive_default}\n"
        valid = "fn main() { assert(!derive_default[Value[bool]]().n) }\n"
        invalid = "fn main() { let _ = derive_default[Value[i64]]() }\n"
        self.compile(imports + domain + valid, "run")
        checked = self.compile(imports + domain + invalid, "check", status=1)
        self.assertIn("Value[i64]", checked)
        self.assertIn("E0210", checked)
        with tempfile.TemporaryDirectory(prefix="kova-rfc0033-specialized-head-") as tmp:
            root = Path(tmp)
            (root / "mod.kova").write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8", newline="\n")
            (root / "domain.kova").write_text("package domain\n" + domain, encoding="utf-8", newline="\n")
            main = root / "main.kova"
            header = "package app\nimport domain.{Value}\n" + imports
            main.write_text(header + valid, encoding="utf-8", newline="\n")
            self.invoke(root, "check")
            main.write_text(header + invalid, encoding="utf-8", newline="\n")
            checked = self.invoke(root, "check", status=1)
            self.assertIn("Value[i64]", checked)
            self.assertIn("E0210", checked)

    def test_custom_clone_recipe_can_use_checked_constructor(self):
        self.compile("""
import std.derive.{comptime_derive}
@comptime_derive
trait Clone {
    fn clone(self) -> Result[Self, String] { return Self.try_new(self.n) }
}
@derive(Clone)
struct Positive { n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Positive { n: n })
    }
}
fn main() {
    let original = Positive.try_new(5) catch { assert(false); return }
    let cloned = original.clone() catch { assert(false); return }
    assert_eq(cloned.n, 5)
}
""", "run")

    def test_first_variant_is_no_default_proof_for_checked_enum(self):
        result = self.compile('''
import std.derive.{Default, derive_default}
@derive(Default)
enum Mode { Reserved, @default Active }
impl Mode {
    fn try_new(active: bool) -> Result[Mode, String] {
        if !active { return Err("reserved") }
        return Ok(Mode.Active)
    }
}
fn main() { let _ = derive_default[Mode]() }
''', "check", status=1)
        self.assertIn("checked constructor", result)

    def test_json_default_metadata_cannot_construct_domain(self):
        source = (ROOT / "tests/cli/rfc0033_checked_decode.kova").read_text(encoding="utf-8")
        source = source.replace('@json(decoder: "decode_field")', '@json(decoder: "decode_field", default: true)')
        result = self.compile(source, "check", status=1)
        self.assertIn("E0210", result)
        self.assertIn("Positive", result)
        self.assertIn("Default", result)

    def test_clone_checks_payloads_after_first_variant(self):
        result = self.compile('''
@unique
struct Handle { n: i64 }
impl Handle { fn clone(self) -> i64 { return self.n } }
@derive(Clone)
enum Job { Idle, Busy(Handle) }
''', "check", status=1)
        self.assertIn("cannot derive `Clone`", result)

    def test_sql_row_adapter_refuses_checked_target(self):
        source = '''
@derive(SqlRow)
struct Positive { pub n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("not positive") }
        return Ok(Positive { n: n })
    }
}
'''
        self.assertIn("checked decoder adapter", self.compile(source, "check", status=1))

    def test_custom_marker_recipe_registers_an_impl(self):
        self.compile('''
import std.derive.{comptime_derive}
@comptime_derive
trait Marker {}
@derive(Marker)
struct Subject { value: i64 }
fn require_marker[T: Marker](value: T) -> void {}
fn main() -> void { require_marker[Subject](Subject { value: 1 }) }
''', "check")

    def test_derive_read_set_and_invalidation(self):
        source = '''
import std.derive.{comptime_derive}
@comptime_derive
trait Recipe { fn number(self) -> i64 { return 7 } }
@derive(Recipe)
pub struct Subject { pub field: i64 }
fn main() -> i64 { return Subject { field: 1 }.number() }
'''
        report = json.loads(self.compile(source, "check", "--emit-sema-json"))
        exported = next(item for item in report["derived_declarations"] if item["name"] == "number")
        self.assertEqual(exported["owner_visibility"], "public")
        self.assertEqual(exported["requested_recipes"], "Recipe")
        self.assertTrue(exported["file"].endswith("main.kova"))
        self.assertGreater(exported["column"], 0)
        self.assertIn("field and variant types, defaults and metadata", exported["read_set"])
        with tempfile.TemporaryDirectory(prefix="kova-rfc0033-invalidate-") as tmp:
            path = Path(tmp) / "main.kova"
            for result in (7, 7, 9):
                path.write_text(source.replace("return 7", f"return {result}"), encoding="utf-8", newline="\n")
                run = subprocess.run([os.environ["KOVA_BIN"], "run", str(path)], cwd=tmp,
                                     capture_output=True, text=True, timeout=120, encoding="utf-8")
                self.assertEqual(run.returncode, result, run.stdout + run.stderr)


if __name__ == "__main__":
    if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
        os.environ["KOVA_BIN"] = str(Path(sys.argv.pop(1)).resolve())
    unittest.main()
