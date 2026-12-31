#!/usr/bin/env python3
"""Empirical LLVM 23 x86_64 FCA/ABI fixture checks against `llc` when installed."""

from pathlib import Path
import shutil
import subprocess
import unittest


def find_llc():
    p = shutil.which("llc")
    if p:
        return p
    brew = Path("/opt/homebrew/opt/llvm/bin/llc")
    return str(brew) if brew.is_file() else None


class TestX64AbiLlvmFixtures(unittest.TestCase):
    def _compile_ir(self, triple: str, ir: str) -> str:
        llc = find_llc()
        if not llc:
            self.skipTest("llc not available on this host")
        proc = subprocess.run(
            [llc, f"-mtriple={triple}", "-O1", "-o", "-"],
            input=ir,
            text=True,
            capture_output=True,
            check=True,
        )
        return proc.stdout

    def test_sysv_keel_text_7_leaves(self):
        ir = """
%keel.text = type { ptr, ptr, i32, [4 x i8], [0 x i64] }
define i64 @take_text(%keel.text %t, i64 %after) nounwind {
  %p0 = extractvalue %keel.text %t, 0
  %p1 = extractvalue %keel.text %t, 1
  %l = extractvalue %keel.text %t, 2
  %z = zext i32 %l to i64
  %a0 = ptrtoint ptr %p0 to i64
  %a1 = ptrtoint ptr %p1 to i64
  %s0 = add i64 %a0, %a1
  %s1 = add i64 %s0, %z
  %s2 = add i64 %s1, %after
  ret i64 %s2
}
"""
        asm = self._compile_ir("x86_64-unknown-linux-gnu", ir)
        self.assertIn("%rdi", asm)
        self.assertIn("%rsi", asm)
        self.assertIn("16(%rsp)", asm)  # after at entry [rsp+16] (outgoing [rsp+8])

    def test_fca_return_limits_sysv_and_win64(self):
        ir = """
define { i64, i64, i64, double, double } @ret_g3_f2(i64 %a, i64 %b, i64 %c, double %d, double %e) nounwind {
  %v1 = insertvalue { i64, i64, i64, double, double } poison, i64 %a, 0
  %v2 = insertvalue { i64, i64, i64, double, double } %v1, i64 %b, 1
  %v3 = insertvalue { i64, i64, i64, double, double } %v2, i64 %c, 2
  %v4 = insertvalue { i64, i64, i64, double, double } %v3, double %d, 3
  %v5 = insertvalue { i64, i64, i64, double, double } %v4, double %e, 4
  ret { i64, i64, i64, double, double } %v5
}
define { i64, i64, i64, i64 } @ret_g4(i64 %a, i64 %b, i64 %c, i64 %d) nounwind {
  %v1 = insertvalue { i64, i64, i64, i64 } poison, i64 %a, 0
  %v2 = insertvalue { i64, i64, i64, i64 } %v1, i64 %b, 1
  %v3 = insertvalue { i64, i64, i64, i64 } %v2, i64 %c, 2
  %v4 = insertvalue { i64, i64, i64, i64 } %v3, i64 %d, 3
  ret { i64, i64, i64, i64 } %v4
}
define { double, double, double } @ret_f3(double %a, double %b, double %c) nounwind {
  %v1 = insertvalue { double, double, double } poison, double %a, 0
  %v2 = insertvalue { double, double, double } %v1, double %b, 1
  %v3 = insertvalue { double, double, double } %v2, double %c, 2
  ret { double, double, double } %v3
}
"""
        for triple, sret_reg in (("x86_64-unknown-linux-gnu", "%rdi"), ("x86_64-pc-windows-msvc", "%rcx")):
            asm = self._compile_ir(triple, ir)
            g3f2_part = asm.split("ret_g3_f2:")[1].split("ret_g4:")[0]
            # Verify all 3 GPR return registers (RAX, RDX, RCX) and 2 XMM return registers (XMM0, XMM1).
            if triple.endswith("linux-gnu"):
                self.assertIn("movq\t%rdi, %rax", g3f2_part)
                self.assertIn("movq\t%rsi, %rdx", g3f2_part)
                self.assertIn("movq\t%rdx, %rcx", g3f2_part)
            else:
                self.assertIn("movq\t%rcx, %rax", g3f2_part)
                self.assertIn("movq\t%r8, %rcx", g3f2_part)
                self.assertIn("movaps\t%xmm3, %xmm0", g3f2_part)
                self.assertIn("movsd\t40(%rsp), %xmm1", g3f2_part)
            g4_part = asm.split("ret_g4:")[1].split("ret_f3:")[0]
            self.assertIn(f"movq\t{sret_reg}, %rax", g4_part)
            self.assertIn(f"24({sret_reg})" if sret_reg == "%rdi" else "24(%rax)", g4_part)
            f3_part = asm.split("ret_f3:")[1]
            self.assertIn("fldl", f3_part)

    def test_sysv_i128_5gpr_backfill(self):
        ir = """
@g0 = global i64 0
@g1 = global i64 0
@g2 = global i64 0
define void @i128_5gpr(i64 %a, i64 %b, i64 %c, i64 %d, i64 %e, i128 %x, i64 %after) nounwind {
  %lo = trunc i128 %x to i64
  %sh = lshr i128 %x, 64
  %hi = trunc i128 %sh to i64
  store i64 %lo, ptr @g0
  store i64 %hi, ptr @g1
  store i64 %after, ptr @g2
  ret void
}
"""
        asm = self._compile_ir("x86_64-unknown-linux-gnu", ir)
        # Verify exact value-to-location mapping: lo = 8(%rsp), hi = 16(%rsp), after = %r9.
        self.assertRegex(asm, r"movq\t8\(%rsp\), (%[a-z0-9]+)\n[\s\S]*?movq\tg0@GOTPCREL\(%rip\), (%[a-z0-9]+)\n\tmovq\t\1, \(\2\)")
        self.assertRegex(asm, r"movq\t16\(%rsp\), (%[a-z0-9]+)\n[\s\S]*?movq\tg1@GOTPCREL\(%rip\), (%[a-z0-9]+)\n\tmovq\t\1, \(\2\)")
        self.assertRegex(asm, r"movq\tg2@GOTPCREL\(%rip\), (%[a-z0-9]+)\n\tmovq\t%r9, \(\1\)")


if __name__ == "__main__":
    unittest.main()
