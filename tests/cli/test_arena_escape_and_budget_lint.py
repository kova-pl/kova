"""Arena lifetime and teardown regressions; run with KOVA_BIN or a compiler path."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BINARY = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
    BINARY = Path(sys.argv.pop(1)).resolve()

IMPORTS = """import std.mem.{ByteSize, ArenaMgr}
import std.collections.{BoundedVec, Vec, HashMap, HashSet}
import std.collections.inline_vec.{IndexMap, IndexSet}
import std.bytes.{Bytes}
"""

RAW_ARENA = """
extern "C" fn keel_chunk_mgr_create(budget: i64) -> i64
extern "C" fn keel_chunk_mgr_destroy(manager: i64) -> void
extern "C" fn keel_chunk_mgr_dispose(manager: i64) -> void
extern "C" fn keel_arena_alloc(manager: i64, size: i64) -> *mut u8
"""


class ArenaEscapeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kova-arena-", ignore_cleanup_errors=os.name == "nt")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def source(self, text, imports=True):
        path = self.directory / "main.kova"
        path.write_text((IMPORTS if imports else "") + text, encoding="utf-8")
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

    def test_arena_rejects_raw_byte_count(self):
        source = self.source("""import std.mem.{ArenaMgr}
fn main() {
    let arena = ArenaMgr.new(4096)
    defer arena.destroy()
}
""", imports=False)
        result = self.invoke("check", "--format=json", source)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        diagnostics = json.loads(result.stdout)["diagnostics"]
        self.assertTrue(any(d["code"] == "E0202" and "ByteSize" in d["message"]
                            for d in diagnostics), diagnostics)

    def test_callee_returns_cannot_escape_scratch_lifetime(self):
        cases = [
            ("Vec[i64]", "let mut x = Vec[i64].new(); x.push(42); return x"),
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
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) {{ child() }}
}}
""")
                self.assert_escape(source)

    def test_collection_storage_in_scratch(self):
        for module, ty in [
            ("collections.entity_store", "EntityStore[i64]"),
            ("collections.inline_vec", "SmallVec[i64, 4]"),
            ("collections.ring_buf", "RingBuf[i64]"),
            ("collections.btree", "BTreeMap[i64, i64]"),
            ("collections.btree", "BTreeSet[i64]"),
            ("collections.lru", "LruCache[i64, i64]"),
            ("collections.inline_vec", "ArrayVec[i64, 4]"),
        ]:
            with self.subTest(ty=ty):
                source = self.source(f"""import std.mem.{{ByteSize, ArenaMgr}}
import std.{module}.{{{ty.split("[")[0]}}}
fn child() -> {ty} {{ return {ty}.new() }}
fn leak() -> {ty} {{
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) {{ child() }}
}}
""", imports=False)
                if ty.startswith("ArrayVec"):
                    self.assert_ok("check", source)
                else:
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
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    with (mem: scratch) {{ return child() }}
}}
"""))
        self.assert_escape(self.source("""
fn child() -> Vec[i64] { return Vec[i64].new() }
fn main() {
    let mut escaped = Vec[i64].new()
    {
        let scratch = ArenaMgr.create(ByteSize.b(65536))
        with (mem: scratch) { escaped = child() }
        scratch.destroy()
    }
}
"""))
        self.assert_escape(self.source("""
fn child() -> Vec[i64] { return Vec[i64].new() }
fn leak() -> Vec[i64] {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) {
        let copied = scratch.evacuate(child())
        let alias = child()
        alias
    }
}
"""))

    def test_ordinary_block_keeps_yielded_arena_origin(self):
        self.assert_escape(self.source("""
fn child() -> Vec[i64] { return Vec[i64].new() }
fn leak() -> Vec[i64] {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) { { let v = child(); v } }
}
"""))

    def test_nested_evacuation_keeps_destination_lifetime(self):
        self.assert_escape(self.source("""
fn child() -> BoundedVec[i64] { return BoundedVec[i64].with_capacity(1) }
fn leak() -> BoundedVec[i64] {
    let outer = ArenaMgr.create(ByteSize.b(65536))
    let escaped = with (mem: outer) {
        let inner = ArenaMgr.create(ByteSize.b(65536))
        defer inner.destroy()
        with (mem: inner) { inner.evacuate(child()) }
    }
    outer.destroy()
    return escaped
}
"""))
        source = self.source("""
fn child() -> BoundedVec[i64] {
    let v = BoundedVec[i64].with_capacity(1)
    assert(v.try_push(42))
    return v
}
fn copy_into_caller(outer: ArenaMgr) -> BoundedVec[i64] {
    return with (mem: outer) {
        let inner = ArenaMgr.create(ByteSize.b(65536))
        defer inner.destroy()
        with (mem: inner) { inner.evacuate(child()) }
    }
}
fn main() -> i64 {
    let outer = ArenaMgr.create(ByteSize.b(65536))
    let copied = copy_into_caller(outer)
    assert_eq(copied.iter_get(0), 42)
    copied.destroy()
    outer.destroy()
    return 0
}
""")
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

    def test_priority_queue_evacuation_is_rejected(self):
        source = self.source("""import std.mem.{ByteSize, ArenaMgr}
import std.collections.{PriorityQueue}
fn main() {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    with (mem: scratch) {
        let queue = PriorityQueue[i64].new()
        let copied = scratch.evacuate(queue)
    }
    scratch.destroy()
}
""", imports=False)
        result = self.invoke("check", "--format=json", source)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        diagnostics = json.loads(result.stdout)["diagnostics"]
        self.assertTrue(any(d["code"] == "E0905" for d in diagnostics), diagnostics)

    def test_pod_owned_and_evacuated_values_survive_destroy(self):
        source = self.source('''
struct Pod { count: i64, ready: bool }
fn main() -> i64 {
    let owned = Bytes.from_str("owned bytes") catch { return 1 }
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    let pod = with (mem: scratch) { Pod { count: 42, ready: true } }
    let copied = with (mem: scratch) {
        let values = BoundedVec[i64].with_capacity(1)
        assert(values.try_push(42))
        scratch.evacuate(values)
    }
    scratch.destroy()
    assert_eq(pod.count, 42)
    assert(pod.ready)
    assert_eq(copied.iter_get(0), 42)
    assert_eq(owned.to_str() catch { return 2 }, "owned bytes")
    copied.destroy()
    owned.drop()
    return 0
}
''')
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

    def test_errdefer_keeps_result_payload_origin(self):
        self.assert_escape(self.source("""
enum Failure { Unavailable }
fn child() -> Result[Vec[i64], Failure] { return Ok(Vec[i64].new()) }
fn leak() -> Result[Vec[i64], Failure] {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) {
        errdefer { println("rollback") }
        child()
    }
}
"""))

    def test_owned_bytes_return_through_helpers(self):
        source = self.source("""
import std.bytes.{BytesErr}

fn from_result() -> Result[Bytes, BytesErr] {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    let text = with (mem: scratch) { scratch.evacuate("owned " + "helper") }
    return forward_owned(text)
}

fn from_plain() -> Bytes {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    let text = with (mem: scratch) { scratch.evacuate("owned " + "helper") }
    return make_plain(text)
}

fn forward_owned(text: String) -> Result[Bytes, BytesErr] {
    let owned = try make_owned(text)
    return Ok(owned)
}

fn make_plain(text: String) -> Bytes {
    return make_owned(text) catch { return Bytes.new() }
}

fn make_owned(text: String) -> Result[Bytes, BytesErr] { Bytes.from_str(text) }

fn main() -> i64 {
    let a = from_result() catch { return 1 }
    let b = from_plain()
    assert_eq(a.to_str() catch { return 2 }, "owned helper")
    assert_eq(b.to_str() catch { return 3 }, "owned helper")
    a.drop()
    b.drop()
    return 0
}
""")
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

        self.assert_escape(self.source("""
import std.bytes.{BytesErr}

fn leak() -> Result[Bytes, BytesErr] {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) { maybe_owned(false, scratch) }
}

fn maybe_owned(owned: bool, scratch: ArenaMgr) -> Result[Bytes, BytesErr] {
    if owned { return Bytes.from_str("heap") }
    return Ok(Bytes.new_in(scratch))
}
"""))

    def test_owned_capacity_and_slice(self):
        source = self.source("""
fn main() -> i64 {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    let owned = with (mem: scratch) {
        Bytes.try_with_capacity(32) catch { return 1 }
    }
    let copy = with (mem: scratch) {
        let mut source = Bytes.new_in(scratch)
        source.append_str("copied") catch { return 2 }
        source.slice_copy(0, 6) catch { return 3 }
    }
    scratch.destroy()
    assert_eq(owned.len(), 0)
    assert_eq(copy.to_str() catch { return 4 }, "copied")
    owned.drop()
    copy.drop()
    return 0
}
""")
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

    def test_local_consumption_and_nominal_pod(self):
        source = self.source("""
struct VecPod { handle: i64 }
fn child() -> Vec[i64] { let mut x = Vec[i64].new(); x.push(42); return x }
fn pod() -> VecPod { return VecPod { handle: 42 } }
fn summary(values: Vec[i64]) -> VecPod { return VecPod { handle: values.len() } }
fn main() -> i64 {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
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

    def test_destroy_immediately_poisons_cached_and_shared_chunks(self):
        for chunks in (1, 5):
            with self.subTest(chunks=chunks):
                source = self.source(RAW_ARENA + f"""
fn main() -> i64 {{
    let arena = unsafe {{ keel_chunk_mgr_create(655360) }}
    let first = unsafe {{ keel_arena_alloc(arena, 60000) }}
    let mut last = first
    for _ in 1..{chunks} {{ last = unsafe {{ keel_arena_alloc(arena, 60000) }} }}
    unsafe {{ *first = 17; *last = 18; keel_chunk_mgr_destroy(arena) }}
    // Deliberately bypass safe lifetime checks to inspect the retired payload.
    assert_eq(unsafe {{ *first }}, 221)
    assert_eq(unsafe {{ *last }}, 221)
    unsafe {{ keel_chunk_mgr_destroy(arena); keel_chunk_mgr_dispose(arena) }}
    return 0
}}
""", imports=False)
                self.assert_ok("run", source, "--sanitize=mem")

    def test_high_watermark_environment_and_boundary(self):
        source = self.source(RAW_ARENA + """
fn main() -> i64 {
    let arena = unsafe { keel_chunk_mgr_create(65536) }
    let first = unsafe { keel_arena_alloc(arena, 4096) }
    unsafe { *first = 17; keel_chunk_mgr_destroy(arena) }
    unsafe { keel_chunk_mgr_destroy(arena); keel_chunk_mgr_dispose(arena) }
    return 0
}
""", imports=False)
        executable = self.directory / ("budget.exe" if os.name == "nt" else "budget")
        self.assert_ok("build", source, "-o", executable)

        def run(env):
            clean_env = dict(os.environ)
            for name in ("KOVA_ARENA_WARN_BYTES", "KEEL_ARENA_WARN_BYTES"):
                clean_env.pop(name, None)
            clean_env.update(env)
            result = subprocess.run([str(executable)], capture_output=True, text=True, env=clean_env, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stderr

        pattern = r"kova arena high-watermark: peak used_bytes=(\d+) budget=(\d+) arena_budget=65536"
        warning = run({"KOVA_ARENA_WARN_BYTES": "1"})
        [match] = re.findall(pattern, warning)
        used, budget = map(int, match)
        self.assertGreaterEqual(used, 4096)
        self.assertEqual(budget, 1)
        self.assertEqual(len(warning.splitlines()), 1, warning)

        for env, expected in [
            ({}, False),
            ({"KEEL_ARENA_WARN_BYTES": "1"}, True),
            ({"KOVA_ARENA_WARN_BYTES": str(used)}, True),
            ({"KEEL_ARENA_WARN_BYTES": str(used)}, True),
            ({"KOVA_ARENA_WARN_BYTES": str(used + 1)}, False),
            ({"KEEL_ARENA_WARN_BYTES": str(used + 1)}, False),
            ({"KOVA_ARENA_WARN_BYTES": str(used + 1), "KEEL_ARENA_WARN_BYTES": "1"}, False),
            ({"KOVA_ARENA_WARN_BYTES": "1", "KEEL_ARENA_WARN_BYTES": str(used + 1)}, True),
        ]:
            with self.subTest(env=env):
                stderr = run(env)
                self.assertEqual(bool(re.search(pattern, stderr)), expected, stderr)
                self.assertEqual(len(stderr.splitlines()), int(expected), stderr)
        for name in ("KOVA_ARENA_WARN_BYTES", "KEEL_ARENA_WARN_BYTES"):
            for invalid in ("", "0", "-1", "+1", " 1", "1x", "invalid", "9223372036854775808", "18446744073709551616"):
                with self.subTest(name=name, invalid=invalid):
                    env = {"KEEL_ARENA_WARN_BYTES": "1", name: invalid} if name.startswith("KOVA") else {name: invalid}
                    self.assertEqual(run(env), "")


if __name__ == "__main__":
    unittest.main()
