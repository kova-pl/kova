"""KOV-2132. Check invalid consumers without executing them."""

from pathlib import Path
import sys
import tempfile

from test_kov2131_policy_boundary import probe


def loans(compiler, root):
    header = """import std.mem.{ArenaMgr, ByteSize, ScopeArena, QuotaArenaMgr}
struct Item { value: i64 }
"""
    for name, create, retire in (
        ("reset", 'mut arena = ScopeArena.named(4096, "inner") catch { return }', "arena.reset()"),
        ("destroy", "arena = ArenaMgr.create(ByteSize.b(4096))", "arena.destroy()"),
        ("provider", "arena = QuotaArenaMgr.create(ByteSize.b(4096))", "unsafe { arena.reset() }"),
    ):
        start = header + f"""
fn consumer() {{
    let outer = ArenaMgr.create(ByteSize.b(4096))
    let {create}
    with (mem: outer) {{
        let old = new Item {{ value: 17 }}
        let item = with (mem: arena) {{ new Item {{ value: 42 }} }}
        let restored = new Item {{ value: 23 }}
"""
        end = """
        assert_eq(old.value + restored.value, 40)
    }
    outer.destroy()
}
"""
        read = "        assert_eq(item.value, 42)\n"
        release = "        " + retire + "\n"
        probe(compiler, root, name + "_idle", start + read + release + end)
        probe(compiler, root, name + "_live", start + release + read + end,
              "fn consumer", "E0712")

    probe(compiler, root, "wrong_placement", header + """
fn consumer() {
    let _ = new(42) Item { value: 1 }
}
""", "new(42)", "E0223")

    pair = header + """
fn id_arena(a: ArenaMgr) -> ArenaMgr { return a }
fn consumer(flag: bool) {
    let a = ArenaMgr.create(ByteSize.b(4096))
    let b = ArenaMgr.create(ByteSize.b(4096))
"""
    for kind, choice in (("branch", "if flag { a } else { b }"),
                         ("arms", "match flag { true => a, false => b }")):
        for retired in ("a", "b"):
            probe(compiler, root, kind + retired, pair + f"""
    let item = with (mem: {choice}) {{ new Item {{ value: 42 }} }}
    {retired}.destroy()
    assert_eq(item.value, 42)
}}
""", "fn consumer", "E0712")
    probe(compiler, root, "temporary", pair + """
    let item = with (mem: if flag { a } else { ArenaMgr.create(ByteSize.b(4096)) }) {
        new Item { value: 42 }
    }
    assert_eq(item.value, 42)
}
""", "new Item", "E0712")

    for name, setup, owner, release in (
        ("copy", "let other = a", "a", "other.destroy()"),
        ("returned", "let other = id_arena(a)", "a", "other.destroy()"),
        ("original", "let other = a", "other", "a.destroy()"),
        ("assigned", "let mut other = b\n    other = a", "other", "a.destroy()"),
        ("chain", "let other = a", "a", "let last = other\n    last.destroy()"),
    ):
        probe(compiler, root, name, pair + f"""
    {setup}
    let item = new({owner}) Item {{ value: 42 }}
    {release}
    assert_eq(item.value, 42)
}}
""", "fn consumer", "E0712")

    probe(compiler, root, "opaque_return", header + """
struct Boxed { handle: ArenaMgr }
fn unwrap(boxed: Boxed) -> ArenaMgr { return boxed.handle }
fn consumer() {
    let a = ArenaMgr.create(ByteSize.b(4096))
    let other = unwrap(Boxed { handle: a })
    let item = new(a) Item { value: 42 }
    other.destroy()
    assert_eq(item.value, 42)
}
""", "fn consumer", "E0712")

    probe(compiler, root, "reassigned", pair + """
    let mut other = a
    other = b
    let item = new(a) Item { value: 42 }
    other.destroy()
    assert_eq(item.value, 42)
}
""")
    for owner in ("a", "b"):
        probe(compiler, root, "conditional_" + owner, pair + f"""
    let mut other = a
    if flag {{ other = b }}
    let item = new({owner}) Item {{ value: 42 }}
    other.destroy()
    assert_eq(item.value, 42)
}}
""", "fn consumer", "E0712")

    reset_copy = header + """
fn consumer() {
    let arena = QuotaArenaMgr.create(ByteSize.b(4096))
    let other = arena
    let item = with (mem: arena) { new Item { value: 42 } }
    RELEASE
    assert_eq(item.value, 42)
}
"""
    probe(compiler, root, "copy_reset", reset_copy.replace("RELEASE", "unsafe { other.reset() }"),
          "fn consumer", "E0712")
    probe(compiler, root, "copy_idle", reset_copy.replace("RELEASE", "").replace(
        "assert_eq(item.value, 42)", "assert_eq(item.value, 42)\n    unsafe { other.reset() }"))

    probe(compiler, root, "local_callback", "import std.task.{Local}\n" + header + """
fn consumer(slot: Local[i64]) {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    let item = with (mem: arena) {
        let cb = || new Item { value: 42 }
        slot.with(1, cb)
    }
    arena.destroy()
    assert_eq(item.value, 42)
}
""", "fn consumer", "E0712")

    probe(compiler, root, "lent", "import std.task.{TaskMgr}\n" + header + """
fn consumer(mgr: TaskMgr) {
    let arena = ArenaMgr.create(ByteSize.b(65536))
    let item = with (mem: arena) {
        mgr.offload_cpu[ref Item](|| { return new Item { value: 37 } }) catch { return }
    }
    arena.destroy()
    assert_eq(item.value, 37)
}
""", "fn consumer", "E0712")

    probe(compiler, root, "escape", header + """
fn leak() -> ref Item {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    defer arena.destroy()
    return with (mem: arena) { new Item { value: 42 } }
}
""", "return with", "E0712")


def authority(compiler, root):
    # PolicyMgr calls Gate.admit via the real MemPolicy slot. Neither this
    # dispatch nor an enclosing unsafe block authorizes the nested closure.
    policy = """import std.mem.{ArenaMgr, MemManager, MemPolicy, PolicyMgr, PoolMgr}
struct Gate { pool: PoolMgr, env: ArenaMgr }
fn invoke(f: fn() -> void) { f() }
impl MemPolicy for Gate {
    pub fn admit(self, size: i64, align: i64) -> bool {
        with (mem: self.env) {
            ACTION
        }
        return true
    }
    pub fn record(self, size: i64, align: i64, success: bool) {}
}
fn request(pool: PoolMgr, gate: Gate) -> i64 {
    let mgr = PolicyMgr.new(pool, gate)
    with (mem: gate.env) {
        CALLER
        return mgr.alloc_bytes(8, 8)
    }
}
"""
    for name, action, caller, operation in (
        ("caller", "", "mgr.reset()", "mgr.reset()"),
        ("policy", "self.pool.reset()", "", "self.pool.reset()"),
        ("callback", "unsafe { invoke(|| { self.pool.reset() }) }", "", "self.pool.reset()"),
    ):
        body = policy.replace("ACTION", action).replace("CALLER", caller)
        probe(compiler, root, name + "_denied", body, operation)
        probe(compiler, root, name + "_explicit", body.replace(operation, "unsafe { " + operation + " }"))

    slots = """import std.task.{request_id}
fn bind() {
    let rid = request_id()
    with (rid: "request") {
        ACTION
    }
}
"""
    probe(compiler, root, "generated", slots.replace("ACTION", 'assert_eq(rid.get_or(""), "request")'))
    for method, action in (("push", 'let _ = rid.__push("other")'), ("pop", "rid.__pop(0)")):
        probe(compiler, root, "manual_" + method, slots.replace("ACTION", action), action, "E0925")

    for label in ("misspelled", "ordinary"):
        binding = f'with ({label}: "request") {{}}'
        probe(compiler, root, "unsupported_" + label,
              'fn bind() { let ordinary = 1\n    ' + binding + '\n}', binding, "E0202")

    task = """import std.task.{TaskMgr, TaskScope, deadline}
import std.time.{Deadline}
import std.mem.{ArenaMgr, PoolMgr}
fn observe(limit: Deadline) { let _ = limit.as_ns() }
fn submit(env: ArenaMgr, mgr: TaskMgr, limit: Deadline, group: TaskScope, pool: PoolMgr) {
    with (mem: env) {
        ACTION
    }
}
"""
    for name, action, code in (
        ("read_only", "(deadline() ?? Deadline.none()).cancel()", "E0201"),
        ("no_ambient_task", "with (task: mgr) { observe(limit) }", "E0202"),
        ("no_budget", "let _ = mgr.spawn(move || { observe() })", "E0202"),
        ("explicit_budget", "let _ = mgr.spawn(move || { observe(limit) })", None),
        ("explicit_cancel", "group.cancel()", None),
        ("spawn_denied", "unsafe { let _ = mgr.spawn(move || { pool.reset() }) }", "E0223"),
        ("spawn_explicit", "let _ = mgr.spawn(move || { unsafe { pool.reset() } })", None),
    ):
        probe(compiler, root, name, task.replace("ACTION", action), action if code else None, code)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        authority(Path(sys.argv[1]).resolve(), Path(directory))
        loans(Path(sys.argv[1]).resolve(), Path(directory))
