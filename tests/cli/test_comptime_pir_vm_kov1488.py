"""Declaration-time PIR, dependency cycles, and the comptime sandbox."""

import json
import re
import subprocess
import unittest

from test_direct_x86_64_pir_diff import CompilerTest, ROOT


class ComptimePirVM(CompilerTest):
    def source(self, name, source):
        path = self.directory / f"{name}.kova"
        path.write_text(source, encoding="utf-8")
        return path

    def reject(self, path, code, *messages):
        log = self.directory / "diagnostic.log"
        with log.open("wb") as output:
            result = subprocess.run(
                [self.compiler, "check", path], cwd=self.directory, env=self.env,
                stdout=output, stderr=subprocess.STDOUT, timeout=60, check=False,
            )
        diagnostic = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
        self.assertEqual(result.returncode, 1, diagnostic)
        self.assertIn(f"error[{code}]", diagnostic)
        for message in messages:
            self.assertIn(message, diagnostic)
        return diagnostic

    def test_struct_initializer_validation_matches_runtime(self):
        prefix = "struct Pair { x: i64, y: i64 }\nconst A: Pair = Pair { x: 1, y: 3 }\n"
        contexts = {
            "runtime": lambda expr: f"fn main() {{ let value = {expr} }}\n",
            "constant": lambda expr: f"const VALUE: Pair = {expr}\n",
            "comptime": lambda expr: f"fn main() {{ let value = comptime {{ {expr} }} }}\n",
        }
        for initializer, message in (
            ("x: 1, x: 2, y: 3", "duplicate field `x`"),
            ("..A, ..A", "duplicate struct spread"),
            ("..A, x: 2", "struct spread must be the last initializer item"),
        ):
            for context, wrap in contexts.items():
                with self.subTest(initializer=initializer, context=context):
                    path = self.source("invalid_struct", prefix + wrap(f"Pair {{ {initializer} }}"))
                    self.reject(path, "E0200", message)

        path = self.source("valid_struct", prefix + """\
const VALUE: Pair = Pair { x: 2, ..A }
fn main() -> i64 {
    let runtime = Pair { x: 2, ..A }
    let evaluated = comptime { Pair { x: 2, ..A } }
    assert_eq(runtime.x + runtime.y, 5)
    assert_eq(VALUE.x + VALUE.y, 5)
    assert_eq(evaluated.x + evaluated.y, 5)
    return 0
}
""")
        self.command(self.compiler, "run", path)

    def test_duplicate_struct_field_precedes_rhs_failure(self):
        fixture = self.source("duplicate_rhs", """\
struct Pair { x: i64, y: i64 }
const P: Pair = Pair { x: 1, x: 1 / 0 }
""")
        diagnostic = self.reject(fixture, "E0200", "duplicate field `x`", "duplicate_rhs.kova:2:30")
        self.assertNotIn("E0813", diagnostic)

    def test_values_annotations_and_forward_layout(self):
        fixture = ROOT / "tests/conformance/comptime_pir_vm_pure_fn_values.kova"
        self.command(self.compiler, "run", fixture)

    def test_option_coalescing_is_lazy_and_right_associative(self):
        fixture = self.source("option_coalescing", """\
comptime fn unwrap(value: Option[i64]) -> i64 { return value ?? (1 / 0) }
const PRESENT: i64 = unwrap(Some(11))
const LAZY: i64 = Some(7) ?? (1 / 0)
const CHAIN: i64 = None ?? Some(9) ?? (1 / 0)
const FALLBACK: i64 = None ?? None ?? 13
fn main() -> i64 {
    assert_eq(PRESENT, 11)
    assert_eq(LAZY, 7)
    assert_eq(CHAIN, 9)
    assert_eq(FALLBACK, 13)
    assert_eq(comptime { Some(3) ?? (1 / 0) }, 3)
    return 0
}
""")
        self.command(self.compiler, "run", fixture)

    def test_option_coalescing_evaluates_fallback_for_none(self):
        fixture = self.source("option_fallback_trap", """\
const VALUE: i64 = None ?? (1 / 0)
fn main() -> i64 { return VALUE }
""")
        self.reject(fixture, "E0813", "comptime division by zero")

    def test_option_coalescing_rejects_non_option_operands(self):
        for operand in ("7", "Ok(7)", "Err(7)"):
            with self.subTest(operand=operand):
                fixture = self.source("coalesce_non_option", f"const VALUE: i64 = {operand} ?? 9\n")
                self.reject(fixture, "E0202", "`??` requires an Option operand")

    def test_option_coalescing_consumes_skipped_descriptor_calls(self):
        fixture = self.source("skip_descriptor_calls", """\
@annotation(targets: [.field])
struct Flag { code: i64 }
struct Record {
    @Flag(code: 5)
    value: i64
}
comptime fn verify() -> i64 {
    for f in meta.fields(comptime Record) {
        let skipped = Some(true) ?? (f.has_attr("missing"))
        let absent: Option[bool] = None
        let evaluated = absent ?? (f.has_attr("Flag"))
        let code = Some(7) ?? ((f.attr[Flag]() ?? Flag { code: 0 }).code)
        if skipped && evaluated { return code }
    }
    return 0
}
const VALUE: i64 = verify()
fn main() -> i64 {
    assert_eq(VALUE, 7)
    return 0
}
""")
        self.command(self.compiler, "run", fixture)

    def test_option_coalescing_bounds_skipped_chain_depth(self):
        fixture = self.source(
            "deep_skipped_coalescing", "const VALUE: i64 = Some(1)" + " ?? None" * 4096 + " ?? 9\n"
        )
        self.reject(fixture, "E0813", "comptime recursion depth exceeded 64")

    def test_forward_layout_uses_its_own_type_environment(self):
        fixture = self.source("generic_layout", """\
struct T { number: i64 }
const ITEM: T = T { number: 3 }
comptime fn size[T]() -> i64 {
    let holder = Holder { value: ITEM }
    let extra: T = 1
    return holder.value.number + extra
}
struct Packet { bytes: [u8; size[i64]()] }
struct Holder { value: T }
fn main() -> i64 {
    let packet = Packet { bytes: [0; 4] }
    assert_eq(packet.bytes.len(), 4)
    let holder = Holder { value: T { number: 5 } }
    assert_eq(holder.value.number, 5)
    return 0
}
""")
        self.command(self.compiler, "run", fixture)

    def emit_bmeta(self, source, metadata):
        log = self.directory / "metadata.log"
        with metadata.open("wb") as output, log.open("wb") as errors:
            result = subprocess.run(
                [self.compiler, "check", source, "--emit-bmeta"],
                cwd=self.directory, env=self.env, stdout=output, stderr=errors,
                timeout=60, check=False,
            )
        if result.returncode:
            self.fail("\n".join(log.read_text(errors="replace").splitlines()[-80:]))
        return metadata.read_bytes()

    def emit_metadata(self, source, metadata):
        return self.emit_bmeta(source, metadata), metadata.with_suffix(".comptime").read_bytes()

    def test_cross_package_layout_and_metadata(self):
        source = self.source("sizing", """\
package sizing
pub comptime fn width(value: i64) -> i64 { return adjust(value) }
comptime fn adjust(value: i64) -> i64 { return value * 2 }
""")
        consumer = """\
package consumer
import sizing.{width}
struct Packet { bytes: [u8; width(4)] }
fn main() -> i64 {
    let value = Packet { bytes: [0; 8] }
    assert_eq(value.bytes.len(), 8)
    return 0
}
"""
        app = self.source("consumer", consumer)
        self.command(self.compiler, "run", app)
        metadata = source.with_suffix(".bmeta")
        first = self.emit_metadata(source, metadata)
        second = self.emit_metadata(source, self.directory / "repeated.bmeta")
        self.assertEqual(first, second)
        (self.directory / "repeated.bmeta").unlink()
        (self.directory / "repeated.comptime").unlink()
        source.unlink()
        self.command(self.compiler, "run", app)

    def test_mutable_reassignment_preserves_cached_constants(self):
        source = self.source("cached_constants", """\
package cached_constants
pub struct Box { value: i64 }
pub const BASE: [1]i64 = [1]
pub const BOX: Box = Box { value: 3 }
comptime fn modify() -> i64 {
    let mut x = BASE
    x = BASE
    x[0] = 2
    let mut box = BOX
    box = BOX
    box.value = 4
    return x[0] + box.value
}
pub const MODIFIED = modify()
fn main() -> i64 {
    assert_eq(MODIFIED, 6)
    assert_eq(BASE[0], 1)
    assert_eq(BOX.value, 3)
    return 0
}
""")
        baseline = self.source("baseline", """\
package cached_constants
pub struct Box { value: i64 }
pub const BASE: [1]i64 = [1]
pub const BOX: Box = Box { value: 3 }
""")
        original = self.emit_bmeta(baseline, baseline.with_suffix(".bmeta"))
        emitted = self.emit_bmeta(source, source.with_suffix(".bmeta"))
        constants = {entry["name"]: entry for entry in json.loads(emitted)["summary"]["consts"]}
        for entry in json.loads(original)["summary"]["consts"]:
            self.assertEqual(constants[entry["name"]], entry)
        self.command(self.compiler, "run", source)

    def test_dependency_cycles(self):
        cases = [
            ("direct_const", "const A = A\n", ("A",)),
            ("mutual_const", "const A = B\nconst B = A\n", ("A", "B")),
            ("mutual_alias", "type A = B\ntype B = A\n", ("A", "B")),
            ("direct_function", """\
comptime fn recur() -> i64 { return recur() }
const VALUE = recur()
""", ("recur",)),
            ("mutual_function", """\
comptime fn first() -> i64 { return second() }
comptime fn second() -> i64 { return first() }
const VALUE = first()
""", ("first", "second")),
            ("const_function", """\
const VALUE = answer()
comptime fn answer() -> i64 { return VALUE }
""", ("VALUE", "answer")),
            ("type_function", """\
struct Packet { bytes: [u8; make().bytes.len()] }
comptime fn make() -> Packet { return Packet { bytes: [0; 1] } }
""", ("Packet", "make")),
            ("annotation_function", """\
@annotation(targets: [.fn])
struct Timeout { duration: i64 }
comptime fn time() -> i64 { return time() }
@Timeout(time())
fn serve() {}
""", ("time",)),
        ]
        for name, source, members in cases:
            with self.subTest(name=name):
                fixture = self.source(name, source)
                self.reject(fixture, "E0810", "dependency cycle", " -> ", *members)

    def test_field_default_reports_dependency_cycle(self):
        fixture = self.source("default_cycle", """\
struct Holder { value: i64 = f() }
comptime fn f() -> i64 { return C }
const C = f()
""")
        diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".f -> ", ".C -> ")
        self.assertNotIn("error[E0804]", diagnostic)

    def test_long_constant_dependency_ring(self):
        length = 45
        fixture = self.source("constant_ring", "".join(
            f"const C{i} = C{(i + 1) % length} + 1\n" for i in range(length)
        ))
        diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".C44 -> ", ".C0")
        self.assertNotIn("error[E0813]", diagnostic)

    def test_long_short_circuit_constant_ring(self):
        length = 45
        for literal, operator in (("true", "&&"), ("false", "||")):
            with self.subTest(operator=operator):
                fixture = self.source("short_circuit_ring", "".join(
                    f"const C{i} = {literal} {operator} C{(i + 1) % length}\n"
                    for i in range(length)
                ))
                diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".C44 -> ", ".C0")
                self.assertNotIn("error[E0813]", diagnostic)

        fixture = self.source("short_circuit_skipped", """\
const A = false && B
const B = true || A
fn main() -> i64 { return 0 }
""")
        self.command(self.compiler, "check", fixture)

        fixture = self.source("long_short_circuit_skipped", "".join(
            f"const C{i} = true && C{i + 1}\n" for i in range(length - 1)
        ) + "const C44 = false && C0\n")
        diagnostic = self.reject(fixture, "E0813", "recursion depth")
        self.assertNotIn("error[E0810]", diagnostic)

    def test_long_mixed_short_circuit_constant_ring(self):
        length = 45
        fixture = self.source("mixed_short_circuit_ring", "".join(
            f"const C{i} = false && true || C{(i + 1) % length}\n"
            for i in range(length)
        ))
        diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".C44 -> ", ".C0")
        self.assertNotIn("error[E0813]", diagnostic)
        fixture = self.source("mixed_short_circuit_skipped", """\
const A = false && (true || B) || true
const B = A
fn main() -> i64 { return 0 }
""")
        self.command(self.compiler, "check", fixture)

    def test_long_type_alias_dependency_ring(self):
        length = 2048
        fixture = self.source("alias_ring", "".join(
            f"type A{i} = A{(i + 1) % length}\n" for i in range(length)
        ))
        diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".A2047 -> ", ".A0")
        self.assertNotIn("error[E0813]", diagnostic)

    def test_long_generic_type_alias_ring(self):
        length = 2048
        fixture = self.source("generic_alias_ring", "".join(
            f"type A{i}[T] = A{(i + 1) % length}[T]\n" for i in range(length)
        ) + "struct Use { value: A0[i64] }\n")
        diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".A2047 -> ", ".A0")
        self.assertNotIn("error[E0813]", diagnostic)

    def test_long_nested_generic_type_alias_ring(self):
        length = 200
        fixture = self.source("nested_generic_alias_ring", "struct Use { value: A0[i64] }\n" + "".join(
            f"type A{i}[T] = A{i + 1}[A{i + 2}[T]]\n" for i in range(length - 2)
        ) + "type A198[T] = A199[A0[T]]\ntype A199[T] = A0[T]\n")
        diagnostic = self.reject(fixture, "E0810", "dependency cycle", ".A199 -> ", ".A0")
        self.assertNotIn("error[E0813]", diagnostic)

    def test_scalar_call_frames_are_reused(self):
        def allocation_growth(iterations):
            fixture = self.source("scalar_calls", f"""\
comptime fn add(a: i64, b: i64) -> i64 {{ return a + b }}
comptime fn step(value: i64) -> i64 {{ return add(value, 2) }}
comptime fn repeat() -> i64 {{
    let mut value = 0
    for i in 0..{iterations} {{ value = step(value) }}
    return value
}}
const VALUE = repeat()
fn main() -> i64 {{
    assert_eq(VALUE, {2 * iterations})
    return 0
}}
""")
            trace = self.command(
                self.compiler, "run", fixture, read=True,
                env=dict(self.env, KOVA_STAGE_MEM_TRACE="1", KEEL_FRONTEND_CACHE="0"),
            )
            arena = {}
            for phase, used in re.findall(
                r"^kova stage memory: (\S+) [^\n]* arena_used_bytes=(\d+)", trace, re.MULTILINE
            ):
                arena.setdefault(phase, int(used))
            return arena["prepare_declarations"] - arena["parse_declarations"]

        self.assertLess(allocation_growth(16_000) - allocation_growth(16), 4 * 1024 * 1024)

    def test_vm_storage_budget_is_shared_by_constant_evaluations(self):
        fixture = self.source("storage_budget", """\
comptime fn grow(count: i64) -> String {
    let mut text = "xxx"
    for i in 0..count { text = text + text }
    return text
}
const ARRAY = [1; 20000]
const TEXT = grow(21)
const EXTRA = grow(19)
""")
        self.reject(fixture, "E0813", "comptime VM storage quota exceeded")

    def test_limits_and_effects(self):
        cases = [
            ("steps", """\
comptime fn spin() -> i64 { while true {} return 0 }
const VALUE = spin()
""", "E0812", "steps"),
            ("bounds", "const VALUE = [1, 2][2]\n", "E0813", "out of bounds"),
            ("negative_offset", "const VALUE = [1, 2][-1]\n", "E0813", "out of bounds"),
            ("allocation", "const VALUE = [1; 32769]\n", "E0813", "quota"),
            ("string_memory", """\
comptime fn grow() -> String {
    let mut text = "x"
    while true { text = text + text }
    return text
}
const VALUE = grow()
""", "E0813", "string memory quota"),
            ("io", "const VALUE = print_i64(42)\n", "E0811", "print_i64"),
            ("io_annotation", """\
@io
comptime fn observable() -> i64 { return 1 }
const VALUE = observable()
""", "E0811", "observable"),
            ("ffi", 'extern "C" fn native() -> i64\nconst VALUE = native()\n', "E0811", "native"),
            ("suspension", """\
extern "C" fn keel_coro_yield()
comptime fn suspend() -> i64 { keel_coro_yield(); return 1 }
const VALUE = suspend()
""", "E0811", "keel_coro_yield"),
            ("global_state", """\
package std.internal.comptime_effects
@thread_local
let mut cell: i64 = 0
const VALUE = cell
""", "E0811", "cell"),
        ]
        for name, source, code, message in cases:
            with self.subTest(name=name):
                self.reject(self.source(name, source), code, message)


if __name__ == "__main__":
    unittest.main()
