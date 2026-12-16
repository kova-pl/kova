"""Do not compare a fresh call result with last iteration's retired owner."""
import pytest


HEADER = """import std.mem.{ArenaMgr, ByteSize}
fn pass(arena: ArenaMgr) -> ArenaMgr { return arena }
"""


def test_forwarded_arena_is_new_each_iteration(kova):
    source = kova.source("fresh.kova", HEADER + """fn main() -> i64 {
    for i in 0..2 {
        let arena = ArenaMgr.create(ByteSize.b(4096))
        defer arena.destroy()
        let copy = pass(arena)
        assert_eq(copy.limit_bytes(), 4096)
    }
    return 42
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem", status=42)


@pytest.mark.parametrize("body", [
    """fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    for i in 0..2 {
        let copy = pass(arena)
        defer arena.destroy()
        let _ = copy.limit_bytes()
    }
    return 42
}""",
    """fn main() -> i64 {
    for i in 0..2 {
        let arena = ArenaMgr.create(ByteSize.b(4096))
        let old = arena
        arena.destroy()
        let _ = pass(old)
    }
    return 42
}""",
    """fn after(x: ArenaMgr, n: i64) -> ArenaMgr { return x }
fn retire(x: ArenaMgr) -> i64 { x.destroy(); return 0 }
fn main() -> i64 {
    let a = ArenaMgr.create(ByteSize.b(4096))
    return after(a, retire(a)).limit_bytes()
}""",
    """fn bad(x: ArenaMgr) -> ArenaMgr { defer x.destroy(); return x }
fn main() -> i64 {
    for i in 0..2 {
        let a = ArenaMgr.create(ByteSize.b(4096))
        let _ = bad(a)
    }
    return 42
}""",
])
def test_forwarding_does_not_rearm_a_retired_owner(kova, body):
    errors = kova.diagnostics(kova.source("stale.kova", HEADER + body))
    assert {error["code"] for error in errors} == {"E0707"}, errors


@pytest.mark.parametrize("declaration, read, write, cleanup", [
    ("let mut held: Option[ArenaMgr] = None",
     "if let Some(old) = held { return pass(old).limit_bytes() }",
     "held = Some(fresh)", "defer fresh.destroy()"),
    ("let mut held = parent",
     "if i > 0 { return pass(held).limit_bytes() }",
     "held = fresh", ""),
])
def test_loop_head_reads_preceding_iteration(kova, declaration, read, write, cleanup):
    tail = "" if cleanup else "fresh.destroy()"
    body = f"""fn main() -> i64 {{
    let parent = ArenaMgr.new(ByteSize.b(16384))
    defer parent.destroy()
    {declaration}
    for i in 0..2 {{
        let fresh = ArenaMgr.new(ByteSize.b(4096))
        {cleanup}
        {read}
        {write}
        {tail}
    }}
    return 42
}}
"""
    errors = kova.diagnostics(kova.source("carried.kova", HEADER + body))
    assert {e["code"] for e in errors} == {"E0707"}, errors


def test_loop_overwrite_before_read(kova):
    source = kova.source("overwrite.kova", HEADER + """fn main() -> i64 {
    let mut held: Option[ArenaMgr] = None
    for i in 0..2 {
        let fresh = ArenaMgr.new(ByteSize.b(4096))
        defer fresh.destroy()
        held = Some(fresh)
        let Some(current) = held else { return 1 }
        assert_eq(pass(current).limit_bytes(), 4096)
    }
    return 42
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem", status=42)
