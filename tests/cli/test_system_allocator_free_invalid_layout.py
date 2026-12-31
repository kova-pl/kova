"""SystemAllocator.free must fail fast on invalid layouts rather than corrupting the heap."""


def _combined_text(result) -> str:
    out = result.stdout.decode("utf-8", errors="replace") if isinstance(result.stdout, bytes) else (result.stdout or "")
    err = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else (result.stderr or "")
    return out + err


def test_system_allocator_free_invalid_layout_zero_align_traps(kova):
    src = kova.source("bad_free_zero.kova", """import std.alloc.{Allocator, Layout, SystemAllocator}
fn main() {
    let mut system = SystemAllocator.new()
    let ptr = system.alloc(Layout.of(64, 64)) catch 0
    assert(ptr != 0)
    system.free(ptr, Layout.of(64, 0))
}
""")
    result = kova.run("run", src, status=None)
    assert result.returncode != 0
    assert result.returncode not in (-11, 139)
    assert "invalid layout in SystemAllocator.free" in _combined_text(result)


def test_system_allocator_free_invalid_layout_negative_align_traps(kova):
    src = kova.source("bad_free_neg.kova", """import std.alloc.{Allocator, Layout, SystemAllocator}
fn main() {
    let mut system = SystemAllocator.new()
    let ptr = system.alloc(Layout.of(64, 64)) catch 0
    assert(ptr != 0)
    system.free(ptr, Layout.of(64, -8))
}
""")
    result = kova.run("run", src, status=None)
    assert result.returncode != 0
    assert result.returncode not in (-11, 139)
    assert "invalid layout in SystemAllocator.free" in _combined_text(result)


def test_system_allocator_overaligned_sanitized_no_leak(kova):
    src = kova.source("good_overaligned.kova", """import std.alloc.{Allocator, Layout, SystemAllocator}
fn main() {
    let mut system = SystemAllocator.new()
    let layout = Layout.of(64, 64)
    let ptr = system.alloc(layout) catch 0
    assert(ptr != 0)
    assert_eq(ptr % 64, 0)
    system.free(0, Layout.of(64, 0))
    system.free(ptr, layout)
    assert_eq(system.live_bytes(), 0)
}
""")
    kova.run("run", src, "--verify-llvm", "--sanitize=mem")
