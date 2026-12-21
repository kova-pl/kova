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
if __name__ == "__main__" and len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
    BINARY = Path(sys.argv.pop(1)).resolve()

IMPORTS = """import std.mem.{ByteSize, ArenaMgr}
import std.collections.{Vec, HashMap, HashSet}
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
        self.temp = tempfile.TemporaryDirectory(prefix="kova-arena-")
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
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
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
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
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

        # Bytes.from_str now owns a detached heap copy. Exercise an actual
        # arena-backed source, including the callee's explicit dependency.
        self.assert_escape(self.source("""
fn child(owner: ArenaMgr) -> Bytes { return Bytes.new_in(owner) }
fn leak() -> Bytes {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) { child(scratch) }
}
"""))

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
fn child() -> String { return "transient string allocation" + "!" }
fn leak() -> String {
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
fn child() -> String { return "a long string in a nested arena" + "!" }
fn leak() -> String {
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
fn child() -> String { return "a long string in a nested arena" + "!" }
fn copy_into_caller(outer: ArenaMgr) -> String {
    return with (mem: outer) {
        let inner = ArenaMgr.create(ByteSize.b(65536))
        defer inner.destroy()
        with (mem: inner) { inner.evacuate(child()) }
    }
}
fn main() -> i64 {
    let outer = ArenaMgr.create(ByteSize.b(65536))
    let copied = copy_into_caller(outer)
    assert_eq(copied, "a long string in a nested arena!")
    outer.destroy()
    return 0
}
""")
        self.assert_ok("check", source)
        self.assert_ok("run", source, "--sanitize=mem")

    def test_pod_owned_and_evacuated_values_survive_destroy(self):
        source = ROOT / "tests/conformance/arena_escape_uaf_regression.kova"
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
    return with (mem: scratch) { forward_owned() }
}

fn from_plain() -> Bytes {
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    return with (mem: scratch) { make_plain() }
}

fn forward_owned() -> Result[Bytes, BytesErr] {
    let owned = make_owned()?
    return Ok(owned)
}

fn make_plain() -> Bytes {
    let owned = make_owned() catch { return make_plain() }
    return owned
}

fn make_owned() -> Result[Bytes, BytesErr] { Bytes.from_str("owned helper") }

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
    return with (mem: scratch) { maybe_owned(scratch, false) }
}

fn maybe_owned(manager: ArenaMgr, owned: bool) -> Result[Bytes, BytesErr] {
    if owned { return Bytes.from_str("heap") }
    return Ok(Bytes.new_in(manager))
}
"""))

    def test_explicit_owner_is_not_a_copyable_evacuation_record(self):
        for ty in ("Bytes", "Vec[i64]"):
            with self.subTest(ty=ty):
                path = self.source(f"""
fn main() {{
    let scratch = ArenaMgr.create(ByteSize.b(65536))
    defer scratch.destroy()
    let copy = with (mem: scratch) {{
        let local = {ty}.new_in(scratch)
        scratch.evacuate(local)
    }}
}}
""")
                result = self.invoke("check", path)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("E0905", result.stderr)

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
    assert(!owned.is_arena_backed())
    assert(!copy.is_arena_backed())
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
fn summary(move values: Vec[i64]) -> VecPod { return VecPod { handle: values.len() } }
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


    def test_bytesize_budget_threshold_and_u64_mul_overflow_lint(self):
        def check_w1210(body, unbounded):
            source = self.source(f"""import std.mem.{{ArenaMgr, ByteSize}}
fn main() {{
{body}
}}
""", imports=False)
            result = self.invoke("lint", "--format=json", source, "--preset=agent", "--no-baseline")
            self.assertEqual(result.returncode, 1 if unbounded else 0, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["errors"], [], report)
            items = [item for item in report["warnings"] if item["code"] == "W1210"]
            self.assertEqual(len(items), int(unbounded), items)

        cases = (
            # Below signed budget threshold (normal range: no W1210)
            ("b", "65536", False),
            ("b", "9223372036854775806", False),
            ("new", "65536", False),
            ("new", "9223372036854775806", False),
            ("kib", "9007199254740991", False),
            ("mib", "8796093022207", False),
            ("gib", "8589934591", False),
            ("tib", "8388607", False),
            ("kb", "9223372036854775", False),
            ("mb", "9223372036854", False),
            ("gb", "9223372036", False),
            ("tb", "9223372", False),
            # Exactly at / reaching signed budget threshold (W1210)
            ("b", "9223372036854775807", True),
            ("b", "0x7fff_ffff_ffff_ffff", True),
            ("new", "9223372036854775807", True),
            ("new", "18446744073709551615", True),
            ("kib", "9007199254740992", True),
            ("mib", "8796093022208", True),
            ("gib", "8589934592", True),
            ("tib", "8388608", True),
            ("kb", "9223372036854776", True),
            ("mb", "9223372036855", True),
            ("gb", "9223372037", True),
            ("tb", "9223373", True),
            # u64 multiplication overflow (value > u64::MAX / factor: W1210)
            ("kib", "18014398509481984", True),
            ("mib", "17592186044416", True),
            ("gib", "17179869184", True),
            ("gib", "18446744073709551615", True),
            ("tib", "16777216", True),
            ("kb", "18446744073709552", True),
            ("mb", "18446744073710", True),
            ("gb", "18446744073709551615", True),
            ("tb", "18446745", True),
            # Literals exceeding u64::MAX must saturate and still trigger W1210
            ("b", "18446744073709551616", True),
            ("b", "0xffff_ffff_ffff_ffff_ffff", True),
            ("new", "18446744073709551616", True),
            ("gib", "18446744073709551616", True),
        )
        for unit, literal, unbounded in cases:
            with self.subTest(unit=unit, literal=literal):
                size = f"ByteSize.{unit}({literal})"
                if unit not in ("b", "new"):
                    size += " ?? ByteSize.b(1)"
                check_w1210(f"    let arena = ArenaMgr.new({size})\n    defer arena.destroy()", unbounded)

        call_forms = (
            (
                "named_unbounded",
                '    let arena = ArenaMgr.named(ByteSize.b(9223372036854775807), "worker")\n    defer arena.destroy()',
                True,
            ),
            (
                "named_bounded",
                '    let arena = ArenaMgr.named(ByteSize.b(65536), "worker")\n    defer arena.destroy()',
                False,
            ),
            (
                "orelse_unbounded",
                "    let arena = ArenaMgr.new(ByteSize.gib(18446744073709551615) orelse ByteSize.b(1))\n    defer arena.destroy()",
                True,
            ),
            (
                "orelse_bounded",
                "    let arena = ArenaMgr.new(ByteSize.gib(1) orelse ByteSize.b(1))\n    defer arena.destroy()",
                False,
            ),
            (
                "trailing_comma_unbounded",
                "    let arena = ArenaMgr.new(\n        ByteSize.b(9223372036854775807),\n    )\n    defer arena.destroy()",
                True,
            ),
            (
                "trailing_comma_bounded",
                "    let arena = ArenaMgr.new(\n        ByteSize.b(65536),\n    )\n    defer arena.destroy()",
                False,
            ),
            (
                "leading_underscore_local_b",
                "    let _9223372036854775807: u64 = 64\n    let arena = ArenaMgr.new(ByteSize.b(_9223372036854775807))\n    defer arena.destroy()",
                False,
            ),
            (
                "leading_underscore_local_new",
                "    let _9223372036854775807: u64 = 64\n    let arena = ArenaMgr.new(ByteSize.new(_9223372036854775807))\n    defer arena.destroy()",
                False,
            ),
            (
                "leading_underscore_local_gib",
                "    let _17179869184: u64 = 4\n    let arena = ArenaMgr.new(ByteSize.gib(_17179869184) ?? ByteSize.b(1))\n    defer arena.destroy()",
                False,
            ),
        )
        for name, body, unbounded in call_forms:
            with self.subTest(form=name):
                check_w1210(body, unbounded)


if __name__ == "__main__":
    unittest.main()
