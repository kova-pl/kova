"""Arena lifetime and teardown regressions; run with KOVA_BIN or a compiler path."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BINARY = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    BINARY = Path(sys.argv.pop(1)).resolve()

IMPORTS = """import std.mem.{ArenaMgr}
import std.collections.{Vec, HashMap, HashSet}
import std.collections.inline_vec.{IndexMap, IndexSet}
import std.bytes.{Bytes}
"""


class ArenaEscapeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kova-arena-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def source(self, text):
        path = self.directory / "main.kova"
        path.write_text(IMPORTS + text, encoding="utf-8")
        return path

    def invoke(self, *args, env=None):
        clean_env = dict(os.environ)
        for name in ("KOVA_ARENA_WARN_BYTES", "KEEL_ARENA_WARN_BYTES"):
            clean_env.pop(name, None)
        if env:
            clean_env.update(env)
        return subprocess.run(
            [str(BINARY), *map(str, args)], cwd=self.directory,
            capture_output=True, text=True, timeout=180, env=clean_env,
        )

    def assert_ok(self, *args):
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def assert_escape(self, source):
        result = self.invoke("check", "--format=json", source)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        diagnostics = json.loads(result.stdout)["diagnostics"]
        errors = [d for d in diagnostics if d["code"] == "E0707"]
        self.assertTrue(errors, diagnostics)
        self.assertTrue(any("evacuate" in d["message"] and "owned" in d["message"] for d in errors), errors)

    def test_callee_returns_cannot_escape_scratch_lifetime(self):
        cases = [
            ("Vec[i64]", "let x = Vec[i64].new(); x.push(42); return x"),
            ("String", 'return "dynamic arena-backed string: " + "abcdefghijklmnopqrstuvwxyz"'),
            ("HashMap[i64, i64]", "let x = HashMap[i64, i64].new(); let _ = x.insert(1, 42); return x"),
            ("HashSet[i64]", "let x = HashSet[i64].create(); let _ = x.insert(42); return x"),
            ("IndexMap[i64, i64]", "let x = IndexMap[i64, i64].create(); let _ = x.insert(1, 42); return x"),
            ("IndexSet[i64]", "let x = IndexSet[i64].create(); let _ = x.insert(42); return x"),
            ("Bytes", 'return Bytes.from_str("text") catch { return child() }'),
        ]
        for ty, body in cases:
            with self.subTest(ty=ty):
                source = self.source(f"""
fn child() -> {ty} {{ {body} }}
fn leak() -> {ty} {{
    let scratch = ArenaMgr.create(65536)
    defer scratch.destroy()
    return with (mem: scratch) {{ child() }}
}}
""")
                self.assert_escape(source)

    def test_transitive_aggregate_and_assignment_escape(self):
        for declarations, ty, body in [
            ("struct Box[T] { value: T }", "Box[Vec[i64]]", "return Box[Vec[i64]] { value: Vec[i64].new() }"),
            ("enum Wrapped { Empty, Data(Vec[i64]) }", "Wrapped", "return Wrapped.Data(Vec[i64].new())"),
            ("", "Option[Vec[i64]]", "return Some(Vec[i64].new())"),
            ("", "(i64, Vec[i64])", "return (42, Vec[i64].new())"),
        ]:
            with self.subTest(ty=ty):
                self.assert_escape(self.source(f"""{declarations}
fn child() -> {ty} {{ {body} }}
fn leak() -> {ty} {{
    let scratch = ArenaMgr.create(65536)
    with (mem: scratch) {{ return child() }}
}}
"""))
        self.assert_escape(self.source("""
fn child() -> Vec[i64] { return Vec[i64].new() }
fn main() {
    let mut escaped = Vec[i64].new()
    {
        let scratch = ArenaMgr.create(65536)
        with (mem: scratch) { escaped = child() }
        scratch.destroy()
    }
}
"""))
        self.assert_escape(self.source("""
fn child() -> Vec[i64] { return Vec[i64].new() }
fn leak() -> Vec[i64] {
    let scratch = ArenaMgr.create(65536)
    defer scratch.destroy()
    return with (mem: scratch) {
        let copied = scratch.evacuate(child())
        let alias = child()
        alias
    }
}
"""))

    def test_pod_owned_and_evacuated_values_survive_destroy(self):
        source = ROOT / "tests/conformance/arena_escape_uaf_regression.kova"
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

    def test_owned_capacity_and_slice(self):
        source = self.source("""
fn main() -> i64 {
    let scratch = ArenaMgr.create(65536)
    let owned = with (mem: scratch) {
        Bytes.owned_with_capacity(32) catch { return 1 }
    }
    let copy = with (mem: scratch) {
        let source = Bytes.from_str("copied") catch { return 2 }
        source.slice_owned(0, 6) catch { return 3 }
    }
    scratch.destroy()
    assert_eq(owned.len(), 0)
    assert_eq(copy.to_str() catch { return 4 }, "copied")
    owned.destroy()
    copy.destroy()
    return 0
}
""")
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

    def test_local_consumption_and_nominal_pod(self):
        source = self.source("""
struct VecPod { handle: i64 }
fn child() -> Vec[i64] { let x = Vec[i64].new(); x.push(42); return x }
fn pod() -> VecPod { return VecPod { handle: 42 } }
fn summary(values: Vec[i64]) -> VecPod { return VecPod { handle: values.len() } }
fn main() -> i64 {
    let scratch = ArenaMgr.create(65536)
    let count = with (mem: scratch) {
        let local = if true { child() } else { child() }
        assert_eq(local.index_get(0), 42)
        local.len()
    }
    let plain = with (mem: scratch) { pod() }
    let copied_count = with (mem: scratch) { summary(child()) }
    scratch.destroy()
    assert_eq(count, 1)
    assert_eq(plain.handle, 42)
    assert_eq(copied_count.handle, 1)
    return 0
}
""")
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")


if __name__ == "__main__":
    unittest.main()
