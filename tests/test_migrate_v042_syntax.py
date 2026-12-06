import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/migrate_v042_syntax.py'
SPEC = importlib.util.spec_from_file_location('migrate_v042_syntax', SCRIPT)
MIGRATION = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MIGRATION
SPEC.loader.exec_module(MIGRATION)
class MigrationTests(unittest.TestCase):
    def rewrite(self, source, expected):
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, expected, issues)
        self.assertTrue(issues)
        self.assertFalse(any(issue.status == 'ambiguous' for issue in issues), issues)
        again, remaining = MIGRATION.migrate(output)
        self.assertEqual(again, output)
        self.assertFalse(any(issue.status in ('ambiguous', 'residual')
                             for issue in remaining), remaining)
    def unresolved(self, source, status='ambiguous'):
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, source)
        self.assertTrue(issues)
        self.assertTrue(any(issue.status == status for issue in issues), issues)
        return issues
    def test_option_value_fallback(self):
        self.rewrite('let value = maybe orelse 0\n', 'let value = maybe ?? 0\n')
        self.rewrite('return left orelse right\n', 'return left ?? right\n')
        self.rewrite('let value = maybe /* keep */ orelse 0\r\n',
                     'let value = maybe /* keep */ ?? 0\r\n')
    def test_option_early_exit_becomes_let_else(self):
        self.rewrite('fn f(value: i64) -> i64 {\n'
                     '    let checked = value.checked_add(1) orelse { return -1 }\n'
                     '    return checked\n}\n',
                     'fn f(value: i64) -> i64 {\n'
                     '    let Some(checked) = value.checked_add(1) else { return -1 }\n'
                     '    return checked\n}\n')
        self.rewrite('let checked: i64 = maybe orelse { return -1 }\n',
                     'let Some(checked): i64 = maybe else { return -1 }\n')
        self.rewrite('let Some(value): i64 = maybe orelse { return -1 }\n',
                     'let Some(value): i64 = maybe else { return -1 }\n')
        self.rewrite('let mut value = maybe orelse { break }\n',
                     'let Some(mut value) = maybe else { break }\n')
    def test_typed_mutable_orelse_preserves_annotation_and_trivia(self):
        self.rewrite('let mut value: i64 = maybe orelse { return -1 }\n',
                     'let Some(orelse_payload_1) = maybe else { return -1 }\n'
                     'let mut value: i64 = orelse_payload_1\n')
        self.rewrite('    let /* bind */ mut /* gap */ value /* type */: i64 /* eq */ = '
                     '/* init */ maybe orelse { /* fallback */ return -1 }\r\n',
                     '    let /* bind */ Some(orelse_payload_1) /* eq */ = '
                     '/* init */ maybe else { /* fallback */ return -1 }\r\n'
                     '    let mut /* gap */ value /* type */: i64 = orelse_payload_1\r\n')
    def test_typed_mutable_orelse_uses_fresh_payload_names(self):
        self.rewrite('let orelse_payload_1 = 0\n'
                     'let mut value: i64 = maybe orelse { return -1 }; '
                     'let mut other: i64 = maybe orelse { return -1 }; use(value, other)\n',
                     'let orelse_payload_1 = 0\n'
                     'let Some(orelse_payload_2) = maybe else { return -1 }; '
                     'let mut value: i64 = orelse_payload_2; '
                     'let Some(orelse_payload_3) = maybe else { return -1 }; '
                     'let mut other: i64 = orelse_payload_3; use(value, other)\n')
    def test_typed_mutable_orelse_passes_stage1_check(self):
        compiler = os.environ.get('KEELC')
        if not compiler:
            self.skipTest('set KEELC to run the Stage 1 check')
        source = ('fn f(value: i64) -> i64 {\n'
                  '    let mut checked: i64 = value.checked_add(1) orelse { return -1 }\n'
                  '    let mut _: i64 = value.checked_add(2) orelse { return -2 }; checked += 2\n'
                  '    return checked\n}\n')
        output, issues = MIGRATION.migrate(source)
        self.assertTrue(all(issue.status == 'rewrite' for issue in issues), issues)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'typed_guard.keel'
            path.write_text(output)
            result = subprocess.run([compiler, 'check', path], cwd=ROOT,
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    def test_mutable_discard_orelse_is_idempotent(self):
        self.rewrite('let mut _ = maybe orelse { return -1 }\n',
                     'let Some(_) = maybe else { return -1 }\n')
        self.rewrite('let /* bind */ mut /* gap */\n_ /* type */: i64 = '
                     'maybe orelse { return -1 }\n',
                     'let /* bind */ Some(orelse_payload_1) = maybe else { return -1 }\n'
                     'let mut /* gap */\n_ /* type */: i64 = orelse_payload_1\n')
        self.rewrite('let mut _value = maybe orelse { return -1 }\n',
                     'let Some(mut _value) = maybe else { return -1 }\n')
    def test_guard_failure_block_rewrites_independently(self):
        self.rewrite('let value = maybe orelse { return -1 }\n'
                     'let other = maybe orelse 0\n',
                     'let Some(value) = maybe else { return -1 }\n'
                     'let other = maybe ?? 0\n')
        self.rewrite('let value = maybe orelse { return other orelse 0 }\n',
                     'let Some(value) = maybe else { return other ?? 0 }\n')
    def test_non_exiting_fallback_block_is_a_value_fallback(self):
        self.rewrite('let value = maybe orelse { 0 }\n',
                     'let value = maybe ?? { 0 }\n')
    def test_malformed_early_exit_guard_preserves_only_the_guard(self):
        source = 'return a orelse { return b orelse 0 }\n'
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, 'return a orelse { return b ?? 0 }\n')
        self.assertTrue(any(issue.status == 'ambiguous' for issue in issues), issues)
    def test_propagation_suffix_is_reported_not_guessed(self):
        issues = self.unresolved('fn f(x: Result[i64, i64]) -> Result[i64, i64] {\n'
                                 '    let value = x?\n'
                                 '    return Ok(value)\n}\n', 'residual')
        self.assertEqual((issues[0].line, issues[0].column), (2, 18))
    def test_residual_legacy_suffix_is_exact(self):
        source = 'fn f(x: Result[i64, i64]) -> Result[i64, i64] {\n    return Ok(x?)\n}\n'
        issues = self.unresolved(source, 'residual')
        self.assertEqual((issues[0].line, issues[0].column, issues[0].text), (2, 16, '?'))
    def test_concatenation_migrates_beside_a_residual_suffix(self):
        output, issues = MIGRATION.migrate('return left?++right\n')
        self.assertEqual(output, 'return left?+right\n')
        self.assertEqual([(issue.text, issue.status) for issue in issues],
                         [('?', 'residual'), ('++', 'rewrite')])
    def test_catch_binding(self):
        self.rewrite('let value = result catch |error| { return error }\n',
                     'let value = result catch error { return error }\n')
        self.rewrite('let value = result catch |_| { 0 }\n',
                     'let value = result catch { 0 }\n')
    def test_malformed_catch_binding_is_reported(self):
        issues = self.unresolved('let value = result catch |a, b| { a }\n')
        self.assertEqual(issues[0].rule, 'error_binding')
    def test_select_receive_binding(self):
        self.rewrite('select {\n'
                     '    recv(channel) => |value| { use(value) },\n'
                     '}\n',
                     'select {\n'
                     '    value = recv(channel) => { use(value) },\n'
                     '}\n')
        self.rewrite('select {\n'
                     '    recv(channel) => /* gap */ |value| { use(value) },\n'
                     '}\n',
                     'select {\n'
                     '    value = recv(channel) => /* gap */ { use(value) },\n'
                     '}\n')
        output, issues = MIGRATION.migrate('send(channel, value) => |v| { use(v) }\n')
        self.assertEqual(output, 'send(channel, value) => |v| { use(v) }\n')
        self.assertEqual(issues, [])
    def test_string_concatenation(self):
        self.rewrite('let joined = "left" ++ "right"\n',
                     'let joined = "left" + "right"\n')
        self.rewrite('let joined = "left"++"right"\n',
                     'let joined = "left"+"right"\n')
        self.rewrite('let joined = "left" ++ "+right"\n',
                     'let joined = "left" + "+right"\n')
        self.rewrite('let left: String = value\nlet joined = left ++ "right"\n',
                     'let left: String = value\nlet joined = left + "right"\n')
        self.rewrite('fn f(text: String) { return text ++ "right" }\n',
                     'fn f(text: String) { return text + "right" }\n')
    def test_associated_access_requires_a_local_declaration(self):
        self.rewrite('struct Type {}\nreturn Type::method()\n',
                     'struct Type {}\nreturn Type.method()\n')
        self.unresolved('return Type::method()\n')
        self.unresolved('return self::method()\n')
        self.unresolved('return String::new("x")\n')
        self.rewrite('import other as Type\nreturn Type::method()\n',
                     'import other as Type\nreturn Type.method()\n')
    def test_declarations(self):
        self.rewrite('test "adds numbers" { assert_eq(1 + 1, 2) }\n',
                     '@test("adds numbers")\n'
                     'fn adds_numbers() -> void { assert_eq(1 + 1, 2) }\n')
        self.rewrite('fuzz "parser input" { parser("") }\n',
                     '@fuzz("parser input")\n'
                     'fn parser_input() -> void { parser("") }\n')
        self.rewrite('bench "decode" { decode() }\n',
                     '@bench("decode")\nfn decode() -> void { decode() }\n')
        self.rewrite('test.sim "simulated" { step() }\n',
                     '@test.sim("simulated")\nfn simulated() -> void { step() }\n')
    def test_declaration_migrates_complete_indented_source(self):
        self.rewrite(
            'package sample\n\n'
            'struct Marker {}\n\n'
            '    test "adds numbers!" {\n'
            '        let total = 1 + 1\n'
            '        assert_eq(total, 2)\n'
            '    }\n\n'
            'fn main() {}\n',
            'package sample\n\n'
            'struct Marker {}\n\n'
            '    @test("adds numbers!")\n'
            '    fn adds_numbers() -> void {\n'
            '        let total = 1 + 1\n'
            '        assert_eq(total, 2)\n'
            '    }\n\n'
            'fn main() {}\n')
    def test_sim_declaration_preserves_comments_around_dot(self):
        self.rewrite('test /* keep left */ . /* keep right */ sim "run" { step() }\n',
                     '@test /* keep left */ . /* keep right */ sim("run")\n'
                     'fn run() -> void { step() }\n')
    def test_duplicate_generated_names_are_unique(self):
        source = 'test "same name" { first() }\ntest "same name" { second() }\n'
        output, issues = MIGRATION.migrate(source)
        self.assertIn('fn same_name() -> void { first() }', output)
        self.assertIn('fn same_name_2() -> void { second() }', output)
        self.assertEqual(output.count('@test("same name")'), 2)
        self.assertFalse(any(issue.status == 'ambiguous' for issue in issues), issues)
    def test_one_line_annotations_are_split(self):
        self.rewrite('@test("one") fn check() {}\n',
                     '@test("one")\nfn check() {}\n')
        self.rewrite('@test(name: "one") pub fn check() {}\n',
                     '@test(name: "one")\npub fn check() {}\n')
        self.rewrite('@inline @test("one") fn check() {}\n',
                     '@inline\n@test("one")\nfn check() {}\n')
        self.rewrite('    @inline /* keep */ @test /* keep too */ fn check() {}\r\n',
                     '    @inline /* keep */\r\n    @test /* keep too */\r\n'
                     '    fn check() {}\r\n')
        self.rewrite('@test("one") @inline fn check() {}\n',
                     '@test("one")\n@inline\nfn check() {}\n')
    def test_legacy_test_body_migrates_without_overlap(self):
        output, issues = MIGRATION.migrate(
            'test "body" { let value = maybe orelse 0 }\n')
        self.assertEqual(output,
                         '@test("body")\n'
                         'fn body() -> void { let value = maybe ?? 0 }\n')
        self.assertEqual(len(issues), 2, issues)
        self.assertEqual(MIGRATION.migrate(output)[0], output)
    def test_early_exit_after_prior_let_is_not_rebound(self):
        issues = self.unresolved(
            'fn f() -> i64 {\n let a = 0;\n return maybe orelse { return 0 }\n}\n')
        self.assertEqual((issues[0].rule, issues[0].status, issues[0].line,
                          issues[0].column), ('option_fallback', 'ambiguous', 3, 15))
        issue, = self.unresolved(
            'fn f() -> i64 {\n let a = 0\n maybe orelse { return 0 }\n}\n')
        self.assertEqual((issue.line, issue.column, issue.text), (3, 8, 'orelse'))
    def test_unparenthesized_fallback_chain_is_left_intact(self):
        issues = self.unresolved('return a orelse b orelse 0\n')
        self.assertEqual((issues[0].line, issues[0].column), (1, 10))
        self.unresolved('return make_getter()() orelse b orelse 0\n')
        self.rewrite('return (a orelse b) orelse 0\n',
                     'return (a ?? b) ?? 0\n')
    def test_binary_concatenation_operator_boundaries(self):
        self.rewrite('let joined = "a"++"b"++"c"\n',
                     'let joined = "a"+"b"+"c"\n')
        self.rewrite('let joined = "+a" ++ "b"\n',
                     'let joined = "+a" + "b"\n')
        self.rewrite('let joined = "a" /* + */ ++ "b"\n',
                     'let joined = "a" /* + */ + "b"\n')
        self.rewrite('let joined = f"{\n    left\n}" ++ right\n',
                     'let joined = f"{\n    left\n}" + right\n')
        self.rewrite('let joined = left+middle+++right\n',
                     'let joined = left+middle+ +right\n')
        self.rewrite('let joined = left++\t+right\r\n',
                     'let joined = left+\t+right\r\n')
        self.rewrite('let joined = left++/* + */+right\n',
                     'let joined = left+/* + */+right\n')
        source = ('// "a" ++ "b"\n'
                  '/* "a" ++ "b" */\n'
                  'let text = "a ++ b"\n'
                  "let character = '+'\n")
        self.assertEqual(MIGRATION.migrate(source), (source, []))
    def test_nonbinary_concatenation_forms_are_not_rewritten(self):
        for source in ('++value\n', 'return ++value\n', 'return value++\n',
                       'return value+++\n', 'return value++++other\n',
                       'return value++=other\n', 'let a = value++\nlet b = other\n'):
            with self.subTest(source=source):
                output, issues = MIGRATION.migrate(source)
                self.assertEqual(output, source)
                self.assertTrue(any(issue.rule == 'concatenation' for issue in issues),
                                issues)
    def test_line_leading_concatenation_is_left_intact_on_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            for source in (b'return a\n++ b\n', b'return a\r\n    ++ b\r\n',
                           b'return a\r++ b\r', b'return a /* keep\n */ ++ b\n'):
                with self.subTest(source=source):
                    path.write_bytes(source)
                    result = self.cli('--apply', path)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn('ambiguous concatenation', result.stdout)
                    self.assertEqual(path.read_bytes(), source)
    def test_excluded_fixture_with_concatenation_is_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            excluded = (root / 'negative' / 'concat.keel',
                        root / 'frozen' / 'concat.keel', root / 'concat_neg_case.keel')
            original = b'let joined = left() ++ right\r\n'
            for path in excluded:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original)
            result = self.cli('--apply', root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, '')
            for path in excluded:
                self.assertEqual(path.read_bytes(), original)
    def test_combined_rewrites_are_idempotent(self):
        source = ('let mut value = maybe orelse { return -1 }\n'
                  'let joined = "a" ++ "b"\n')
        expected = ('let Some(mut value) = maybe else { return -1 }\n'
                    'let joined = "a" + "b"\n')
        first, issues = MIGRATION.migrate(source)
        self.assertEqual(first, expected, issues)
        second, remaining = MIGRATION.migrate(first)
        self.assertEqual(second, first)
        self.assertFalse(any(issue.status in ('ambiguous', 'residual')
                             for issue in remaining), remaining)
    def test_file_apply_of_combined_rewrites_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            path.write_bytes(b'let mut value: i64 = maybe orelse { return -1 }\r\n'
                             b'let joined = left()++items[0] ++\r\n'
                             b'    "++" // keep ++\r\n')
            expected = (b'let Some(orelse_payload_1) = maybe else { return -1 }\r\n'
                        b'let mut value: i64 = orelse_payload_1\r\n'
                        b'let joined = left()+items[0] +\r\n'
                        b'    "++" // keep ++\r\n')
            first = self.cli('--apply', path)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(path.read_bytes(), expected)
            second = self.cli('--apply', path)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(second.stdout, '')
            self.assertEqual(path.read_bytes(), expected)
    def test_concatenation_uses_expression_tokens_without_type_resolution(self):
        for source in (
                'return left ++ right\n',
                'return obj.text ++ items[0]\n',
                'return (obj.text) ++ render() ++ { suffix }\n',
                'return left ++ -right\n',
                'fn f[String](text: String, other: String) { return text ++ other }\n',
                'fn f(left: []u8, right: []u8) { return left ++ right }\n'):
            with self.subTest(source=source):
                self.rewrite(source, source.replace('++', '+'))
    def test_associated_access_checks_top_level_receiver_and_parameter_shadowing(self):
        issue, = self.unresolved('struct T {}\nreturn mod.T::make()\n')
        self.assertEqual((issue.line, issue.column, issue.text), (2, 13, '::'))
        self.unresolved('struct T {}\nfn f(T: i32) -> i32 { return T::make() }\n')
    def test_catch_expression_handler_is_wrapped(self):
        self.rewrite('fn f(res: Result[i32, E]) {\n res catch |e| e.code\n}\n',
                     'fn f(res: Result[i32, E]) {\n res catch e { e.code }\n}\n')
    def test_catch_expression_stops_before_the_next_statement(self):
        self.rewrite('fn f() {\n let a = res catch |e| e.code + 1 // keep\n'
                     ' use(a); let b = res catch |e| e.code; use(b)\n}\n',
                     'fn f() {\n let a = res catch e { e.code + 1 } // keep\n'
                     ' use(a); let b = res catch e { e.code }; use(b)\n}\n')
        self.rewrite('return use(res catch |e| get(e.code), next)\n',
                     'return use(res catch e { get(e.code) }, next)\n')
        issue, = self.unresolved('return res catch |e| if flag { e.code } else { 0 }\n')
        self.assertEqual((issue.rule, issue.text), ('error_binding', 'catch'))
    def test_catch_binding_preserves_intervening_comments(self):
        self.rewrite('let value = result catch | /*a*/ e /*b*/ | { 0 }\n',
                     'let value = result catch  /*a*/ e /*b*/  { 0 }\n')
        self.rewrite('let value = result catch /*before*/ |e| { 0 }\n',
                     'let value = result catch /*before*/ e { 0 }\n')
    def test_receive_binding_preserves_intervening_comments(self):
        self.rewrite('select {\n    recv(ch) => |v /*keep*/| { use(v) },\n}\n',
                     'select {\n    v = recv(ch) =>  /*keep*/ { use(v) },\n}\n')
        self.rewrite('select { recv(ch) => | /*before*/ _ /*after*/ | { 0 } }\n',
                     'select { recv(ch) =>  /*before*/  /*after*/  { 0 } }\n')
    def test_select_finds_later_receive_arms_after_nested_blocks(self):
        self.rewrite('select biased {\n'
                     '    tick(1) => { match x { v => |v: i32| v } },\n'
                     '    recv(a) => |v| { use(v) }\n'
                     '    recv(b) => |w| { use(w) },\n}\n',
                     'select biased {\n'
                     '    tick(1) => { match x { v => |v: i32| v } },\n'
                     '    v = recv(a) => { use(v) }\n'
                     '    w = recv(b) => { use(w) },\n}\n')
    def test_match_closure_is_not_a_receive_binding(self):
        source = 'match x {\n    v => |v: i32| v,\n}\n'
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, source)
        self.assertEqual(issues, [])
    def test_suffix_after_cast_is_reported(self):
        issues = self.unresolved('let value = x? as i64\n', 'residual')
        self.assertEqual((issues[0].line, issues[0].column, issues[0].text),
                         (1, 14, '?'))
    def test_suffix_before_other_continuations_is_reported(self):
        for continuation in ('?? fallback', 'catch { 0 }', '?.field', '[0]'):
            with self.subTest(continuation=continuation):
                issue, = self.unresolved(f'let value = x? {continuation}\n', 'residual')
                self.assertEqual((issue.line, issue.column, issue.length), (1, 14, 1))
    def test_template_hole_balances_adjacent_closing_braces(self):
        source = 'let text = f"value {if cond { 1 } else { 2 }}"\nlet x = 1\n'
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, source)
        self.assertEqual(issues, [])
    def test_template_escapes_remain_opaque_around_nested_holes(self):
        source = 'let text = f"{{ orelse }} {render(f"{if cond { "}" } else { "{" }}")}"\n'
        self.assertEqual(MIGRATION.migrate(source), (source, []))
        with self.assertRaisesRegex(MIGRATION.ReviewRequired, 'unbalanced delimiter'):
            MIGRATION.migrate('let text = f"{render(1]}"\n')
    def test_trailing_import_token_is_handled(self):
        output, issues = MIGRATION.migrate('import')
        self.assertEqual(output, 'import')
        self.assertEqual(issues, [])
    def test_c_abi_spelling(self):
        self.rewrite('extern "c" fn f() -> i64\n', 'extern "C" fn f() -> i64\n')
        self.rewrite('type Callback = extern "c" fn(i64) -> i64\n',
                     'type Callback = extern "C" fn(i64) -> i64\n')
    def test_comments_strings_chars_and_templates_are_protected(self):
        source = ('// orelse |e| ++ :: test "x"\n'
                  '/* nested /* ++ :: */ orelse */\n'
                  'let text = "orelese ++ :: orelse"\n'
                  "let character = '?'\n"
                  'let message = f"value {x} orelse ++"\n'
                  'let url = "https://[::1]:80/?query"\n')
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, source)
        self.assertEqual(issues, [])
    def test_negative_fixture_text_is_not_rewritten(self):
        source = 'let invalid = "a++" // expected RegexErr.InvalidQuantifier\n'
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, source)
        self.assertEqual(issues, [])
    def test_negative_fixture_paths_are_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = {
                root / 'tests' / 'fail' / 'bad.keel':
                    'let value = maybe orelse 0\n',
                root / 'tests' / 'stage1_conformance' / 'core_i7_neg_test.keel':
                    'let value = maybe orelse 0\n',
                root / 'neg_test.keel':
                    'let value = maybe orelse 0\n',
                root / 'tests' / 'pass' / 'good.keel':
                    'let value = maybe orelse 0\n',
            }
            for path, text in cases.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            report = self.cli('--report', root / 'tests')
            self.assertEqual(report.returncode, 0, report.stderr)
            record = json.loads(report.stdout)
            records = record['files']
            excluded = record['excluded']
            self.assertEqual(sorted(item['path'] for item in records),
                             [str(root / 'tests' / 'pass' / 'good.keel')])
            self.assertEqual(sorted(item['reason'] for item in excluded),
                             ['negative fixture directory: fail',
                              'negative fixture file name'])
            self.assertIn('tests/pass/good.keel', record['files'][0]['path'])
            self.assertEqual(cases[root / 'tests' / 'pass' / 'good.keel'],
                             'let value = maybe orelse 0\n')
    def test_cli_modes_preserve_bytes_and_are_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            original = b'// \xe4\xbf\x9d\xe7\x95\x99\r\nlet value = maybe orelse 0\r\n'
            path.write_bytes(original)
            self.assertEqual(self.cli('check', path).returncode, 1)
            report = self.cli('--report', path)
            self.assertEqual(report.returncode, 0, report.stderr)
            record = json.loads(report.stdout)
            self.assertEqual(record['excluded'], [])
            file_record, = record['files']
            issue, = file_record['issues']
            self.assertEqual((issue['line'], issue['column']), (2, 19))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(self.cli('--apply', path).returncode, 0)
            migrated = path.read_bytes()
            self.assertEqual(migrated, original.replace(b'orelse', b'??'))
            self.assertEqual(self.cli('apply', path).returncode, 0)
            self.assertEqual(path.read_bytes(), migrated)
            self.assertEqual(self.cli('--check', path).returncode, 0)
    def test_cli_unresolved_and_error_exit_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unresolved = root / 'a.keel'
            unresolved.write_text('let value = x?\n')
            self.assertEqual(self.cli('apply', root).returncode, 1)
            self.assertIn('residual', self.cli('check', root).stdout)
            self.assertEqual(self.cli('check', root / 'missing').returncode, 2)
            malformed = root / 'b.keel'
            malformed.write_text('fn f() { let x = "unterminated\n')
            safe = root / 'safe.keel'
            safe.write_text('let value = maybe orelse 0\n')
            before = safe.read_bytes()
            self.assertEqual(self.cli('apply', root).returncode, 2)
            self.assertEqual(safe.read_bytes(), before)
    def test_cli_check_with_report_is_read_only_and_keeps_check_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            original = b'let value = maybe orelse 0\n'
            path.write_bytes(original)
            result = self.cli('--check', '--report', path)
            self.assertEqual(result.returncode, 1, result.stderr)
            record = json.loads(result.stdout)
            self.assertEqual(record['version'], MIGRATION.VERSION)
            self.assertTrue(record['files'][0]['changed'])
            self.assertEqual(path.read_bytes(), original)
            clean = Path(directory) / 'clean.keel'
            clean.write_bytes(b'let value = maybe ?? 0\n')
            result = self.cli('--check', '--report', clean)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(json.loads(result.stdout)['files'][0]['changed'])
            self.assertEqual(self.cli('--apply', '--report', clean).returncode, 2)
    def test_atomic_write_leaves_no_temporary_file_and_preserves_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            path.write_text('let value = maybe orelse 0\n')
            path.chmod(0o640)
            MIGRATION.atomic_write(path, 'let value = maybe ?? 0\n')
            self.assertEqual(path.read_text(), 'let value = maybe ?? 0\n')
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(sorted(Path(directory).iterdir()), [path])
    def cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                              capture_output=True, text=True, timeout=20)
if __name__ == '__main__':
    unittest.main()
