"""End-to-end CLI regression tests for R27-05: non-local `builtin.stack_addr`
CBPIR address-taking semantics across places, rvalues, side-effecting calls,
SSA/function-index collision resistance, and LLVM vs Direct AArch64 parity."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
IS_AARCH64_HOST = (
    platform.system() in ("Darwin", "Linux")
    and platform.machine().lower() in ("arm64", "aarch64")
)


def resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN", "")
    if env_bin:
        return Path(env_bin).resolve()
    for cand in (
        ROOT / "build" / "kova",
        ROOT / "build" / "kova-m22-arm64",
        ROOT / "build" / "kova-stage3",
    ):
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError("Set KOVA_BIN or build build/kova first")


def resolve_rt_lib() -> str:
    env_rt = os.environ.get("KEEL_RT_LIB", "")
    if env_rt and Path(env_rt).exists():
        return env_rt
    for cand in (
        ROOT / "build" / "libkeel_rt.a",
        ROOT.parent / "keel-wt-m20-cutover" / "build" / "libkeel_rt.a",
    ):
        if cand.exists():
            return str(cand)
    return ""


class R27StackAddrTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova_bin()
        cls.rt_lib = resolve_rt_lib()

    def base_env(self, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_GLOBAL_CACHE_DIR": str(cache_dir),
            "KEEL_GLOBAL_CACHE_DIR": str(cache_dir),
            "KOVA_LOCAL_CACHE_DIR": str(cache_dir / "local"),
            "KEEL_LOCAL_CACHE_DIR": str(cache_dir / "local"),
            "KOVA_DIRECT_TRACE": "1",
        }
        if self.rt_lib:
            env["KEEL_RT_LIB"] = self.rt_lib
        if extra:
            env.update(extra)
        return env

    def build_and_run_case(
        self, name: str, source: str, expected_stdout: str, require_direct: bool = False
    ) -> None:
        with tempfile.TemporaryDirectory(prefix=f"r27-stack-addr-{name}-") as td:
            p = Path(td)
            src = p / f"{name}.kova"
            src.write_text(source, encoding="utf-8")
            bin_llvm = p / f"{name}_llvm"
            bin_direct = p / f"{name}_direct"

            r_llvm = subprocess.run(
                [
                    str(self.kova),
                    "build",
                    "--backend=llvm",
                    "--opt=0",
                    str(src),
                    "-o",
                    str(bin_llvm),
                ],
                env=self.base_env(p / "cache-llvm"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(
                r_llvm.returncode,
                0,
                f"llvm build failed for {name}:\n{r_llvm.stdout}\n{r_llvm.stderr}",
            )

            run_llvm = subprocess.run(
                [str(bin_llvm)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                run_llvm.returncode,
                0,
                f"llvm binary exited non-zero for {name}:\n{run_llvm.stdout}\n{run_llvm.stderr}",
            )
            self.assertEqual(
                run_llvm.stdout,
                expected_stdout,
                f"llvm stdout mismatch for {name}",
            )

            if require_direct or IS_AARCH64_HOST:
                r_direct = subprocess.run(
                    [
                        str(self.kova),
                        "build",
                        "--backend=direct-strict",
                        "--opt=0",
                        str(src),
                        "-o",
                        str(bin_direct),
                    ],
                    env=self.base_env(p / "cache-direct"),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(
                    r_direct.returncode,
                    0,
                    f"direct-strict build failed for {name}:\n{r_direct.stdout}\n{r_direct.stderr}",
                )
                self.assertIn(
                    "backend=direct-aarch64",
                    r_direct.stderr,
                    f"direct-strict must not fall back to LLVM for {name}:\n{r_direct.stderr}",
                )

                run_direct = subprocess.run(
                    [str(bin_direct)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(
                    run_direct.returncode,
                    run_llvm.returncode,
                    f"exit code mismatch between direct-strict and llvm for {name}",
                )
                self.assertEqual(
                    run_direct.stdout,
                    run_llvm.stdout,
                    f"stdout mismatch between direct-strict and llvm for {name}",
                )

    def test_01_local_int_addr_write_mutates_original(self) -> None:
        self.build_and_run_case(
            "local_int",
            """
fn main() {
    let mut x: i64 = 10
    unsafe {
        let p = builtin.stack_addr(x)
        *p = 77
    }
    print_i64(x)
}
""",
            "77\n",
        )

    def test_02_struct_field_addr_write_preserves_siblings(self) -> None:
        self.build_and_run_case(
            "struct_field",
            """
struct Triple {
    a: i64,
    b: i64,
    c: i64,
}

fn main() {
    let mut s = Triple { a: 11, b: 22, c: 33 }
    unsafe {
        let pb = builtin.stack_addr(s.b)
        *pb = 99
    }
    print_i64(s.a)
    print_i64(s.b)
    print_i64(s.c)
}
""",
            "11\n99\n33\n",
        )

    def test_03_array_element_addr_write_preserves_neighbors(self) -> None:
        self.build_and_run_case(
            "array_elem",
            """
fn main() {
    let mut arr: [4]i64 = [10, 20, 30, 40]
    let idx: i64 = 2
    unsafe {
        let p1 = builtin.stack_addr(arr[1])
        *p1 = 200
        let p2 = builtin.stack_addr(arr[idx])
        *p2 = 300
    }
    print_i64(arr[0])
    print_i64(arr[1])
    print_i64(arr[2])
    print_i64(arr[3])
}
""",
            "10\n200\n300\n40\n",
        )

    def test_04_struct_rvalue_addr_deref_matches_value(self) -> None:
        self.build_and_run_case(
            "struct_rvalue",
            """
struct Pair {
    x: i64,
    y: i64,
}

fn main() {
    let mut rx: i64 = 0
    let mut ry: i64 = 0
    unsafe {
        let p = builtin.stack_addr(Pair { x: 17, y: 29 })
        let v = *p
        rx = v.x
        ry = v.y
    }
    print_i64(rx)
    print_i64(ry)
}
""",
            "17\n29\n",
        )

    def test_05_call_return_addr_evaluates_once(self) -> None:
        self.build_and_run_case(
            "call_return",
            """
fn produce(calls: *mut i64) -> i64 {
    unsafe {
        *calls = *calls + 1
    }
    return 1234
}

fn main() {
    let mut calls: i64 = 0
    let mut loaded: i64 = 0
    unsafe {
        let cptr = builtin.stack_addr(calls)
        let rptr = builtin.stack_addr(produce(cptr))
        loaded = *rptr
    }
    print_i64(calls)
    print_i64(loaded)
}
""",
            "1\n1234\n",
        )

    def test_06_arithmetic_expr_addr_returns_expected_value(self) -> None:
        self.build_and_run_case(
            "arith_expr",
            """
fn main() {
    let a: i64 = 14
    let b: i64 = 5
    let mut val: i64 = 0
    unsafe {
        let p = builtin.stack_addr(a * 3 + b)
        val = *p
    }
    print_i64(val)
}
""",
            "47\n",
        )

    def test_07_ssa_id_colliding_with_function_index_does_not_reference_fn(self) -> None:
        self.build_and_run_case(
            "ssa_fn_index_collision",
            """
fn f0() -> i64 { return 100 }
fn f1() -> i64 { return 101 }
fn f2() -> i64 { return 102 }
fn f3() -> i64 { return 103 }
fn f4() -> i64 { return 104 }
fn f5() -> i64 { return 105 }
fn f6() -> i64 { return 106 }
fn f7() -> i64 { return 107 }

fn main() {
    // Early SSA Value IDs (0..7) numerically collide with valid function indices
    // f0..f7. Taking stack_addr of a non-local expression must yield a writable
    // stack slot rather than a function pointer from CBPIR_OP_ADDRESS_OF.
    let mut before: i64 = 0
    let mut after: i64 = 0
    unsafe {
        let p = builtin.stack_addr(10 + 32)
        before = *p
        *p = 999
        after = *p
    }
    let fn_sum = f0() + f1() + f2() + f3() + f4() + f5() + f6() + f7()
    print_i64(before)
    print_i64(after)
    print_i64(fn_sum)
}
""",
            "42\n999\n828\n",
        )

    @unittest.skipUnless(
        IS_AARCH64_HOST,
        "direct-strict AArch64 native execution requires a supported AArch64 host",
    )
    def test_08_llvm_and_direct_strict_aarch64_combined_parity(self) -> None:
        self.build_and_run_case(
            "combined_parity",
            """
struct Boxed {
    left: i64,
    right: i64,
}

fn bump(calls: *mut i64, delta: i64) -> i64 {
    unsafe {
        *calls = *calls + 1
    }
    return 500 + delta
}

fn main() {
    let mut x: i64 = 1
    let mut b = Boxed { left: 2, right: 3 }
    let mut arr: [3]i64 = [4, 5, 6]
    let mut calls: i64 = 0
    let mut rval_sum: i64 = 0
    let mut call_val: i64 = 0
    let mut arith_val: i64 = 0
    unsafe {
        let px = builtin.stack_addr(x)
        *px = 10
        let pr = builtin.stack_addr(b.right)
        *pr = 30
        let pa = builtin.stack_addr(arr[1])
        *pa = 50
        let pb = builtin.stack_addr(Boxed { left: 7, right: 8 })
        let bv = *pb
        rval_sum = bv.left + bv.right
        let cptr = builtin.stack_addr(calls)
        let rptr = builtin.stack_addr(bump(cptr, 23))
        call_val = *rptr
        let aptr = builtin.stack_addr(x + b.left + arr[2])
        arith_val = *aptr
    }
    print_i64(x)
    print_i64(b.left)
    print_i64(b.right)
    print_i64(arr[0])
    print_i64(arr[1])
    print_i64(arr[2])
    print_i64(rval_sum)
    print_i64(calls)
    print_i64(call_val)
    print_i64(arith_val)
}
""",
            "10\n2\n30\n4\n50\n6\n15\n1\n523\n18\n",
            require_direct=True,
        )


if __name__ == "__main__":
    unittest.main()
