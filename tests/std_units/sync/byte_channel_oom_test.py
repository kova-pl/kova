"""Native OOM fault-injection tests for ByteBoundedChannel slot page growth."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
COMPILER = Path(
    os.environ.get("KOVA_BIN") or os.environ.get("KOVA") or (ROOT / "build/kova")
).resolve()


C_OOM_SHIM = r"""
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

static int g_oom_armed = 0;
static int64_t g_oom_remaining = 0;
static int64_t g_oom_hits = 0;
static int64_t g_live_blocks = 0;

void bc_oom_arm(int64_t fail_after_allocs) {
    g_oom_armed = 1;
    g_oom_remaining = fail_after_allocs > 0 ? fail_after_allocs : 0;
    g_oom_hits = 0;
}

void bc_oom_disarm(void) {
    g_oom_armed = 0;
}

int64_t bc_oom_hits(void) {
    return g_oom_hits;
}

int64_t bc_oom_live_blocks(void) {
    return g_live_blocks;
}

static int bc_should_fail(void) {
    if (!g_oom_armed) {
        return 0;
    }
    if (g_oom_remaining == 0) {
        g_oom_armed = 0;
        ++g_oom_hits;
        return 1;
    }
    --g_oom_remaining;
    return 0;
}

void *bc_inject_malloc(size_t size) {
    if (bc_should_fail()) {
        return NULL;
    }
    void *ptr = malloc(size);
    if (ptr) {
        ++g_live_blocks;
    }
    return ptr;
}

void *bc_inject_calloc(size_t count, size_t size) {
    if (bc_should_fail()) {
        return NULL;
    }
    void *ptr = calloc(count, size);
    if (ptr) {
        ++g_live_blocks;
    }
    return ptr;
}

void *bc_inject_realloc(void *ptr, size_t size) {
    if (bc_should_fail()) {
        return NULL;
    }
    void *next = realloc(ptr, size);
    if (!ptr && next) {
        ++g_live_blocks;
    } else if (ptr && size == 0) {
        --g_live_blocks;
    }
    return next;
}

void bc_inject_free(void *ptr) {
    if (ptr) {
        --g_live_blocks;
    }
    free(ptr);
}
"""


KOVA_OOM_HARNESS = r"""
import std.bytes.bytesize.{ByteSize}
import std.collections.{Vec}
import std.io.{println}
import std.sync.byte_channel.{ByteBoundedChannel, ByteChanErr, ByteReservation}
import std.time.{Deadline}

extern "C" fn bc_oom_arm(fail_after_allocs: i64)
extern "C" fn bc_oom_disarm()
extern "C" fn bc_oom_hits() -> i64
extern "C" fn bc_oom_live_blocks() -> i64

fn is_oom(err: ByteChanErr) -> bool {
    return match err {
        ByteChanErr.OutOfMemory => true,
        _ => false,
    }
}

fn test_first_page_oom() {
    let ch = ByteBoundedChannel[i64].new(64)
    let baseline = unsafe { bc_oom_live_blocks() }

    // Allocation 0 is ByteNode in prepare_request; allocation 1 is page 1 in byte_grow_slots.
    unsafe { bc_oom_arm(1) }
    let res = ch.try_reserve_bytes(ByteSize.b(1))
    unsafe { bc_oom_disarm() }

    assert_eq(unsafe { bc_oom_hits() }, 1)
    assert(match res { Err(err) => is_oom(err), Ok(_) => false })
    // Request node must have been freed cleanly.
    assert_eq(unsafe { bc_oom_live_blocks() }, baseline)

    // Channel mutex must be unlocked and channel fully usable.
    let snap = ch.snapshot()
    assert_eq(snap.live_reservations, 0)
    assert_eq(snap.reserved_bytes, 0)
    assert_eq(snap.used_bytes, 0)
    assert(!snap.closed)

    // Also verify try_send and reserve_until propagate OOM without deadlocking or leaking.
    unsafe { bc_oom_arm(1) }
    let send_res = ch.try_send(ByteSize.b(2), 77)
    unsafe { bc_oom_disarm() }
    assert_eq(unsafe { bc_oom_hits() }, 1)
    assert(match send_res { Err(err) => is_oom(err), Ok(_) => false })
    assert_eq(unsafe { bc_oom_live_blocks() }, baseline)

    unsafe { bc_oom_arm(1) }
    let wait_res = ch.reserve_until(ByteSize.b(3), Deadline.none())
    unsafe { bc_oom_disarm() }
    assert_eq(unsafe { bc_oom_hits() }, 1)
    assert(match wait_res { Err(err) => is_oom(err), Ok(_) => false })
    assert_eq(unsafe { bc_oom_live_blocks() }, baseline)

    // Normal operation succeeds afterwards.
    let Ok(move ok_claim) = ch.try_reserve_bytes(ByteSize.b(4)) else { assert(false); return }
    assert(ch.send(move ok_claim, 42).is_ok())
    assert_eq(ch.try_recv() catch { -1 }, 42)
    ch.close()
    // Re-create to verify destroy() frees cleanly.
    let ch2 = ByteBoundedChannel[i64].new(64)
    ch2.destroy()
}

fn test_second_page_oom() {
    let ch = ByteBoundedChannel[i64].new(64)
    let mut claims = Vec[ByteReservation].with_capacity(40)
    for _i in 0..32 {
        let Ok(move claim) = ch.try_reserve_bytes(ByteSize.b(1)) else { assert(false); return }
        claims.push(move claim)
    }
    let baseline = unsafe { bc_oom_live_blocks() }
    assert_eq(ch.snapshot().live_reservations, 32)
    assert_eq(ch.snapshot().reserved_bytes, 32)

    // 33rd reservation hits page 2 in byte_grow_slots (allocation 1 after ByteNode).
    unsafe { bc_oom_arm(1) }
    let res = ch.try_reserve_bytes(ByteSize.b(1))
    unsafe { bc_oom_disarm() }

    assert_eq(unsafe { bc_oom_hits() }, 1)
    assert(match res { Err(err) => is_oom(err), Ok(_) => false })
    assert_eq(unsafe { bc_oom_live_blocks() }, baseline)

    // Existing 32 reservations intact and mutex unlocked.
    let snap = ch.snapshot()
    assert_eq(snap.live_reservations, 32)
    assert_eq(snap.reserved_bytes, 32)
    assert_eq(snap.used_bytes, 0)
    assert(!snap.closed)

    // Retry succeeds and allocates page 2 cleanly.
    let Ok(move extra) = ch.try_reserve_bytes(ByteSize.b(1)) else { assert(false); return }
    claims.push(move extra)
    assert_eq(ch.snapshot().live_reservations, 33)
    assert_eq(ch.snapshot().reserved_bytes, 33)

    let mut sent: i64 = 0
    while claims.len() > 0 {
        let Some(move claim) = claims.pop() else { assert(false); return }
        if sent == 0 {
            assert(ch.send(move claim, 99).is_ok())
        } else {
            assert(claim.release().is_ok())
        }
        sent += 1
    }
    assert_eq(ch.try_recv() catch { -1 }, 99)
    assert_eq(ch.snapshot().live_reservations, 0)
    assert_eq(ch.snapshot().reserved_bytes, 0)
    assert_eq(ch.snapshot().used_bytes, 0)
    ch.destroy()
}

fn main() {
    test_first_page_oom()
    test_second_page_oom()
    println("byte_channel_oom PASS")
}
"""


def find_objcopy():
    for name in ("llvm-objcopy", "objcopy"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        "/opt/homebrew/opt/llvm/bin/llvm-objcopy",
        "/usr/local/opt/llvm/bin/llvm-objcopy",
    ):
        if Path(candidate).exists():
            return candidate
    return None


class ByteChannelOomTest(unittest.TestCase):
    def execute(self, *args):
        run = subprocess.run(
            args,
            cwd=ROOT,
            timeout=280,
            capture_output=True,
            text=True,
            env=dict(
                os.environ,
                KOVA_SOURCE_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
            ),
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run.stdout.splitlines()

    def test_slot_page_oom_keeps_mutex_unlocked(self):
        objcopy = find_objcopy()
        cc = shutil.which("clang") or shutil.which("cc")
        build_dir = COMPILER.parent
        if build_dir.name == "stage1-bin":
            build_dir = build_dir.parent
        libraries = [build_dir / lib for lib in ("libkova_rt.a", "libkova_rt_core.a")]
        if not COMPILER.exists() or not objcopy or not cc or not all(p.exists() for p in libraries):
            self.skipTest("requires kova compiler, objcopy, C compiler, and native runtime archives")

        prefix = "_" if sys.platform == "darwin" else ""
        redefine_flags = []
        for name in ("malloc", "calloc", "realloc", "free"):
            redefine_flags.extend(["--redefine-sym", f"{prefix}{name}={prefix}bc_inject_{name}"])
        link_flags = ["-lpthread", "-lm", "-ldl"] if sys.platform.startswith("linux") else []
        if sys.platform == "darwin":
            link_flags.append("-Wl,-no_fixup_chains")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            kova_src = tmp_path / "byte_channel_oom_harness.kova"
            c_src = tmp_path / "bc_oom_shim.c"
            raw_obj = tmp_path / "harness.o"
            hooked_obj = tmp_path / "harness_hooked.o"
            exe = tmp_path / "byte_channel_oom_test"

            kova_src.write_text(KOVA_OOM_HARNESS, encoding="utf-8")
            c_src.write_text(C_OOM_SHIM, encoding="utf-8")

            self.execute(COMPILER, "build", kova_src, "--emit-obj", "-o", raw_obj)
            self.execute(objcopy, *redefine_flags, raw_obj, hooked_obj)
            self.execute(cc, "-O1", c_src, hooked_obj, *libraries, *link_flags, "-o", exe)

            lines = self.execute(exe)
            self.assertEqual(lines, ["byte_channel_oom PASS"])


if __name__ == "__main__":
    unittest.main()
