"""KOV-1194: MVS borrow, exclusivity, alignment, and non-undef propagation to LLVM IR
attributes + hot-path SROA, strictly obeying KOV-90 / KOV-22 conservative alias safety."""

import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    return (ROOT / "build/kova").resolve()


class MvsLlvmAttrsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = self.enterContext(TemporaryDirectory(prefix="kova-kov1194-"))
        self.kova = find_kova_bin()

    def write_src(self, name: str, code: str) -> Path:
        p = Path(self.tmpdir) / name
        p.write_text(code, encoding="utf-8")
        return p

    def emit_llvm(self, src: Path, opt: str = "--opt=0") -> str:
        proc = subprocess.run(
            [str(self.kova), "check", "--emit-llvm", opt, str(src)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"kova check --emit-llvm {opt} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        return proc.stdout

    def build_and_run(self, src: Path, opt: str = "--opt=3") -> str:
        out_bin = Path(self.tmpdir) / f"{src.stem}_{opt.replace('--opt=', 'O')}"
        build = subprocess.run(
            [str(self.kova), "build", str(src), opt, "-o", str(out_bin)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            build.returncode,
            0,
            msg=f"kova build {opt} failed:\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}",
        )
        run = subprocess.run([str(out_bin)], capture_output=True, text=True, check=False)
        self.assertEqual(
            run.returncode,
            0,
            msg=f"binary {out_bin} exited {run.returncode}:\n{run.stdout}\n{run.stderr}",
        )
        return run.stdout

    def test_scalar_params_receive_noundef_and_exclusive_mut_self_attrs(self):
        src = self.write_src("mvs_positive.kova", """
struct Counter {
    val: i64,
    step: i64,
}

impl Counter {
    fn bump(mut self, delta: i64) -> i64 {
        self.val = self.val + delta * self.step
        return self.val
    }
}

fn add_scalars(a: i64, b: u64, flag: bool) -> i64 {
    return if flag { a + builtin.lossy_to[i64](b) } else { a }
}

fn main() -> i64 {
    let mut c = Counter { val: 10, step: 3 }
    let r = c.bump(4)
    let s = add_scalars(r, 2, true)
    return if s == 24 { 0 } else { 1 }
}
""")
        ir_o0 = self.emit_llvm(src, "--opt=0")
        add_sig = re.search(r"^define [^\n]*@keel_fn_add_scalars\(([^\n]*)\)", ir_o0, re.M)
        self.assertIsNotNone(add_sig, msg=f"missing add_scalars in IR:\n{ir_o0[:1500]}")
        sig_text = add_sig.group(1)
        self.assertIn("i64 noundef", sig_text)
        self.assertIn("i1 noundef", sig_text)

        # Exclusive borrowed mut self ($place) receives noalias + noundef + nonnull + captures(none)/nocapture + align + dereferenceable
        bump_sig = re.search(r'^define [^\n]*@"[^"]*Counter\.bump\.\$place"\(([^\n]*)\)', ir_o0, re.M)
        self.assertIsNotNone(bump_sig, msg="missing Counter.bump.$place in IR")
        bump_params = bump_sig.group(1)
        self.assertIn("noalias", bump_params)
        self.assertIn("noundef", bump_params)
        self.assertIn("nonnull", bump_params)
        self.assertTrue(
            "captures(none)" in bump_params or "nocapture" in bump_params,
            msg=f"expected captures(none) or nocapture in {bump_params}",
        )
        self.assertIn("align 8", bump_params)
        self.assertIn("dereferenceable(16)", bump_params)

        # Hot-path SROA: entry-block stack locals use natural alignment (align 8) at O0
        self.assertRegex(ir_o0, r"store i64 [^,]+, ptr %v\d+, align 8")

        self.build_and_run(src, "--opt=3")

    def test_kov90_same_island_non_scalar_mut_forbids_noalias(self):
        # KOV-90 conservative invariant: non-scalar mut parameters (e.g. structs/slices)
        # can alias storage in the same island, so noalias MUST NOT be emitted.
        src = self.write_src("mvs_negative_aliasing.kova", """
struct BoxPair {
    x: i64,
    y: i64,
}

fn mix_pairs(mut a: BoxPair, mut b: BoxPair) -> i64 {
    a.x = a.x + b.y
    b.y = b.y + 1
    return a.x + b.y
}

fn main() -> i64 {
    let mut a = BoxPair { x: 5, y: 7 }
    let mut b = BoxPair { x: 1, y: 9 }
    return if mix_pairs(mut a, mut b) == 24 { 0 } else { 1 }
}
""")
        ir_o0 = self.emit_llvm(src, "--opt=0")
        mix_sig = re.search(r'^define [^\n]*@"[^"]*mix_pairs\.\$mut[^"]*"\(([^\n]*)\)', ir_o0, re.M)
        self.assertIsNotNone(mix_sig, msg="missing mix_pairs.$mut in IR")
        mix_params = mix_sig.group(1)
        self.assertNotIn("noalias", mix_params, msg=f"KOV-90 violation: unexpected noalias on {mix_params}")
        self.assertIn("nonnull", mix_params)
        self.assertIn("noundef", mix_params)
        self.assertIn("dereferenceable(16)", mix_params)
        self.build_and_run(src, "--opt=2")

    def test_kov90_ffi_extern_declaration_forbids_mvs_attrs(self):
        src = self.write_src("mvs_ffi_exempt.kova", """
extern "C" fn abs(x: i32) -> i32

fn main() -> i64 {
    let v = unsafe { abs(-42) }
    return if v == 42 { 0 } else { 1 }
}
""")
        ir_o0 = self.emit_llvm(src, "--opt=0")
        decl = re.search(r'^declare [^\n]*@"?abs"?\(([^\n]*)\)', ir_o0, re.M)
        self.assertIsNotNone(decl, msg="missing extern abs declaration in IR")
        self.assertNotIn("noundef", decl.group(1))
        self.assertNotIn("noalias", decl.group(1))
        self.assertNotIn("readonly", decl.group(1))

    def test_hot_path_sroa_and_t1b_slice_alignment_inbounds(self):
        src = self.write_src("t1b_compute_codegen.kova", """
import std.fmt.{fmt_u64}

fn reduce(values: []u64) -> u64 {
    let mut total: u64 = 0
    for i in 0..values.len() {
        total = total.wrapping_add(values[i])
    }
    return total
}

fn rotate_mix(values: []u64, seed: u64) -> u64 {
    let mut left = seed
    let mut right: u64 = 0x94d049bb133111eb
    let mut i = 0
    while i < values.len() {
        let word = values[i]
        let shift = (word & 31).wrapping_add(1)
        left = left.wrapping_add(word ^ right)
        left = (left << shift) | (left >> (64 - shift))
        right ^= left
        right = (right >> 29) | (right << 35)
        i += 1
    }
    return left ^ right
}

fn main() {
    let mut data: [4096]u64 = [0; 4096]
    for i in 0..4096 {
        data[i] = builtin.lossy_to[u64](i).wrapping_mul(0x9e3779b97f4a7c15)
    }
    let mut checksum: u64 = 0x6a09e667f3bcc909
    for round in 0..16384 {
        let values = data[(round & 63)..4096]
        checksum = rotate_mix(values, checksum) ^ reduce(values)
    }
    println(fmt_u64(checksum))
}
""")
        ir_o3 = self.emit_llvm(src, "--opt=3")
        rot_fn = re.search(r"(?ms)^define [^\n]*@keel_fn_rotate_mix\(([^\n]*)\)[^{]*\{\n(.*?)^\}", ir_o3)
        self.assertIsNotNone(rot_fn, msg="missing rotate_mix in O3 IR")
        self.assertIn("i64 noundef", rot_fn.group(1))
        rot_body = rot_fn.group(2)
        # Hot-path SROA eliminates all stack allocas in rotate_mix at O3
        self.assertNotIn("alloca ", rot_body)
        # Typed u64 slice indexing emits inbounds GEP + natural align 8 load
        self.assertIn("getelementptr inbounds", rot_body)
        self.assertIn("load i64, ptr ", rot_body)
        self.assertIn(", align 8", rot_body)

        out = self.build_and_run(src, "--opt=3")
        self.assertEqual(out.strip(), "14167971567438027918")


if __name__ == "__main__":
    unittest.main()
