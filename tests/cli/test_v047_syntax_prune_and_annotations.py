"""Public syntax and annotation migration at the CLI boundary."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PUBLIC = {
    "allow", "annotation", "callback_send", "callback_sync", "cfg", "deny", "deprecated", "derive", "effects_of", "error", "expect", "export",
    "from", "hot", "io", "json", "must_use", "no_alloc", "no_suspend", "pure",
    "repr", "scoped", "sql", "test", "thread_bound", "unique",
}


class SyntaxPruneAndAnnotationsTests(unittest.TestCase):
    def check(self, source, *, status=1, mode="--emit-sema-json"):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kova-syntax-prune-") as directory:
            path = Path(directory) / "application.kova"
            path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [compiler, "check", mode, path], cwd=directory,
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout

    def test_retired_syntax_has_a_single_migration(self):
        cases = [
            ("struct S { x: i64 }\nfn f() { let value = bind[S](x: 1) }", "T { ... }"),
            ("fn f(value: string) {}", "String"),
            ("fn f() -> str { return \"\" }", "String"),
            ("fn f(value: *u8) {}", "*const T"),
            ("fn f(own value: i64) {}", "move"),
            ("fn f(value: own String) {}", "move"),
            ("fn f(value: String) -> i64 { return value.len }", ".len()"),
            ("fn f(value: []u8) -> i64 { return value.len }", ".len()"),
            ("fn f(value: [4]u8) -> i64 { return value.len }", ".len()"),
            ("fn f() -> i64 { return comptime { \"hello\".len } }", ".len()"),
            ('extern "c" fn f() -> i64', 'extern "C"'),
            ("type Header = [hdr:4]u8", "explicit header field"),
            ("fn f(ms: i32) -> i64 { return select { tick(ms) => 42 } }",
             "tick_ns(builtin.to[i64](ms).saturating_mul(1000000))"),
            ("lazy import std.text\nfn f() {}", "`import`"),
            ("fn f(x: Option[i64]) -> i64 { return x.unwrap_or(0) }", "option ?? default"),
            ("fn f(x: Result[i64, String]) -> i64 { return x.unwrap_or(0) }", "result catch { default }"),
            ("import std.mem.{ArenaMgr}\nfn f(arena: ArenaMgr) { with (arena) {} }", "with (mem: manager)"),
            ("fn f() { comptime for field in meta.fields[i64]() {} }", "meta.fields(comptime T)"),
            ("fn f() { comptime for field in fields_of[comptime i64]() {} }", "meta.fields(comptime T)"),
            ('@export(symbol: "external_f")\nfn f() {}', '@export("symbol")'),
            ('@export(name: "external_f")\nfn f() {}', '@export("symbol")'),
            ('@expect(must_use, reason = "old spelling")\nfn f() {}', "key: value"),
        ]
        for source, replacement in cases:
            with self.subTest(source=source):
                diagnostics = json.loads(self.check(source + "\n"))["diagnostics"]
                migrations = [item for item in diagnostics if item["code"] == "E0920"]
                self.assertEqual(len(migrations), 1, diagnostics)
                self.assertIn(replacement, migrations[0]["message"])

    def test_public_annotation_inventory_and_external_boundary(self):
        registry = (ROOT / "compiler/annotations.kova").read_text(encoding="utf-8")
        kernel_inventory = re.search(
            r"const KERNEL_ANNOTATIONS: \[(\d+)\]String = \[(.*?)\]",
            registry, re.S,
        )
        lib_inventory = re.search(
            r"const LIBRARY_DERIVE_ANNOTATIONS: \[(\d+)\]String = \[(.*?)\]",
            registry, re.S,
        )
        self.assertIsNotNone(kernel_inventory)
        self.assertIsNotNone(lib_inventory)
        kernel_names = re.findall(r'"(\w+)"', kernel_inventory[2])
        lib_names = re.findall(r'"(\w+)"', lib_inventory[2])
        self.assertEqual(len(kernel_names), int(kernel_inventory[1]))
        self.assertEqual(len(lib_names), int(lib_inventory[1]))
        names = kernel_names + lib_names
        self.assertEqual(len(names), len(PUBLIC))
        self.assertEqual(set(names), PUBLIC)

        targets = registry.split("fn annotation_targets(", 1)[1].split(
            "fn annotation_has_target(", 1,
        )[0]
        recognized = set(re.findall(r'"(\w+)"', targets)) | {"test", "bench", "fuzz"}
        internal = sorted(recognized - PUBLIC - {"no_sanitize", "thread_local"})
        source = "\n".join(f"@{name}\nfn f_{name}() {{}}" for name in internal)
        diagnostics = json.loads(self.check(source + "\n"))["diagnostics"]
        migrations = [item["message"] for item in diagnostics if item["code"] == "E0920"]
        self.assertEqual(len(migrations), len(internal), diagnostics)
        for name in internal:
            self.assertTrue(any(f"`@{name}`" in message for message in migrations), name)

    def test_comptime_casts_require_canonical_string_spelling(self):
        cases = [
            'fn f() -> String { return comptime { "keel" as TYPE } }',
            '''fn f() -> i64 {
    return comptime { match "keel" { "keel" as TYPE => 1, _ => 0 } }
}''',
        ]
        for template in cases:
            self.check(template.replace("TYPE", "String") + "\n", status=0)
            for spelling in ("string", "str"):
                source = template.replace("TYPE", spelling) + "\n"
                with self.subTest(source=source):
                    diagnostics = json.loads(self.check(source))["diagnostics"]
                    self.assertEqual([item["code"] for item in diagnostics], ["E0920"])
                    self.assertIn("use `String`", diagnostics[0]["message"])

    def test_tick_repair_accepts_widened_durations(self):
        for duration_type, wide_type in (("i32", "i64"), ("u32", "u64")):
            with self.subTest(duration_type=duration_type):
                self.check(f"""\
fn f() -> i64 {{
    let ms: {duration_type} = 3000
    return select {{ tick_ns(builtin.to[{wide_type}](ms).saturating_mul(1000000)) => 42 }}
}}
""", status=0)

    def test_agent_migration_hint(self):
        source = '@inline\nfn f() {}\n'
        entries = [json.loads(line) for line in self.check(source, mode="--format=agent").splitlines()]
        migration, = [item for item in entries if item.get("code") == "E0920"]
        self.assertEqual(migration["hint"], "remove `@inline`")

    def test_external_metadata_preserves_record_alignment(self):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kova-aligned-metadata-") as directory:
            root = Path(directory)
            (root / "external.bmeta").write_text(json.dumps({
                "version": 1,
                "summary": {
                    "package": "external",
                    "structs": [{
                        "name": "Aligned",
                        "repr": "c",
                        "align": 64,
                        "pub_fields": [{"name": "value", "type": "i64"}],
                    }],
                },
            }), encoding="utf-8")
            source = root / "application.kova"
            source.write_text("""\
import external.{Aligned}
fn main() -> i64 {
    assert_eq(builtin.size_of[Aligned](), 64)
    return 0
}
""", encoding="utf-8")
            result = subprocess.run(
                [compiler, "run", source], cwd=root,
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_lookup_roots_do_not_grant_annotation_privileges(self):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kova-fake-distribution-") as directory:
            root = Path(directory)
            (root / "std").mkdir()
            (root / "compiler").mkdir()
            source = root / "compiler" / "foo.kova"
            source.write_text("@align(64)\nstruct Aligned { value: i64 }\n", encoding="utf-8")
            for override in ("KEEL_INSTALLED_ROOT", "KEEL_SOURCE_ROOT"):
                with self.subTest(override=override):
                    result = subprocess.run(
                        [compiler, "check", "--emit-sema-json", source], cwd=root,
                        env={**os.environ, override: directory},
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    diagnostics = json.loads(result.stdout)["diagnostics"]
                    self.assertEqual([item["code"] for item in diagnostics], ["E0920"])
                    self.assertIn("`@align`", diagnostics[0]["message"])

    def test_mut_parameter_hint_and_both_repairs(self):
        source = """\
fn invoke(callback: fn(mut i64) -> i64) -> i64 {
    let mut value: i64 = 1
    return callback(value)
}
"""
        diagnostics = json.loads(self.check(source))["diagnostics"]
        mismatch, = [item for item in diagnostics if item["code"] == "E0202"]
        for choice in ("add `mut` at the call site", "return a new value instead of mutating the parameter"):
            self.assertIn(choice, mismatch["message"])
        entries = [json.loads(line) for line in self.check(source, mode="--format=agent").splitlines()]
        mismatch, = [item for item in entries if item.get("code") == "E0202"]
        self.assertIn("add `mut` at the call site", mismatch["hint"])
        self.assertIn("return a new value", mismatch["hint"])

        self.check(source.replace("callback(value)", "callback(mut value)"), status=0)
        self.check(source.replace("fn(mut i64)", "fn(i64)"), status=0)

    def test_named_callback_mut_parameter_mismatch_and_both_repairs(self):
        source = """\
fn next(value: i64) -> i64 { return value + 1 }
fn invoke(callback: fn(mut i64) -> i64) -> i64 {
    let mut value: i64 = 1
    return callback(mut value)
}
fn main() -> i64 { return invoke(next) }
"""
        entries = [json.loads(line) for line in self.check(source, mode="--format=agent").splitlines()]
        mismatch, = [item for item in entries if item.get("code")]
        self.assertEqual(mismatch["code"], "E0202")
        self.assertIn("add `mut` at the call site", mismatch["hint"])
        self.assertIn("return a new value", mismatch["hint"])

        self.check(source.replace("invoke(next)", "invoke(|value| { value += 1; return value })"), status=0)
        self.check(source.replace("fn(mut i64)", "fn(i64)").replace("callback(mut value)", "callback(value)"), status=0)

        escaped = self.check("struct Holder { callback: fn(mut i64) -> i64 }\n")
        self.assertEqual({item["code"] for item in json.loads(escaped)["diagnostics"]}, {"E0943"})

    def test_canonical_syntax_and_user_fields(self):
        self.check("""\
struct Record { len: i64 }

fn increment(mut x: i64) -> i64 {
    x += 1
    return x
}

fn f() -> i64 {
    let record = Record { len: 1 }
    let mut value = record.len
    let copy = increment(value)
    let updated = increment(mut value)
    let count = comptime { meta.fields(comptime Record).len() }
    return copy + updated + count + "keel".len()
}
""", status=0)

    def test_codemod_repeated_and_ambiguous_length_receivers(self):
        cases = (
            ('fn first(xs: []u8) { xs.len }\nfn second(xs: []u8) { xs.len }\n', 'review'),
            ('fn first(xs: String) { xs.len }\nfn second(xs: String) { xs.len }\n', 'edit'),
            ('fn first(xs: []u8) { xs.len\nlet xs: Record = value; xs.len }\n', 'review'),
        )
        for source, expected in cases:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'example.kova'
                path.write_text(source, encoding='utf-8')
                for mode in ('--check', '--write'):
                    result = subprocess.run(
                        [sys.executable, '-B', str(ROOT / 'scripts/codemod_v047_syntax_prune.py'),
                         mode, '--json', '--paths', str(path)],
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0 if mode == '--write' and expected == 'edit' else 1,
                                     result.stdout + result.stderr)
                    findings = json.loads(result.stdout)
                    self.assertEqual(findings['counts']['len_property'][expected], 2)
                    self.assertEqual([issue['line'] for issue in findings['files'][0]['issues']], [1, 2])
                self.assertEqual(path.read_text(encoding='utf-8'),
                                 source.replace('.len', '.len()') if expected == 'edit' else source)

    def test_codemod_keeps_receiver_types_separate_between_functions(self):
        source = ('fn first(xs: String) { xs.len }\n'
                  'fn second(xs: Record) { xs.len }\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'example.kova'
            path.write_text(source, encoding='utf-8')
            result = subprocess.run(
                [sys.executable, '-B', str(ROOT / 'scripts/codemod_v047_syntax_prune.py'),
                 '--write', '--json', '--paths', str(path)],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)['counts']['len_property'], {'edit': 1, 'review': 0})
            self.assertEqual(path.read_text(encoding='utf-8'), source.replace('xs.len', 'xs.len()', 1))

    def test_codemod_module_length_receiver_and_shadowing(self):
        cases = (
            ('const BANNER: String = "hi"\nfn f() { BANNER.len }\n', 'edit'),
            ('const BANNER: String = "hi"\nfn f() { let BANNER = value; BANNER.len }\n', 'review'),
            ('const BANNER: String = "hi"\nfn f(BANNER: Record) { BANNER.len }\n', 'review'),
            ('const BANNER: String = "hi"\nfn f(BANNER: []u8) { BANNER.len }\n', 'review'),
            ('struct Record { BANNER: String }\nfn f(BANNER: Record) { BANNER.len }\n', 'none'),
        )
        for source, expected in cases:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'example.kova'
                path.write_text(source, encoding='utf-8')
                for mode in ('--check', '--write'):
                    result = subprocess.run(
                        [sys.executable, '-B', 'scripts/codemod_v047_syntax_prune.py',
                         mode, '--json', '--paths', str(path)],
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0 if expected == 'none' or mode == '--write' and expected == 'edit' else 1,
                                     result.stdout + result.stderr)
                    counts = json.loads(result.stdout)['counts']['len_property']
                    self.assertEqual(counts, {'edit': int(expected == 'edit'), 'review': int(expected == 'review')})
                self.assertEqual(path.read_text(encoding='utf-8'),
                                 source.replace('BANNER.len', 'BANNER.len()') if expected == 'edit' else source)
                if expected == 'edit':
                    result = subprocess.run(
                        [sys.executable, '-B', 'scripts/codemod_v047_syntax_prune.py',
                         '--check', '--paths', str(path)], capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_codemod_pattern_bindings_block_module_fallback(self):
        bodies = (
            'for error in records { error.len }',
            'for (key, error) in records { error.len }',
            'let (key, error) = record; error.len',
            'if let Some(error) = record { error.len }',
            'while let Some(error) = next() { error.len }',
            'match record { Some(error) => error.len, _ => 0 }',
            'match record { Ok(error) => error.len, _ => 0 }',
            'match record { error => error.len }',
            'try work() catch |error| { error.len }',
            'try work() catch error { error.len }',
            'apply(|error| { error.len })',
            'apply(|\n error\n| { error.len })',
        )
        for body in bodies:
            source = 'const error: String = "hi"\nfn f() { ' + body + ' }\n'
            with self.subTest(body=body), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'example.kova'
                path.write_text(source, encoding='utf-8')
                for mode in ('--check', '--write'):
                    result = subprocess.run(
                        [sys.executable, '-B', str(ROOT / 'scripts/codemod_v047_syntax_prune.py'),
                         mode, '--json', '--paths', str(path)],
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertEqual(json.loads(result.stdout)['counts']['len_property'],
                                     {'edit': 0, 'review': 1})
                    self.assertEqual(path.read_text(encoding='utf-8'), source)

    def test_repository_codemod_is_clean(self):
        result = subprocess.run(
            [sys.executable, "-B", "scripts/codemod_v047_syntax_prune.py", "--check", "--json"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout[-4000:] + result.stderr)
        findings = json.loads(result.stdout)
        self.assertFalse(findings["errors"])
        self.assertTrue(all(not any(counts.values()) for counts in findings["counts"].values()))


if __name__ == "__main__":
    unittest.main()
