"""Public arena creation and automatic local teardown."""


def test_explicit_unbounded_budget(kova):
    source = kova.source("budget.kova", """import std.mem.{ByteSize, ArenaMgr, ArenaRef}
fn main() {
    let bounded = ArenaMgr.new(ByteSize.b(4096))
    defer bounded.destroy()
    let explicit = ArenaMgr.unbounded()
    defer explicit.destroy()
    let Some(checked) = ArenaMgr.try_unbounded() else { assert_msg(false, "creation failed"); return }
    defer checked.destroy()
    assert_eq(bounded.limit_bytes(), 4096)
    assert_eq(explicit.limit_bytes(), 9223372036854775807)
    assert_eq(checked.limit_bytes(), explicit.limit_bytes())
    let before = explicit.used()
    assert(ArenaRef[i64].try_alloc(checked).is_some())
    assert_eq(explicit.used(), before)
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")
