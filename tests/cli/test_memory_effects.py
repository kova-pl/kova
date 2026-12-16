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
