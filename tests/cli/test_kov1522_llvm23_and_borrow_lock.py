"""KOV-1522: LLVM 23 !invariant.load whitelist, zero C-TBAA, O0/O2/O3 freeze-thaw soundness,
and @unique container .as_slice() source-owner borrow lock tests."""

import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class Kov1522Llvm23AndBorrowLockTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-kov1522-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def test_inline_always_freeze_as_slice_try_thaw_set_freeze_get_o0_o2_o3(self):
        source = self.kova.source("freeze_thaw_roundtrip.kova", """
import std.mem.{BufferBuilder, Block, SharedBuffer, BlockErr}

fn cycle_once(initial: i64, updated: i64) -> Result[i64, BlockErr] {
    let mut b = try BufferBuilder[i64].new(2, 8)
    try b.write_next(initial + 0)
    try b.write_next(initial + 1)
    let blk = try (move b).finish()
    let frozen1 = try (move blk).freeze()
    let before = frozen1.as_slice()[0]
    assert(before == initial)
    let before_get = try frozen1.get(0)
    assert(before_get == initial)

    let mut thawed = (move frozen1).try_thaw() catch _ { return Err(BlockErr.SharedThawForbidden) }
    try thawed.set(0, updated + 0)
    let frozen2 = try (move thawed).freeze()
    let after = try frozen2.get(0)
    let after_slice = frozen2.as_slice()[0]
    assert(after == updated)
    assert(after_slice == updated)
    let _ = (move frozen2).release()
    return Ok(after)
}

fn main() -> i64 {
    let v = cycle_once(11, 97) catch _ { return 1 }
    if v != 97 { return 2 }
    return 0
}
""")
        # Verify runtime soundness at O0, O2, and O3
        for opt_flag in ("--opt=0", "--opt=2", "--opt=3"):
            with self.subTest(opt=opt_flag):
                out_bin = self.kova.directory / f"freeze_thaw_{opt_flag.replace('--opt=', 'O')}"
                self.kova.run("build", source, opt_flag, "-o", out_bin)
                res = self.kova.run_command([str(out_bin)]) if hasattr(self.kova, "run_command") else None
                if res is None:
                    import subprocess
                    proc = subprocess.run([str(out_bin)], check=False, capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, msg=f"{opt_flag} failed: {proc.stdout}\n{proc.stderr}")

        # Verify LLVM IR contracts: zero illegal !invariant.load on payload loads, zero structured C-TBAA
        ir_out = self.kova.run("check", "--emit-llvm", source).stdout
        if isinstance(ir_out, bytes):
            ir_out = ir_out.decode("utf-8", errors="replace")
        for line in ir_out.splitlines():
            if "!invariant.load" in line:
                self.assertTrue(
                    "load ptr, ptr " in line or "@.rodata" in line,
                    msg=f"Illegal !invariant.load on non-vtable/non-rodata load: {line}",
                )
            self.assertNotIn("llvm.invariant.start", line)
            self.assertNotIn("llvm.invariant.end", line)
            self.assertNotIn('!"Simple C/C++ TBAA"', line)
            self.assertNotIn('!"omnipotent char"', line)

    def test_unique_as_slice_positive_scoped_and_param_view_zero_lifetime(self):
        source = self.kova.source("positive_as_slice.kova", """
import std.mem.{BufferBuilder, Block, SharedBuffer, BlockErr}

struct ColsView {
    data: []i64,
}

fn passthrough_view(v: ColsView) -> ColsView {
    return v
}

fn run_ok() -> Result[i64, BlockErr] {
    let mut b = try BufferBuilder[i64].new(2, 8)
    try b.write_next(10)
    try b.write_next(20)
    let blk = try (move b).finish()
    let s1 = blk.as_slice()
    let sum1 = s1[0] + s1[1]
    // Borrow s1 ends here; freeze is now allowed.
    let buf = try (move blk).freeze()
    let v = passthrough_view(ColsView { data: buf.as_slice() })
    let sum2 = v.data[0] + v.data[1]
    // Borrow v ends here; try_thaw is now allowed.
    let thawed = (move buf).try_thaw() catch _ { return Err(BlockErr.SharedThawForbidden) }
    (move thawed).drop()
    return Ok(sum1 + sum2)
}

fn main() -> i64 {
    let total = run_ok() catch _ { return 1 }
    return if total == 60 { 0 } else { 2 }
}
""")
        self.kova.run("run", source)

    def test_unique_try_thaw_while_as_slice_live_rejected(self):
        source = self.kova.source("thaw_during_slice.kova", """
import std.mem.{BufferBuilder, BlockErr}

fn bad() -> Result[i64, BlockErr] {
    let mut b = try BufferBuilder[i64].new(1, 8)
    try b.write_next(42)
    let blk = try (move b).finish()
    let buf = try (move blk).freeze()
    let s = buf.as_slice()
    let thawed = (move buf).try_thaw() catch _ { return Err(BlockErr.SharedThawForbidden) }
    (move thawed).drop()
    return Ok(s[0])
}
""")
        codes = [d["code"] for d in self.kova.diagnostics(source)]
        self.assertIn("E0707", codes)

    def test_unique_freeze_while_struct_containing_slice_live_rejected(self):
        source = self.kova.source("freeze_during_struct_view.kova", """
import std.mem.{BufferBuilder, BlockErr}

struct ColsView {
    data: []i64,
}

fn bad() -> Result[i64, BlockErr] {
    let mut b = try BufferBuilder[i64].new(1, 8)
    try b.write_next(7)
    let blk = try (move b).finish()
    let v = ColsView { data: blk.as_slice() }
    let buf = try (move blk).freeze()
    let _ = (move buf).release()
    return Ok(v.data[0])
}
""")
        codes = [d["code"] for d in self.kova.diagnostics(source)]
        self.assertIn("E0707", codes)

    def test_unique_destroy_while_enum_containing_slice_live_rejected(self):
        source = self.kova.source("destroy_during_enum_view.kova", """
import std.mem.{BufferBuilder, BlockErr}

enum SliceWrap {
    Live([]i64),
}

fn bad() -> Result[i64, BlockErr] {
    let mut b = try BufferBuilder[i64].new(1, 8)
    try b.write_next(9)
    let blk = try (move b).finish()
    let buf = try (move blk).freeze()
    let wrapped = SliceWrap.Live(buf.as_slice())
    let _ = (move buf).release()
    return match wrapped {
        SliceWrap.Live(data) => Ok(data[0]),
    }
}
""")
        codes = [d["code"] for d in self.kova.diagnostics(source)]
        self.assertIn("E0707", codes)

    def test_unique_as_slice_escape_via_return_or_result_rejected(self):
        source = self.kova.source("escape_result_slice.kova", """
import std.mem.{BufferBuilder, BlockErr}

fn leak_result() -> Result[[]i64, BlockErr] {
    let mut b = try BufferBuilder[i64].new(1, 8)
    try b.write_next(1)
    let blk = try (move b).finish()
    let buf = try (move blk).freeze()
    return Ok(buf.as_slice())
}
""")
        codes = [d["code"] for d in self.kova.diagnostics(source)]
        self.assertTrue(
            "E0707" in codes or "E0712" in codes,
            msg=f"Expected E0707 or E0712 on escaping as_slice in Result, got {codes}",
        )


if __name__ == "__main__":
    unittest.main()
