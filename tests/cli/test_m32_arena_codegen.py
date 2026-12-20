"""Inlined aggregate fields, checked offsets and aliased memory."""
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
APPLE_ARM64 = platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64")


class AggregateCodegen(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-m32-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def command(self, *args, source=""):
        result = subprocess.run(
            args, cwd=self.root, text=True, capture_output=True, input=source, timeout=270,
            env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_NO_CACHE="1", KOVA_DIRECT_TRACE="1"),
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result

    def compare(self, package, source, expected, *flags):
        src = self.root / "main.kova"
        src.write_text(f"package {package}\n{source}", encoding="utf-8")
        release = self.root / ("release.exe" if os.name == "nt" else "release")
        self.command(KOVA, "build", "--release", *flags, src, "-o", release)
        output = self.command(release).stdout
        self.assertEqual(output, expected)
        if APPLE_ARM64:
            direct = self.root / "direct"
            build = self.command(KOVA, "build", "--opt=0", "--backend=direct", *flags, src, "-o", direct)
            self.assertIn(f"pkg={package} backend=direct-aarch64", build.stderr)
            self.assertEqual(self.command(direct).stdout, output)
        return release

    def assembly(self, exe, symbol):
        asm = self.command("otool", "-tvV", exe).stdout
        function = re.search(rf"(?ms)^_keel_fn_{symbol}:\n(.*?)(?=^_|\Z)", asm)
        self.assertIsNotNone(function)
        return function.group(1)

    def test_checked_offset(self):
        exe = self.compare("offsets", """
import std.ffi.{out_i64}
import std.fmt.{fmt_u64}
extern "C" fn getchar() -> i32

@inline(never)
fn adjust(x: i64) -> i64 { return (x + 8) - 1 }

@inline(never)
fn unsigned_offset(x: u64) -> u64 {
    return (x + 8).wrapping_add(18446744073709551615)
}

@inline(never)
fn advance(x: i64, p: *mut i64, q: *mut i64) {
    let start = (x + 16 - 1) & -16
    unsafe {
        *p = start + 32
        *q = start + 31
    }
}

fn main() {
    let mut p = out_i64()
    let mut q = out_i64()
    let mode = unsafe { getchar() }
    if mode == 49 {
        print_i64(adjust(9223372036854775800))
    } else if mode == 50 {
        println(fmt_u64(unsigned_offset(18446744073709551608)))
    } else if mode == 51 {
        advance(9223372036854775776, p.as_mut_ptr(), q.as_mut_ptr())
    } else {
        print_i64(adjust(-9223372036854775808))
        print_i64(adjust(9223372036854775799))
        print_i64(adjust(-7))
        println(fmt_u64(unsigned_offset(18446744073709551607)))
        advance(17, p.as_mut_ptr(), q.as_mut_ptr())
        print_i64(p.get())
        print_i64(q.get())
        advance(-17, p.as_mut_ptr(), q.as_mut_ptr())
        print_i64(p.get())
        print_i64(q.get())
    }
}
""", "-9223372036854775801\n9223372036854775806\n0\n18446744073709551614\n64\n63\n16\n15\n")
        # The first two inputs overflow before cancellation. The third
        # overflows only when adding 32 to the aligned address.
        for mode in ("1", "2", "3"):
            with self.subTest(mode=mode):
                trap = subprocess.run(
                    [exe], input=mode, cwd=self.root, capture_output=True, text=True, timeout=270,
                    env=dict(os.environ, KEEL_CRASH_OUT=str(self.root / "trap")),
                )
                self.assertNotEqual(trap.returncode, 0)
                self.assertIn("arithmetic overflow", trap.stderr)
        if APPLE_ARM64:
            self.assertRegex(self.assembly(exe, "offsets__adjust"), r"\badd\s+x\d+, x\d+, #(?:0x)?7\b")
            # Only 32 is divisible by 16, so only that store can use x + 47.
            self.assertRegex(self.assembly(exe, "offsets__advance"), r"\badd\s+x\d+, x\d+, #(?:0x2f|47)\b")

    def test_inlined_tag_copy(self):
        exe = self.compare("tags", """
import std.mem.scope_arena.{ScopeArena}

@inline(never)
fn checksum(mut arena: ScopeArena) -> i64 {
    let mut tag: [24]u8 = [0; 24]
    let mut sum: i64 = 0
    for i in 0..128 {
        tag[0] = i as u8
        tag[23] = (2 * i) as u8
        let item = arena.alloc_slice_copy[u8](tag[..]) catch { return -1 }
        let first = arena.get_at[u8](item, 0) catch { return -2 }
        let last = arena.get_at[u8](item, 23) catch { return -3 }
        sum += (first as i64) + (last as i64)
    }
    return sum
}

fn main() {
    let mut a = ScopeArena.named(8192, "tags") catch { return }
    print_i64(checksum(mut a))
    let mut small = ScopeArena.named(64, "small") catch { return }
    print_i64(checksum(mut small))
}
""", "24384\n-1\n")
        if APPLE_ARM64:
            body = self.assembly(exe, "tags__checksum")
            # The copy remains observable, but neither the success discriminant
            # nor the two bytes just stored should need a byte load.
            self.assertRegex(body, r"\bstrb\b")
            self.assertNotRegex(body, r"\b(?:ldrb|ldurb|ldrsb|ldursb)\b|_memcpy\b")
            self.assertIn("scope_state_bump_slow", body)

    @unittest.skipIf(os.name == "nt", "uses a native cc object")
    def test_typed_raw_and_callback_aliases(self):
        obj = self.root / "invoke.o"
        self.command("cc", "-x", "c", "-", "-c", "-o", obj, source="""
#include <stdint.h>
void invoke(int64_t *p, void (*cb)(int64_t *)) { cb(p); }
""")
        self.compare("alias_checks", """
import std.ffi.{out_i64}
extern "C" fn invoke(p: *mut i64, cb: extern "C" fn(*mut i64) -> void)

@inline(never)
fn observe(p: *mut i64, q: *mut i64, addr: i64) -> i64 {
    let cb: extern "C" fn(*mut i64) -> void = |slot: *mut i64| {
        unsafe { *slot = *slot + 4 }
    }
    unsafe {
        *p = 1
        *q = 2
        let typed = *p
        ptr_store[i64](addr, 0, 3)
        let raw = *p
        invoke(q, cb)
        return 100 * typed + 10 * raw + ptr_load[i64](addr, 0)
    }
}

fn main() {
    let mut x = out_i64()
    let mut y = out_i64()
    let p = x.as_mut_ptr()
    let addr = unsafe { builtin.lossy_to[i64](builtin.addr(p)) }
    print_i64(observe(p, p, addr))
    print_i64(observe(p, y.as_mut_ptr(), addr))
}
""", "237\n133\n", f"--link-lib={obj}")


if __name__ == "__main__":
    unittest.main()
