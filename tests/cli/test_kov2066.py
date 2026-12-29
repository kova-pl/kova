import os
import subprocess
import sys
import tempfile
from pathlib import Path


SINGLE_REJECT_CASES = {
    'missing_option': (
        'struct Pair { right: Option[i64], }',
        'let pair = Pair {}',
        'E0202',
        'missing field right',
    ),
    'default_impl_still_missing': (
        'struct Pair { right: String, }\n'
        'trait Default { fn default_val() -> Self }\n'
        'impl Default for Pair { fn default_val() -> Self { return Pair { right: "ok" } } }',
        'let pair = Pair {}',
        'E0202',
        'missing field right',
    ),
    'generic_missing': (
        'struct Pair[T] { right: T, }',
        'let pair = Pair[i64] {}',
        'E0202',
        'missing field right',
    ),
    'generic_default_wrong_inst': (
        'struct NumBox[T] { value: T = 5, }',
        'let bad = NumBox[String] {}',
        'E0202',
        'field default type mismatch',
    ),
    'nested_empty_literal': (
        'struct Pair { right: String, }\n'
        'struct Outer { inner: Pair, }',
        'let outer = Outer { inner: Pair {} }',
        'E0202',
        'missing field right',
    ),
    'duplicate_named': (
        'struct Pair { right: i64, }',
        'let pair = Pair { right: 1, right: 2 }',
        'E0202',
        'duplicate field right',
    ),
    'duplicate_shorthand': (
        'struct Pair { right: i64, }',
        'let right: i64 = 1\n    let pair = Pair { right, right }',
        'E0202',
        'duplicate field right',
    ),
    'duplicate_with_spread': (
        'struct Pair { left: i64, right: i64, }',
        'let base = Pair { left: 1, right: 2 }\n    let pair = Pair { right: 3, right: 4, ..base }',
        'E0202',
        'duplicate field right',
    ),
    'spread_wrong_type': (
        'struct Pair { right: i64, }\nstruct Other { right: i64, }',
        'let base = Other { right: 1 }\n    let pair = Pair { ..base }',
        'E0202',
        'struct update expression expects',
    ),
    'explicit_field_type_mismatch': (
        'struct Pair { right: i64, }',
        'let pair = Pair { right: "bad" }',
        'E0202',
        'expects',
    ),
    'default_divzero': (
        'struct Pair { right: i64 = 1 / 0, }',
        'let _ = 0',
        'E0202',
        'division by zero',
    ),
    'default_remzero': (
        'struct Pair { right: i64 = 1 % 0, }',
        'let _ = 0',
        'E0202',
        'remainder by zero',
    ),
    'default_divzero_const': (
        'const Z: i64 = 0\nstruct Pair { right: i64 = 1 / Z, }',
        'let _ = 0',
        'E0202',
        'division by zero',
    ),
    'default_divzero_expr': (
        'struct Pair { right: i64 = 1 / (1 - 1), }',
        'let _ = 0',
        'E0202',
        'division by zero',
    ),
    'default_wrong_type_str_for_int': (
        'struct Pair { right: i64 = "bad", }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_type_bool_for_int': (
        'struct Pair { right: i64 = true, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_type_float_for_int': (
        'struct Pair { right: i64 = 3.14, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_type_int_for_bool': (
        'struct Pair { flag: bool = 1, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_type_int_for_str': (
        'struct Pair { name: String = 123, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_type_int_for_option': (
        'struct Pair { opt: Option[i64] = 42, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_type_none_for_int': (
        'struct Pair { right: i64 = None, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_wrong_struct_type': (
        'struct A { x: i64 = 1, }\nstruct B { y: i64 = 2, }\nstruct Outer { a: A = B {}, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_neg_for_unsigned': (
        'struct Pair { count: u32 = -1, }',
        'let _ = 0',
        'E0202',
        'out of range',
    ),
    'default_int_overflow': (
        'struct Pair { small: i8 = 999, }',
        'let _ = 0',
        'E0202',
        'out of range',
    ),
    'default_nonconst_new': (
        'struct Inner { value: i64, }\nstruct Bad { box: ref Inner = new Inner { value: 1 }, }',
        'let _ = 0',
        'E0202',
        'invalid constant field default',
    ),
    'default_nonconst_try': (
        'struct Bad { value: i64 = 42?, }',
        'let _ = 0',
        'E0202',
        'invalid constant field default',
    ),
    'default_nonconst_call': (
        'fn compute() -> i64 { return 7 }\nstruct Bad { value: i64 = compute(), }',
        'let _ = 0',
        'E0202',
        'function call',
    ),
    'default_nonconst_ident': (
        'struct Bad { value: i64 = unknown_runtime_var, }',
        'let _ = 0',
        'E0202',
        'not a constant',
    ),
    'default_nonconst_concat': (
        'struct Bad { text: String = "a" + "b", }',
        'let _ = 0',
        'E0202',
        'string concatenation',
    ),
    'default_nested_missing_field': (
        'struct Inner { x: i64, }\nstruct Outer { inner: Inner = Inner {}, }',
        'let _ = 0',
        'E0202',
        'missing field x',
    ),
    'default_cycle_struct': (
        'struct A { x: i64 = 1, b: B = B {}, }\nstruct B { y: i64 = 2, a: A = A {}, }',
        'let _a = A {}',
        'E0202',
        'cyclic struct field default',
    ),
    'default_cycle_expr': (
        'struct A { x: i64 = B {}.y, }\nstruct B { y: i64 = A {}.x, }',
        'let _a = A {}',
        'E0202',
        'cyclic struct field default',
    ),
    'builder_missing_field': (
        'struct Pair { right: String, }',
        'let mut pair = meta.builder[Pair]()\n    let done = pair.finish()',
        'E0202',
        'missing builder value for right',
    ),
    'builder_conditional_init': (
        'struct Pair { right: String, }\n'
        'fn build(cond: bool) -> Pair {\n'
        '    let mut b = meta.builder[Pair]()\n'
        '    if cond {\n'
        '        comptime for f in meta.fields(comptime Pair) { b.set(f, "ok") }\n'
        '    }\n'
        '    return b.finish()\n'
        '}',
        'let _ = build(true)',
        'E0202',
        'missing builder value for right',
    ),
    'builder_bare_use_without_finish': (
        'struct Pair { right: String, }',
        'let mut b = meta.builder[Pair]()\n    let leaked = b',
        'E0202',
        'call `.finish()`',
    ),
    'builder_invalid_default_not_accepted': (
        'struct Pair { right: i64 = 1 / 0, }',
        'let mut b = meta.builder[Pair]()\n    let done = b.finish()',
        'E0202',
        'missing builder value for right',
    ),
    'builder_short_circuit_and': (
        'struct Pair { right: String, }\n'
        'fn build() -> Pair {\n'
        '    let mut b = meta.builder[Pair]()\n'
        '    let _ = false && {\n'
        '        comptime for f in meta.fields(comptime Pair) { b.set(f, "ok") }\n'
        '        true\n'
        '    }\n'
        '    return b.finish()\n'
        '}',
        'let _ = build()',
        'E0202',
        'missing builder value for right',
    ),
    'builder_short_circuit_or': (
        'struct Pair { right: String, }\n'
        'fn build() -> Pair {\n'
        '    let mut b = meta.builder[Pair]()\n'
        '    let _ = true || {\n'
        '        comptime for f in meta.fields(comptime Pair) { b.set(f, "ok") }\n'
        '        true\n'
        '    }\n'
        '    return b.finish()\n'
        '}',
        'let _ = build()',
        'E0202',
        'missing builder value for right',
    ),
    'builder_orelse_rhs': (
        'struct Pair { right: String, }\n'
        'fn build(opt: Option[i64]) -> Pair {\n'
        '    let mut b = meta.builder[Pair]()\n'
        '    let _ = opt ?? {\n'
        '        comptime for f in meta.fields(comptime Pair) { b.set(f, "ok") }\n'
        '        0\n'
        '    }\n'
        '    return b.finish()\n'
        '}',
        'let _ = build(Some(1))',
        'E0202',
        'missing builder value for right',
    ),
    'builder_catch_rhs': (
        'struct Pair { right: String, }\n'
        'fn ok_val() -> Result[i64, String] { return Ok(1) }\n'
        'fn build() -> Pair {\n'
        '    let mut b = meta.builder[Pair]()\n'
        '    let _ = ok_val() catch {\n'
        '        comptime for f in meta.fields(comptime Pair) { b.set(f, "ok") }\n'
        '        0\n'
        '    }\n'
        '    return b.finish()\n'
        '}',
        'let _ = build()',
        'E0202',
        'missing builder value for right',
    ),
    'builder_escape_block_init': (
        'struct Pair { right: String, }',
        'let mut b = { meta.builder[Pair]() }\n    let d = b',
        'E0202',
        'meta.builder',
    ),
    'builder_escape_direct_return': (
        'struct Pair { right: String, }\n'
        'fn make() -> Pair { return meta.builder[Pair]() }',
        'let _ = make()',
        'E0202',
        'meta.builder',
    ),
    'builder_escape_group_init': (
        'struct Pair { right: String, }',
        'let mut b = (meta.builder[Pair]())\n    let d = b',
        'E0202',
        'meta.builder',
    ),
    'builder_escape_call_arg': (
        'struct Pair { right: String, }\n'
        'fn take(p: Pair) {}',
        'take(meta.builder[Pair]())',
        'E0202',
        'meta.builder',
    ),
    'default_enum_named_payload_wrong_type': (
        'enum Tag { A { val: i64 }, B }\n'
        'struct Bad { a: Tag = Tag.A { val: true }, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_enum_named_payload_missing_field': (
        'enum Tag { A { x: i64, y: i64 }, B }\n'
        'struct Bad { a: Tag = Tag.A { x: 1 }, }',
        'let _ = 0',
        'E0202',
        'missing enum payload field',
    ),
    'default_enum_named_payload_unknown_field': (
        'enum Tag { A { val: i64 }, B }\n'
        'struct Bad { a: Tag = Tag.A { nope: 1 }, }',
        'let _ = 0',
        'E0202',
        'unknown enum payload field',
    ),
    'default_enum_named_payload_duplicate_field': (
        'enum Tag { A { val: i64, other: i64 }, B }\n'
        'struct Bad { a: Tag = Tag.A { val: 1, val: 2 }, }',
        'let _ = 0',
        'E0202',
        'duplicate enum payload field',
    ),
    'default_enum_positional_payload_wrong_type': (
        'enum Tag { A(i64), B }\n'
        'struct Bad { a: Tag = Tag.A(true), }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_enum_generic_positional_wrong_type': (
        'enum BoxE[T] { A(T), B }\n'
        'struct Bad { a: BoxE[i64] = BoxE[i64].A(true), }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
    'default_enum_generic_named_wrong_type': (
        'enum BoxE[T] { A { val: T }, B }\n'
        'struct Bad { a: BoxE[i64] = BoxE[i64].A { val: true }, }',
        'let _ = 0',
        'E0202',
        'field default type mismatch',
    ),
}


CROSS_PKG_LIB = '''package billing

pub struct Invoice {
    pub total: i64,
    discount: i64,
}

pub struct WithDefault {
    pub open_val: i64,
    pub port: i64 = 8080,
    hidden_flag: i64 = 7,
}

pub fn make_invoice(total: i64) -> Invoice {
    return Invoice { total: total, discount: 4 }
}
'''


CROSS_PKG_CASES = {
    'private_missing_no_default': (
        'let inv = Invoice { total: 60 }',
        1,
        'E0202',
        'missing private field',
    ),
    'private_explicit_init': (
        'let inv = Invoice { total: 60, discount: 4 }',
        1,
        'E0212',
        'private field `discount`',
    ),
    'private_shorthand_init': (
        'let total: i64 = 60\n    let discount: i64 = 4\n    let inv = Invoice { total, discount }',
        1,
        'E0212',
        'private field `discount`',
    ),
    'private_spread_init': (
        'let base = make_invoice(50)\n    let inv = Invoice { total: 60, ..base }',
        1,
        'E0212',
        'with a private field',
    ),
    'private_default_explicit_init': (
        'let d = WithDefault { open_val: 1, hidden_flag: 9 }',
        1,
        'E0212',
        'private field `hidden_flag`',
    ),
    'private_default_omitted_ok': (
        'let d = WithDefault { open_val: 9 }\n    assert_eq(d.open_val + d.port, 8089)',
        0,
        '',
        '',
    ),
}


RUNTIME_ACCEPT_SOURCE = '''package app

const BASE: i64 = 10

enum Tag {
    A { val: i64 },
    B,
}

struct WithNamedEnumDefault {
    pub tag: Tag = Tag.A { val: 42 },
}

struct NegDefaults {
    pub a: i64 = -1,
    pub b: i32 = -42,
    pub c: f64 = -3.14,
    pub d: bool = true,
    pub label: String = "ok",
    pub computed: i64 = BASE + 5,
    pub opt: Option[i64] = None,
}

struct GenericDefaults[T] {
    pub item: T,
    pub limit: i64 = -7,
    pub opt: Option[T] = None,
}

fn build_with_builder() -> NegDefaults {
    let mut b = meta.builder[NegDefaults]()
    comptime for f in meta.fields(comptime NegDefaults) {
        comptime if f.name == "a" { b.set(f, -9) }
    }
    return b.finish()
}

fn main() {
    let d1 = NegDefaults {}
    assert_eq(d1.a, -1)
    assert_eq(d1.b, -42)
    assert(d1.c == -3.14)
    assert(d1.d)
    assert_eq(d1.label, "ok")
    assert_eq(d1.computed, 15)
    assert(d1.opt.is_none())

    let d2 = NegDefaults { a: 5, ..d1 }
    assert_eq(d2.a, 5)
    assert_eq(d2.b, -42)
    assert(d2.c == -3.14)

    let g = GenericDefaults[i64] { item: 100 }
    assert_eq(g.item, 100)
    assert_eq(g.limit, -7)
    assert(g.opt.is_none())

    let built = build_with_builder()
    assert_eq(built.a, -9)
    assert_eq(built.b, -42)
    assert_eq(built.computed, 15)

    let mut gb = meta.builder[GenericDefaults[i64]]()
    comptime for f in meta.fields(comptime GenericDefaults[i64]) {
        comptime if f.name == "item" { gb.set(f, 55) }
    }
    let gd = gb.finish()
    assert_eq(gd.item, 55)
    assert_eq(gd.limit, -7)
    assert(gd.opt.is_none())

    let en = WithNamedEnumDefault {}
    let ev = match en.tag {
        Tag.A { val } => val,
        Tag.B => 0,
    }
    assert_eq(ev, 42)

    println("kov2066_runtime_ok")
}
'''


def main():
    compiler = Path(sys.argv[1]).resolve()
    env = dict(os.environ, KEEL_FRONTEND_CACHE='0')
    passed = 0

    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / 'main.kova'
        for name, (definition, body, code, message) in SINGLE_REJECT_CASES.items():
            source.write_text(
                f'package app\n{definition}\nfn main() {{\n    {body}\n}}\n',
                encoding="utf-8",
            )
            result = subprocess.run([compiler, 'check', source], capture_output=True, text=True, env=env, encoding="utf-8")
            output = result.stdout + result.stderr
            assert result.returncode != 0 and code in output and message in output, (
                name, result.returncode, code, message, output
            )
            passed += 1

    for name, (body, expected_rc, code, message) in CROSS_PKG_CASES.items():
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'mod.kova').write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8")
            (root / 'lib.kova').write_text(CROSS_PKG_LIB, encoding="utf-8")
            (root / 'main.kova').write_text(
                f'package app\nimport lib\nfn main() {{\n    {body}\n}}\n',
                encoding="utf-8",
            )
            result = subprocess.run([compiler, 'check', '.'], cwd=root, capture_output=True, text=True, env=env, encoding="utf-8")
            output = result.stdout + result.stderr
            assert result.returncode == expected_rc, (name, result.returncode, expected_rc, output)
            if code:
                assert code in output and message in output, (name, code, message, output)
            passed += 1

    with tempfile.TemporaryDirectory() as folder:
        runtime_src = Path(folder) / 'runtime_accept.kova'
        runtime_src.write_text(RUNTIME_ACCEPT_SOURCE, encoding="utf-8")
        result = subprocess.run([compiler, 'run', runtime_src], capture_output=True, text=True, env=env, encoding="utf-8")
        assert result.returncode == 0 and result.stdout.strip() == 'kov2066_runtime_ok', (
            'runtime_accept', result.returncode, result.stdout, result.stderr
        )
        passed += 1

    result = subprocess.run(
        [compiler, 'run', Path(__file__).with_name('kov2066.kova')],
        capture_output=True, text=True, env=env, encoding="utf-8",
    )
    assert result.returncode == 0 and result.stdout.strip() == '27', (
        'kov2066.kova', result.returncode, result.stdout, result.stderr
    )
    passed += 1

    print(f'{passed} passed')


if __name__ == '__main__':
    main()
