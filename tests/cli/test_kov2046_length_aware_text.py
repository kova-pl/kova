import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def kova_bin() -> str:
    return os.environ["KOVA_BIN"]


def extract_llvm_fn_body(ir_text: str, fn_name: str) -> str:
    pattern = re.compile(
        rf"define[^\n]*@{re.escape(fn_name)}\b[^\n]*\{{(?P<body>.*?)\n\}}",
        re.DOTALL,
    )
    match = pattern.search(ir_text)
    if not match:
        raise AssertionError(f"LLVM IR function @{fn_name} not found in:\n{ir_text[:4000]}")
    return match.group("body")


IR_PROBE_SOURCE = """\
import std.text.{byte_len}

extern "C" fn keel_str_byte_len(s: String) -> i64
extern "C" fn keel_str_concat(a: String, b: String) -> String
extern "C" fn keel_buf_push_str(h: i64, s: String)
extern "C" fn keel_buf_push_str_r(h: i64, s: String) -> i64
extern "C" fn keel_buf_as_str(h: i64) -> String
extern "C" fn keel_buf_take_str(h: i64) -> String

@export("kov2046_ir_str_len")
pub fn kov2046_ir_str_len(s: String) -> i64 {
    return s.len()
}

@export("kov2046_ir_byte_len")
pub fn kov2046_ir_byte_len(s: String) -> i64 {
    return unsafe { keel_str_byte_len(s) }
}

@export("kov2046_ir_std_byte_len")
pub fn kov2046_ir_std_byte_len(s: String) -> i64 {
    return byte_len(s)
}

@export("kov2046_ir_as_bytes_len")
pub fn kov2046_ir_as_bytes_len(s: String) -> i64 {
    let view = s.as_bytes()
    return view.len()
}

@export("kov2046_ir_str_eq")
pub fn kov2046_ir_str_eq(a: String, b: String) -> bool {
    return a == b
}

@export("kov2046_ir_str_concat")
pub fn kov2046_ir_str_concat(a: String, b: String) -> String {
    return unsafe { keel_str_concat(a, b) }
}

@export("kov2046_ir_buf_push")
pub fn kov2046_ir_buf_push(h: i64, s: String) -> i64 {
    unsafe { keel_buf_push_str(h, s) }
    return unsafe { keel_buf_push_str_r(h, s) }
}

@export("kov2046_ir_buf_read")
pub fn kov2046_ir_buf_read(h: i64, take: bool) -> String {
    if take {
        return unsafe { keel_buf_take_str(h) }
    }
    return unsafe { keel_buf_as_str(h) }
}
"""


DIRECT_PARITY_SOURCE = """\
import std.text.{byte_len, byte_at}

extern "C" fn keel_str_concat(a: String, b: String) -> String
extern "C" fn keel_buf_new() -> i64
extern "C" fn keel_buf_free(h: i64)
extern "C" fn keel_buf_push_str(h: i64, s: String)
extern "C" fn keel_buf_as_str(h: i64) -> String

fn main() -> i64 {
    let s = "a\\0b"
    if s.len() != 3 { return 1 }
    if byte_len(s) != 3 { return 2 }
    if byte_at(s, 1) != 0 { return 3 }
    if s == "a" { return 4 }
    if s != "a\\0b" { return 5 }
    let joined = unsafe { keel_str_concat("a\\0b", "c\\0d") }
    if joined.len() != 6 || joined != "a\\0bc\\0d" { return 6 }
    let h = unsafe { keel_buf_new() }
    defer { unsafe { keel_buf_free(h) } }
    unsafe { keel_buf_push_str(h, "a\\0b") }
    let out = unsafe { keel_buf_as_str(h) }
    if out.len() != 3 || out != "a\\0b" { return 7 }
    return 0
}
"""


class Kov2046LengthAwareTextTests(unittest.TestCase):
    def test_llvm_ir_o1_non_scanning_len_and_length_aware_lowering(self):
        with tempfile.TemporaryDirectory(prefix="kov2046-ir-") as directory:
            source = Path(directory) / "ir_probe.kova"
            source.write_text(IR_PROBE_SOURCE, encoding="utf-8")
            result = subprocess.run(
                [kova_bin(), "check", str(source), "--emit-llvm", "--opt=0"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            ir = result.stdout

            # 1. Prove s.len(), keel_str_byte_len(s), and std.text.byte_len(s) are strictly O(1),
            #    straight-line, non-scanning in the emitted Kova functions (@kova_fn_*):
            #    - zero non-intrinsic `call` instructions (no @strlen, no @keel_str_byte_len)
            #    - zero control-flow branches/loops (`br ` / `switch `) -> single basic block
            #    - exact GermanStr tag/length inline selection (`icmp ult i8 ..., 64` + `select i1`)
            for fn_name in ("kova_fn_kov2046_ir_str_len", "kova_fn_kov2046_ir_byte_len"):
                body = extract_llvm_fn_body(ir, fn_name)
                calls = re.findall(r"\bcall\b[^\n]*@([A-Za-z0-9_.$]+)", body)
                non_intrinsic_calls = [c for c in calls if not c.startswith("llvm.")]
                self.assertEqual(
                    non_intrinsic_calls,
                    [],
                    f"@{fn_name} must not call runtime/C scanning functions, found: {non_intrinsic_calls}\n{body}",
                )
                self.assertNotRegex(body, r"\b(br|switch)\b", f"@{fn_name} must be loop-free straight-line O(1):\n{body}")
                self.assertRegex(body, r"icmp ult i8 [^\n]+, 64", f"@{fn_name} missing SSO tag check:\n{body}")
                self.assertIn("select i1", body, f"@{fn_name} missing inline SSO/view length select:\n{body}")
                self.assertNotIn("@strlen", body)

            # std.text.byte_len(s) delegates to @kova_fn_std_text__byte_len; inspect std/text/text.kova IR directly!
            std_wrapper = extract_llvm_fn_body(ir, "kova_fn_kov2046_ir_std_byte_len")
            wrapper_calls = [c for c in re.findall(r"\bcall\b[^\n]*@([A-Za-z0-9_.$]+)", std_wrapper) if not c.startswith("llvm.")]
            self.assertEqual(len(wrapper_calls), 1, f"expected single call to std.text.byte_len:\n{std_wrapper}")
            std_ir_res = subprocess.run(
                [kova_bin(), "check", str(ROOT / "std" / "text" / "text.kova"), "--emit-llvm", "--opt=0"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(std_ir_res.returncode, 0, std_ir_res.stdout + std_ir_res.stderr)
            std_body = extract_llvm_fn_body(std_ir_res.stdout, wrapper_calls[0])
            std_calls = [c for c in re.findall(r"\bcall\b[^\n]*@([A-Za-z0-9_.$]+)", std_body) if not c.startswith("llvm.")]
            self.assertEqual(std_calls, [], f"std.text.byte_len must be non-scanning O(1), found: {std_calls}\n{std_body}")
            self.assertNotRegex(std_body, r"\b(br|switch)\b", f"std.text.byte_len must be loop-free:\n{std_body}")
            self.assertRegex(std_body, r"icmp ult i8 [^\n]+, 64", f"std.text.byte_len missing SSO tag check:\n{std_body}")
            self.assertIn("select i1", std_body)
            self.assertNotIn("@strlen", std_body)

            # 2. Prove s.as_bytes() borrows in-place via inline select i1 and NEVER materializes a C-string.
            as_bytes_body = extract_llvm_fn_body(ir, "kova_fn_kov2046_ir_as_bytes_len")
            self.assertIn("select i1", as_bytes_body)
            self.assertNotIn("@keel_str_value_address", as_bytes_body)
            self.assertNotIn("@keel_str_value_cstr", as_bytes_body)
            self.assertNotIn("@strlen", as_bytes_body)

            # 3. Prove String == String dispatches through PartialEq.eq (KOV-2056) and that
            #    the resolved callee lowers to length-aware @keel_str_value_eq (never @strcmp).
            eq_body = extract_llvm_fn_body(ir, "kova_fn_kov2046_ir_str_eq")
            eq_calls = [c for c in re.findall(r"\bcall\b[^\n]*@([A-Za-z0-9_.$]+)", eq_body) if not c.startswith("llvm.")]
            self.assertEqual(eq_calls, ["kova_fn_std_cmp__String.eq"], eq_body)
            self.assertNotIn("@strcmp", eq_body)
            cmp_ir_res = subprocess.run(
                [kova_bin(), "check", str(ROOT / "std" / "cmp" / "cmp.kova"), "--emit-llvm", "--opt=0"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=180,
            )
            self.assertEqual(cmp_ir_res.returncode, 0, cmp_ir_res.stdout + cmp_ir_res.stderr)
            eq_callee_body = extract_llvm_fn_body(cmp_ir_res.stdout, eq_calls[0])
            callee_calls = [c for c in re.findall(r"\bcall\b[^\n]*@([A-Za-z0-9_.$]+)", eq_callee_body) if not c.startswith("llvm.")]
            self.assertEqual(callee_calls, ["keel_str_value_eq"], eq_callee_body)
            self.assertNotIn("@strcmp", eq_callee_body)
            self.assertNotIn("@strlen", eq_callee_body)

            # 4. Prove extern "C" keel_str_concat on String uses @keel_str_value_concat (never C-string @keel_str_concat).
            concat_body = extract_llvm_fn_body(ir, "kova_fn_kov2046_ir_str_concat")
            self.assertIn("@keel_str_value_concat", concat_body)
            self.assertNotIn("call ptr @keel_str_concat(", concat_body)

            # 5. Prove keel_buf_push_str / keel_buf_push_str_r use @keel_buf_push_span (never C-string push_str).
            push_body = extract_llvm_fn_body(ir, "kova_fn_kov2046_ir_buf_push")
            self.assertIn("@keel_buf_push_span", push_body)
            self.assertIn("@keel_buf_byte_len", push_body)
            self.assertNotIn("@keel_buf_push_str(", push_body)
            self.assertNotIn("@keel_buf_push_str_r(", push_body)
            self.assertNotIn("@keel_str_value_cstr", push_body)
            self.assertNotIn("@strlen", push_body)

            # 6. Prove keel_buf_as_str / keel_buf_take_str -> String use @keel_buf_byte_len (never borrow_cstr/strlen).
            read_body = extract_llvm_fn_body(ir, "kova_fn_kov2046_ir_buf_read")
            self.assertIn("@keel_buf_byte_len", read_body)
            self.assertIn("@keel_str_value_copy", read_body)
            self.assertNotIn("@keel_str_value_borrow_cstr", read_body)
            self.assertNotIn("@strlen", read_body)

    def test_embedded_nul_parity_llvm_and_direct_backends(self):
        with tempfile.TemporaryDirectory(prefix="kov2046-backends-") as directory:
            source = Path(directory) / "nul_parity.kova"
            source.write_text(DIRECT_PARITY_SOURCE, encoding="utf-8")
            backends = ["llvm"]
            if sys.platform in ("win32", "darwin"):
                backends.append("direct")
            for backend in backends:
                with self.subTest(backend=backend):
                    exe = Path(directory) / f"nul_parity_{backend}{'.exe' if os.name == 'nt' else ''}"
                    build = subprocess.run(
                        [kova_bin(), "build", f"--backend={backend}", str(source), "-o", str(exe)],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    self.assertEqual(build.returncode, 0, f"{backend} build failed:\n{build.stdout}\n{build.stderr}")
                    run = subprocess.run([str(exe)], cwd=ROOT, capture_output=True, text=True, timeout=60)
                    self.assertEqual(run.returncode, 0, f"{backend} run exited {run.returncode}:\n{run.stdout}\n{run.stderr}")


if __name__ == "__main__":
    unittest.main()
