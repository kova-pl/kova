"""LLVM IR and negative diagnostic tests for struct layout, @repr, @cold, likely/unlikely, assume, and prefetch."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def run_kova(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("KOVA_NO_CACHE", "1")
    return subprocess.run(
        [str(KOVA), *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
    )


def extract_function_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR for function {fn_suffix!r}")
    return match.group(0)


IR_TEST_SOURCE = """\
package layout_ir_test

struct Reordered {
    a: u8,
    b: u64,
    c: u8,
}

@repr(C)
struct CLayout {
    a: u8,
    b: u64,
    c: u8,
}

@repr(transparent)
struct WrapF32 {
    _z: (),
    val: f32,
}

@cold
pub fn cold_helper(x: i64) -> i64 {
    return x + 1
}

pub fn branch_hints(x: i64) -> i64 {
    if builtin.likely(x > 0) {
        return 1
    }
    if builtin.unlikely(x < -10) {
        return cold_helper(x)
    }
    return 0
}

pub fn assume_eliminates_check(x: i64) -> i64 {
    builtin.assume(x >= 10)
    if x < 5 {
        return 999
    }
    return x + 1
}

extern "C" fn take_transparent(w: WrapF32) -> WrapF32

pub fn transparent_abi(w: WrapF32) -> WrapF32 {
    return unsafe { take_transparent(w) }
}

pub fn prefetch_helpers(s: []u64, p: *const u64) {
    s.prefetch_read(1)
    unsafe {
        builtin.prefetch_read(p, 3)
    }
}

pub fn main() -> i32 {
    if builtin.size_of[Reordered]() != 16 { return 1 }
    if builtin.size_of[CLayout]() != 24 { return 2 }
    return 0
}
"""

INVALID_TRANSPARENT_SOURCE = """\
package invalid_transparent

@repr(transparent)
struct TwoFields {
    a: i32,
    b: i32,
}

pub fn main() -> i32 {
    return 0
}
"""


class LayoutColdAssumePrefetchTests(unittest.TestCase):
    def test_emit_llvm_debug_and_release_proofs(self) -> None:
        if not KOVA.exists():
            self.skipTest(f"KOVA_BIN not found: {KOVA}")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "ir_test.kova"
            src.write_text(IR_TEST_SOURCE, encoding="utf-8")

            res_dbg = run_kova(
                ["check", str(src), "--backend=llvm", "--emit-llvm", "--opt=0"],
                tmp_path,
            )
            self.assertEqual(res_dbg.returncode, 0, res_dbg.stdout + res_dbg.stderr)
            ir_dbg = res_dbg.stdout.replace("\r\n", "\n")

            # @cold attribute
            cold_ir = extract_function_ir(ir_dbg, "cold_helper")
            group = re.search(r"\)\s+#(\d+)\b", cold_ir.splitlines()[0])
            self.assertIsNotNone(group, cold_ir.splitlines()[0])
            self.assertRegex(ir_dbg, rf"(?m)^attributes #{group[1]} = \{{[^}}\n]*\bcold\b[^}}\n]*\}}")

            # likely/unlikely -> llvm.expect.i1
            hints_ir = extract_function_ir(ir_dbg, "branch_hints")
            self.assertIn("@llvm.expect.i1", hints_ir)

            # @repr(transparent) matches inner f32 ABI
            self.assertRegex(ir_dbg, r"(?m)^declare [^\n]*?\bfloat @take_transparent\(float\)")
            self.assertIn("@take_transparent(", extract_function_ir(ir_dbg, "transparent_abi"))

            # prefetch_read -> llvm.prefetch
            pref_ir = extract_function_ir(ir_dbg, "prefetch_helpers")
            self.assertIn("@llvm.prefetch", pref_ir)

            # Release mode: assume emits llvm.assume or eliminates dead branch
            res_rel = run_kova(
                ["check", str(src), "--backend=llvm", "--emit-llvm", "--opt=2"],
                tmp_path,
            )
            self.assertEqual(res_rel.returncode, 0, res_rel.stdout + res_rel.stderr)
            ir_rel = res_rel.stdout.replace("\r\n", "\n")
            assume_ir = extract_function_ir(ir_rel, "assume_eliminates_check")
            self.assertNotIn("999", assume_ir)

    def test_transparent_rejects_two_non_zst_fields(self) -> None:
        self.check_invalid_transparent(INVALID_TRANSPARENT_SOURCE)

    def test_transparent_rejects_aligned_field(self) -> None:
        self.check_invalid_transparent("""\
package invalid_alignment

@repr(transparent)
struct Aligned {
    @repr(align: 32)
    value: f32,
}

pub fn main() -> i32 { return 0 }
""")

    def check_invalid_transparent(self, source: str) -> None:
        if not KOVA.exists():
            self.skipTest(f"KOVA_BIN not found: {KOVA}")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "bad_transparent.kova"
            src.write_text(source, encoding="utf-8")
            res = run_kova(["check", str(src)], tmp_path)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("E0225", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
