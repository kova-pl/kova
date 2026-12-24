"""Loop BCE soundness, positive elision, auto-vectorization, and vec-remarks tests (G2)."""

import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_KOVA = ROOT / "build/local-dev/stage1-bin/kova"


def _resolve_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    if (
        len(sys.argv) > 1
        and not sys.argv[1].startswith("-")
        and Path(sys.argv[0]).name == Path(__file__).name
        and (
            os.sep in sys.argv[1]
            or (os.altsep and os.altsep in sys.argv[1])
            or Path(sys.argv[1]).is_file()
        )
    ):
        return Path(sys.argv.pop(1)).resolve()
    return DEFAULT_KOVA.resolve()


KOVA = _resolve_kova()


class G2LoopBceAutovecTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "main.kova"
        self.exe_name = "app.exe" if platform.system() == "Windows" else "app"

    def _build_env(self, env=None):
        standard_library = str(ROOT / "std")
        compile_env = {
            **os.environ,
            "KOVA_CACHE_DIR": os.environ.get("KOVA_CACHE_DIR", "/tmp/kova-cache-g2"),
            "KEEL_STD_DIR": standard_library,
            "KOVA_STD_DIR": standard_library,
        }
        compile_env.pop("KOVA_OPT_REMARKS", None)
        if env is not None:
            compile_env.update(env)
        return compile_env

    def kova_run(self, *args, env=None, compiler=KOVA):
        result = subprocess.run(
            [str(compiler), *[str(a) for a in args]],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=120,
            env=self._build_env(env),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def kova(self, *args, env=None, compiler=KOVA):
        return self.kova_run(*args, env=env, compiler=compiler).stdout

    def function_ir(self, ir, name):
        definition = re.search(
            rf"^define [^\n]* @keel_fn_{re.escape(name)}\(.*?^}}",
            ir,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(definition, f"function {name} not found in IR")
        return definition[0]

    def test_negative_soundness_bounds_checks_preserved_and_trap(self):
        self.source.write_text(
            """
import std.collections.{Vec}
extern "C" fn keel_argc() -> i64

fn oob_plus_one(data: []i64) -> i64 {
    let mut total: i64 = 0
    for i in 0..(data.len() + 1) {
        total = total.wrapping_add(data[i])
    }
    return total
}

fn oob_inclusive(data: []i64) -> i64 {
    let mut total: i64 = 0
    for i in 0..=data.len() {
        total = total.wrapping_add(data[i])
    }
    return total
}

fn mutated_slice(data: []i64) -> i64 {
    let mut s = data
    let n = s.len()
    let mut total: i64 = 0
    for i in 0..n {
        s = data[0..0]
        total = total.wrapping_add(s[i])
    }
    return total
}

fn mutated_vec() -> i64 {
    let mut vec = Vec[i64].with_capacity(4)
    vec.push(10)
    vec.push(20)
    vec.push(30)
    let n = vec.len()
    let mut total: i64 = 0
    for i in 0..n {
        let _ = vec.pop()
        total = total.wrapping_add(vec.as_slice()[i])
    }
    return total
}

fn negative_start(data: []i64) -> i64 {
    let mut i: i64 = -1
    let mut total: i64 = 0
    while i < data.len() {
        total = total.wrapping_add(data[i])
        i += 1
    }
    return total
}

fn max_bound(a: []i64, b: []i64) -> i64 {
    let n = if a.len() > b.len() { a.len() } else { b.len() }
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(a[i].wrapping_add(b[i]))
    }
    return total
}

fn main() -> i64 {
    let data: []i64 = [3, 5, 7]
    let short: []i64 = [1, 2]
    let long: []i64 = [10, 20, 30, 40]
    let argc = unsafe { keel_argc() }
    if argc == 1 { return oob_plus_one(data) }
    if argc == 2 { return oob_inclusive(data) }
    if argc == 3 { return mutated_slice(data) }
    if argc == 4 { return mutated_vec() }
    if argc == 5 { return negative_start(data) }
    if argc == 6 { return max_bound(short, long) }
    return 0
}
"""
        )

        cases = [
            "oob_plus_one",
            "oob_inclusive",
            "mutated_slice",
            "mutated_vec",
            "negative_start",
            "max_bound",
        ]
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0")
        for name in cases:
            with self.subTest(phase="ir", case=name):
                self.assertIn("@keel_trap_with_kind(i32 2", self.function_ir(ir, name))

        output = self.root / self.exe_name
        self.kova("build", self.source, "--release", "-o", output)
        for idx, name in enumerate(cases):
            with self.subTest(phase="runtime", case=name):
                trapped = subprocess.run(
                    [str(output), *(["extra"] * idx)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(trapped.returncode, 0, f"{name} did not trap at runtime")
                self.assertIn("slice index out of bounds", trapped.stderr, f"{name} stderr: {trapped.stderr}")

    def test_positive_bce_elides_checks_and_runs_correctly(self):
        self.source.write_text(
            """
fn slice_copy_add(dst: []mut i64, src: []i64) -> i64 {
    let n = if dst.len() < src.len() { dst.len() } else { src.len() }
    for i in 0..n {
        dst[i] = src[i].wrapping_add(1)
    }
    return n
}

fn slice_copy_add_eq(dst: []mut i64, src: []i64) -> i64 {
    if dst.len() != src.len() { return 0 }
    for i in 0..src.len() {
        dst[i] = src[i].wrapping_add(1)
    }
    return src.len()
}

fn min_if_expr(a: []i64, b: []i64) -> i64 {
    let n = if a.len() < b.len() { a.len() } else { b.len() }
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(a[i].wrapping_add(b[i]))
    }
    return total
}

fn dom_guard(s: []i64, n: i64) -> i64 {
    if n < 0 || n > s.len() { return 0 }
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(s[i])
    }
    return total
}

fn fixed_array_read(arr: [4]i64) -> i64 {
    let mut total: i64 = 0
    for i in 0..4 {
        total = total.wrapping_add(arr[i])
    }
    return total
}

fn fixed_array_write(mut arr: [4]i64) -> i64 {
    for i in 0..4 {
        arr[i] = arr[i].wrapping_add(1)
    }
    return arr[0].wrapping_add(arr[1]).wrapping_add(arr[2]).wrapping_add(arr[3])
}

fn window_unrolled(s: []i64, n: i64) -> i64 {
    if n < 4 || n > s.len() { return 0 }
    let mut total: i64 = 0
    for i in 0..(n - 3) {
        total = total.wrapping_add(
            s[i].wrapping_add(s[i + 1]).wrapping_add(s[i + 2]).wrapping_add(s[i + 3])
        )
    }
    return total
}

fn while_counted(s: []i64) -> i64 {
    let mut i: i64 = 0
    let mut total: i64 = 0
    while i < s.len() {
        total = total.wrapping_add(s[i])
        i += 1
    }
    return total
}

fn main() {
    let src: []i64 = [10, 20, 30, 40, 50]
    let dst: []mut i64 = [0; 4]
    assert_eq(slice_copy_add(dst, src), 4)
    assert_eq(dst[0], 11)
    assert_eq(dst[1], 21)
    assert_eq(dst[2], 31)
    assert_eq(dst[3], 41)

    let dst_eq: []mut i64 = [0; 5]
    assert_eq(slice_copy_add_eq(dst_eq, src), 5)
    assert_eq(dst_eq[0], 11)
    assert_eq(dst_eq[4], 51)
    assert_eq(slice_copy_add_eq(dst, src), 0)

    let b: []i64 = [1, 2, 3]
    assert_eq(min_if_expr(src, b), 66)
    assert_eq(min_if_expr(b, src), 66)
    assert_eq(min_if_expr(src[0..0], b), 0)

    assert_eq(dom_guard(src, 3), 60)
    assert_eq(dom_guard(src, 5), 150)
    assert_eq(dom_guard(src, -1), 0)
    assert_eq(dom_guard(src, 6), 0)

    let arr: [4]i64 = [2, 4, 6, 8]
    assert_eq(fixed_array_read(arr), 20)
    assert_eq(fixed_array_write(arr), 24)

    let w: []i64 = [1, 2, 3, 4, 5, 6]
    // windows: (1+2+3+4)=10, (2+3+4+5)=14, (3+4+5+6)=18 => 42
    assert_eq(window_unrolled(w, 6), 42)
    assert_eq(window_unrolled(w, 4), 10)
    assert_eq(window_unrolled(w, 3), 0)
    assert_eq(window_unrolled(w, 7), 0)

    assert_eq(while_counted(src), 150)
    assert_eq(while_counted(src[0..0]), 0)
}
"""
        )

        no_trap_functions = [
            "slice_copy_add",
            "slice_copy_add_eq",
            "min_if_expr",
            "dom_guard",
            "fixed_array_read",
            "fixed_array_write",
            "while_counted",
        ]
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0")
        for name in no_trap_functions:
            with self.subTest(phase="ir", fn=name):
                body = self.function_ir(ir, name)
                self.assertIn("getelementptr inbounds", body)
                self.assertNotIn("@keel_trap_with_kind", body)

        with self.subTest(phase="ir", fn="window_unrolled"):
            body = self.function_ir(ir, "window_unrolled")
            # All 4 slice bounds checks (trap kind 2) must be eliminated; pre-loop
            # `n - 3` may retain a checked-subtraction trap (kind 3) at --opt=0.
            self.assertNotIn("@keel_trap_with_kind(i32 2", body)
            loop_match = re.search(
                r"^for\.body\.[^\n]*\n(.*?)(?=^\S+:|\n})",
                body,
                re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(loop_match, body)
            loop_body = loop_match[1]
            self.assertNotIn("@keel_trap_with_kind", loop_body)
            self.assertGreaterEqual(len(re.findall(r"getelementptr inbounds", loop_body)), 4)
            self.assertGreaterEqual(len(re.findall(r"add nsw i64", loop_body)), 3)

        output = self.root / self.exe_name
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([str(output)], check=True, timeout=30)

    def test_autovec_llvm_ir_emits_vector_body_for_i64_and_f32(self):
        self.source.write_text(
            """
@inline(.never)
fn vec_add_one_i64(dst: []mut i64, src: []i64) {
    let n = if dst.len() < src.len() { dst.len() } else { src.len() }
    for i in 0..n {
        dst[i] = src[i].wrapping_add(1)
    }
}

@inline(.never)
fn vec_add_f32(dst: []mut f32, a: []f32, b: []f32) {
    let n0 = if dst.len() < a.len() { dst.len() } else { a.len() }
    let n = if n0 < b.len() { n0 } else { b.len() }
    for i in 0..n {
        dst[i] = a[i] + b[i]
    }
}

fn main() {
    let src: []i64 = [10; 128]
    let dst: []mut i64 = [0; 128]
    vec_add_one_i64(dst, src)
    assert_eq(dst[0], 11)
    assert_eq(dst[127], 11)

    let fa: []f32 = [1.5; 128]
    let fb: []f32 = [2.25; 128]
    let fdst: []mut f32 = [0.0; 128]
    vec_add_f32(fdst, fa, fb)
    assert_eq(fdst[0], 3.75)
    assert_eq(fdst[127], 3.75)
}
"""
        )

        ir = self.kova("check", self.source, "--emit-llvm", "--release")
        i64_body = self.function_ir(ir, "vec_add_one_i64")
        self.assertIn("vector.body", i64_body)
        self.assertRegex(i64_body, r"<[0-9]+ x i64>")

        f32_body = self.function_ir(ir, "vec_add_f32")
        self.assertIn("vector.body", f32_body)
        self.assertRegex(f32_body, r"<[0-9]+ x float>")

        output = self.root / self.exe_name
        self.kova("build", self.source, "--release", "-o", output)
        subprocess.run([str(output)], check=True, timeout=30)

    def test_vectorization_remarks_cli_output(self):
        self.source.write_text(
            """
@inline(.never)
fn clean_vec_loop(dst: []mut i64, src: []i64) {
    let n = if dst.len() < src.len() { dst.len() } else { src.len() }
    for i in 0..n {
        dst[i] = src[i].wrapping_add(1)
    }
}

@inline(.never)
fn checked_add_loop(dst: []mut i64, src: []i64) {
    let n = if dst.len() < src.len() { dst.len() } else { src.len() }
    for i in 0..n {
        dst[i] = src[i] + 1
    }
}

fn main() {
    let src: []i64 = [5; 128]
    let dst1: []mut i64 = [0; 128]
    let dst2: []mut i64 = [0; 128]
    clean_vec_loop(dst1, src)
    checked_add_loop(dst2, src)
    assert_eq(dst1[0], 6)
    assert_eq(dst2[0], 6)
}
"""
        )

        output = self.root / self.exe_name
        with_remarks = self.kova_run(
            "build", self.source, "--release", "--opt-remarks=vec", "-o", output
        )
        stderr = with_remarks.stderr
        self.assertRegex(
            stderr,
            rf"{re.escape(self.source.name)}:\d+: vec-remark: vectorized:",
            f"missing vectorized remark with filename:line in stderr:\n{stderr}",
        )
        self.assertRegex(
            stderr,
            rf"{re.escape(self.source.name)}:\d+: vec-remark: missed:",
            f"missing missed remark with filename:line in stderr:\n{stderr}",
        )
        subprocess.run([str(output)], check=True, timeout=30)

        output_quiet = self.root / f"quiet_{self.exe_name}"
        without_remarks = self.kova_run(
            "build", self.source, "--release", "-o", output_quiet
        )
        self.assertNotIn("vec-remark:", without_remarks.stderr)

        output_none = self.root / f"none_{self.exe_name}"
        none_remarks = self.kova_run(
            "build", self.source, "--release", "--opt-remarks=none", "-o", output_none
        )
        self.assertNotIn("vec-remark:", none_remarks.stderr)

    def test_negative_soundness_r1_regressions(self):
        self.source.write_text(
            """
extern "C" fn keel_argc() -> i64

@inline(.never)
fn clobber_slice(mut dst: []i64, src: []i64) {
    dst = src
}

fn clobber_slice_before_loop(data: []i64, empty: []i64) -> i64 {
    let mut s = data
    let n = s.len()
    clobber_slice(mut s, empty)
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(s[i])
    }
    return total
}

fn if_expr_mut_before_loop(data: []i64, empty: []i64, cond: bool) -> i64 {
    let mut s = data
    let n = s.len()
    let _ = if cond { s = empty; 0 } else { 0 }
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(s[i])
    }
    return total
}

fn match_expr_mut_before_loop(data: []i64, empty: []i64, tag: i64) -> i64 {
    let mut s = data
    let n = s.len()
    let _ = match tag {
        0 => { s = empty; 0 },
        _ => 1,
    }
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(s[i])
    }
    return total
}

fn log_and_mut_guard(data: []i64, empty: []i64) -> i64 {
    let mut s = data
    let i: i64 = 0
    if (i < s.len() && (if true { s = empty; true } else { true })) && s[i] == 0 {
        return 1
    }
    return 0
}

fn while_expr_iv_write(data: []i64, cond: bool) -> i64 {
    let mut i: i64 = 0
    let mut total: i64 = 0
    while i < data.len() {
        let _ = if cond { i = 1000; 0 } else { 0 }
        total = total.wrapping_add(data[i])
        i += 1
    }
    return total
}

fn while_double_wrapping_add(data: []i64) -> i64 {
    let mut i: i64 = 9223372036854775806
    while i < 9223372036854775807 {
        if i < data.len() {
            return data[i]
        }
        i = i.wrapping_add(1)
        i = i.wrapping_add(1)
    }
    return 0
}

@inline(.never)
fn u64_while_no_nsw(bound: u64) -> u64 {
    let mut i: u64 = 9223372036854775806
    while i < bound {
        i += 1
    }
    return i
}

fn min_i64(a: i64, b: i64) -> i64 {
    return a + b
}

fn panic() {}

fn assume(cond: bool) {
    let _ = cond
}

fn fake_min_oob(a: []i64, b: []i64) -> i64 {
    let n = min_i64(a.len(), b.len())
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(a[i])
    }
    return total
}

fn fake_panic_oob(data: []i64, idx: i64) -> i64 {
    if idx < 0 || idx >= data.len() {
        panic()
    }
    return data[idx]
}

fn fake_assume_oob(data: []i64, idx: i64) -> i64 {
    assume(idx >= 0 && idx < data.len())
    return data[idx]
}

enum Tag { A(i64), B }

fn let_else_scrutinee_mutates(data: []i64, empty: []i64, t: Tag, cond: bool) -> i64 {
    let mut s = data
    let n = s.len()
    let Tag.B = (if cond { s = empty; t } else { t }) else { return 0 }
    let mut total: i64 = 0
    for i in 0..n {
        total = total.wrapping_add(s[i])
    }
    return total
}

fn main() -> i64 {
    let data: []i64 = [3, 5, 7]
    let empty: []i64 = data[0..0]
    let short: []i64 = [1, 2]
    let long: []i64 = [10, 20, 30, 40]
    let argc = unsafe { keel_argc() }
    if argc == 1 { return clobber_slice_before_loop(data, empty) }
    if argc == 2 { return if_expr_mut_before_loop(data, empty, true) }
    if argc == 3 { return match_expr_mut_before_loop(data, empty, 0) }
    if argc == 4 { return log_and_mut_guard(data, empty) }
    if argc == 5 { return while_expr_iv_write(data, true) }
    if argc == 6 { return while_double_wrapping_add(data) }
    if argc == 7 { return fake_min_oob(short, long) }
    if argc == 8 { return fake_panic_oob(data, 10) }
    if argc == 9 { return fake_assume_oob(data, 10) }
    if argc == 10 { return let_else_scrutinee_mutates(data, empty, Tag.B, true) }
    assert_eq(u64_while_no_nsw(9223372036854775810), 9223372036854775810)
    return 0
}
"""
        )

        trap_cases = [
            "clobber_slice_before_loop",
            "if_expr_mut_before_loop",
            "match_expr_mut_before_loop",
            "log_and_mut_guard",
            "while_expr_iv_write",
            "while_double_wrapping_add",
            "fake_min_oob",
            "fake_panic_oob",
            "fake_assume_oob",
            "let_else_scrutinee_mutates",
        ]
        ir = self.kova("check", self.source, "--emit-llvm", "--opt=0")
        for name in trap_cases:
            with self.subTest(phase="ir", case=name):
                body = self.function_ir(ir, name)
                self.assertIn("@keel_trap_with_kind(i32 2", body)

        with self.subTest(phase="ir", case="while_expr_iv_write_no_nsw"):
            self.assertNotIn("add nsw i64", self.function_ir(ir, "while_expr_iv_write"))

        with self.subTest(phase="ir", case="u64_while_no_nsw"):
            self.assertNotIn("add nsw i64", self.function_ir(ir, "u64_while_no_nsw"))

        output = self.root / self.exe_name
        self.kova("build", self.source, "--release", "-o", output)
        for idx, name in enumerate(trap_cases):
            with self.subTest(phase="runtime", case=name):
                trapped = subprocess.run(
                    [str(output), *(["extra"] * idx)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(trapped.returncode, 0, f"{name} did not trap at runtime")
                self.assertIn("slice index out of bounds", trapped.stderr, f"{name} stderr: {trapped.stderr}")

        with self.subTest(phase="runtime", case="u64_while_no_nsw"):
            subprocess.run([str(output), *(["extra"] * len(trap_cases))], check=True, timeout=30)

    def test_opt_remarks_cli_rejects_invalid_tokens(self):
        self.source.write_text("fn main() {}\n")
        for bad_value in ["vec,bogus", "vec,", ",vec", "vec,,all", "bogus"]:
            with self.subTest(opt_remarks=bad_value):
                result = subprocess.run(
                    [str(KOVA), "check", str(self.source), f"--opt-remarks={bad_value}"],
                    cwd=self.root,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=self._build_env(),
                )
                self.assertNotEqual(
                    result.returncode,
                    0,
                    f"--opt-remarks={bad_value} unexpectedly succeeded:\n{result.stdout}\n{result.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
