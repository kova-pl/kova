"""Regression test for FINDING-1: CBPIR_OP_SIMD lowering in stackless coroutines.

Verifies `pir_coro_lower.kova` remaps tagged-args operands for `CBPIR_OP_SIMD`
(both value-returning SIMD ops and void-returning `CBPIR_SIMD_STORE`), across
non-suspending and cross-suspend coroutine frames under `--opt=0 --verify-llvm`
and `--opt=2`.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KOVA = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
KOVA = Path(os.environ.get("KOVA_BIN", str(DEFAULT_KOVA))).resolve()


CORO_SIMD_PROGRAM = r'''
import std.task.{TaskMgr}
import std.time.{Deadline}

fn coro_simd_worker(seed: u8) -> u8 {
    let a = builtin.splat_u8x16(seed)
    let b = builtin.splat_u8x16(5 as u8)
    let c = builtin.add_u8x16(a, b)
    let pre = c[0]
    yield()
    let d = builtin.splat_u8x16(pre)
    let e = builtin.add_u8x16(d, builtin.splat_u8x16(4 as u8))
    let buf: []mut u8 = [0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8]
    builtin.store_u8x16(buf, 0, e)
    return buf[0] + buf[15]
}

fn main() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || { let _ = 1 }).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()

    // Non-suspend SIMD in a function that triggers stackless coroutine lowering.
    let v: u8 = 7
    let y: u8 = v + (3 as u8)
    let a = builtin.splat_u8x16(y)
    let b = builtin.splat_u8x16(5 as u8)
    let c = builtin.add_u8x16(a, b)
    let out: []mut u8 = [0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8, 0 as u8]
    builtin.store_u8x16(out, 0, c)

    // Cross-suspend SIMD with void-returning SIMD store inside a stackless coroutine.
    let w = coro_simd_worker(7 as u8)
    println(f"r={out[0]},store={out[15]},w={w}")
}
'''


class TestW27CoroSimdLower(unittest.TestCase):
    def _run_mode(self, extra_flags: list[str]) -> None:
        with tempfile.TemporaryDirectory(prefix="kova_w27_coro_simd_") as tmp:
            src = Path(tmp) / "repro_coro_simd.kova"
            src.write_text(CORO_SIMD_PROGRAM, encoding="utf-8")
            cmd = [str(KOVA), "run", str(src), *extra_flags]
            env = os.environ.copy()
            env.pop("Z3_BIN", None)
            proc = subprocess.run(
                cmd,
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"command {' '.join(cmd)} failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertEqual(proc.stdout.strip(), "r=15,store=15,w=32")

    def test_stackless_coro_simd_opt0_verify_llvm(self) -> None:
        self._run_mode(["--opt=0", "--verify-llvm", "--coro-mode=stackless"])

    def test_stackless_coro_simd_opt2(self) -> None:
        self._run_mode(["--opt=2", "--coro-mode=stackless"])


if __name__ == "__main__":
    unittest.main()
