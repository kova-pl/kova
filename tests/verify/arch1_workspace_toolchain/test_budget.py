import re

from support import KOVA, KovaCase


class BudgetTests(KovaCase):
    def test_live_budget_trap(self):
        source = self.write("main.kova", """
extern "C" fn keel_chunk_mgr_create(budget: i64) -> i64
extern "C" fn keel_arena_alloc(manager: i64, size: i64) -> *mut u8

fn main() -> i64 {
    let arena = unsafe { keel_chunk_mgr_create(65536) }
    let first = unsafe { keel_arena_alloc(arena, 4096) }
    unsafe { *first = 17 }
    let second = unsafe { keel_arena_alloc(arena, 131072) }
    unsafe { *second = 18 }
    return 0
}
""")
        exe = self.root / "budget.exe"
        self.invoke(KOVA, "build", source, "-o", exe)
        trap = self.invoke(exe, expect=None)
        self.assertNotEqual(trap.returncode, 0)
        self.assertIn("MemManager budget exceeded", trap.stderr)
        self.assertIn("requested_bytes=131072", trap.stderr)
        # Accounting includes target-dependent chunk metadata.
        used = re.search(r"used_bytes=(\d+)", trap.stderr)
        self.assertIsNotNone(used, trap.stderr)
        self.assertTrue(4096 <= int(used[1]) <= 65536, trap.stderr)
        self.assertIn("budget_bytes=65536", trap.stderr)
        self.assertRegex(trap.stderr, r"#0 pc=0x[1-9a-f][0-9a-f]+")
