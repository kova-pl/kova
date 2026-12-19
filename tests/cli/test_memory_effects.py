"""Memory operations in public UI owners may mutate without performing I/O."""


def test_arena_teardown_is_synchronous_and_non_io(kova):
    source = kova.source("arena.kova", """
import std.mem.{ArenaMgr}

@unique
struct Owner { arena: ArenaMgr }

impl Owner {
    @no_suspend
    pub fn destroy(self) { self.arena.destroy() }
}
impl Drop for Owner { fn drop(move self) { self.destroy() } }

fn main() { let owner = Owner { arena: ArenaMgr.default() } }
""")
    kova.run("run", source)


def test_public_vec_growth_is_non_io(kova):
    source = kova.source("queue.kova", """
import std.collections.{Vec}
pub fn enqueue(mut queue: Vec[i64]) {
    queue.push(1)
    queue.push(2)
}
fn main() {
    let mut queue = Vec[i64].with_capacity(1)
    enqueue(mut queue)
    assert_eq(queue[1], 2)
}
""")
    kova.run("run", source)


def test_user_foreign_declaration_does_not_inherit_sdk_effects(kova):
    source = kova.source("foreign.kova", """
@no_suspend
extern "C" fn memcpy(dst: *mut u8, src: *const u8, n: usize) -> *mut u8
pub fn copy(dst: *mut u8, src: *const u8, n: usize) {
    let ptr = unsafe { memcpy(dst, src, n) }
}
fn main() {}
""")
    errors = kova.diagnostics(source)
    assert {e["code"] for e in errors} == {"E0238"}, errors
