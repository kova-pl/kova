"""RFC-04 range proofs and String byte-indexing regression coverage."""

import os
import platform
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Rfc04RangeBceTests(unittest.TestCase):
    def run_kova(self, work, *args, status=0):
        result = subprocess.run(
            [str(KOVA), *map(str, args)],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def build_and_run(self, source):
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            output = work / "main"
            entry.write_text(source, encoding="utf-8")
            self.run_kova(work, "build", "--opt=0", entry, "-o", output)
            return subprocess.run([output], cwd=work, capture_output=True, text=True, timeout=300)

    def test_monotone_string_loop_emits_nsw_and_preserves_boundaries(self):
        source = r'''
fn checksum(text: String) -> i64 {
    let mut i: i64 = 0
    let mut sum: i64 = 0
    while i < text.len() {
        sum += text[i] as i64
        i += 1
    }
    return sum
}

fn main() -> i64 {
    assert(checksum("") == 0)
    assert(checksum("123456789012345") == 780)
    assert(checksum("1234567890123456") == 834)
    assert(checksum("12345678901234567890123") == 1200)
    assert(checksum("123456789012345678901234") == 1252)
    assert(checksum("a long heap-backed string that exceeds the inline capacity") > 0)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-ir-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            result = self.run_kova(work, "check", "--opt=0", "--emit-llvm", "--prove-stats", entry)
            self.assertIn("traps_eliminated=2 bounds=1 overflow=1", result.stderr)
            checksum_ir = re.split(r"define [^\n]*i64 @kova_fn_checksum", result.stdout, maxsplit=1)[1].split("\ndefine", 1)[0]
            self.assertIn("add nsw", checksum_ir)
            self.assertNotIn("@keel_trap_with_kind(i32 2", checksum_ir)
        result = self.build_and_run(source)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_direct_aarch64_omits_only_proven_bounds_traps(self):
        source = """
fn checksum(text: String) -> i64 {
    let mut i: i64 = 0
    let mut sum: i64 = 0
    while i < text.len() {
        sum += text[i] as i64
        i += 1
    }
    return sum
}
fn main() -> i64 { return checksum("abc") }
"""
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            entry = work / "main.kova"
            obj = work / "main.o"
            for index, proven in [("i", True), ("i + 1", False)]:
                with self.subTest(index=index):
                    entry.write_text(source.replace("text[i]", f"text[{index}]"))
                    result = self.run_kova(
                        work, "build", "--opt=0", "--prove-stats", "--emit-obj",
                        "--backend=direct-strict", "--target=aarch64-unknown-linux-gnu",
                        entry, "-o", obj,
                    )
                    self.assertIn(f"bounds={int(proven)}", result.stderr)
                    self.assertEqual(b"slice index out of bounds" in obj.read_bytes(), not proven)

    def test_direct_aarch64_keeps_bounds_after_increment(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            entry = work / "main.kova"
            obj = work / "main.o"
            for body in ("i += 1; s[i + 1]", "i = i + 1; s[i + 1];"):
                with self.subTest(body=body):
                    entry.write_text(f"""
fn main() -> i64 {{
    let s = "ab"
    let mut i: i64 = 0
    while i + 1 < s.len() {{ {body} }}
    return 0
}}
""")
                    result = self.run_kova(
                        work, "build", "--opt=0", "--prove-stats", "--emit-obj",
                        "--backend=direct-strict", "--target=aarch64-unknown-linux-gnu",
                        entry, "-o", obj,
                    )
                    self.assertIn("bounds=0", result.stderr)
                    self.assertIn(b"slice index out of bounds", obj.read_bytes())

                    if platform.machine().lower() in ("arm64", "aarch64"):
                        exe = work / "main"
                        self.run_kova(work, "build", "--opt=0", "--backend=direct-strict",
                                      entry, "-o", exe)
                        run = subprocess.run([exe], cwd=work, capture_output=True, timeout=300)
                        self.assertNotEqual(run.returncode, 0)
                        self.assertIn(b"slice index out of bounds", run.stderr)

    def test_negative_cases_keep_traps(self):
        cases = {
            "oob": 'fn main() -> i64 { let s = "a"; return s[1] as i64 }\n',
            "negative": 'fn main() -> i64 { let s = "a"; let i: i64 = -1; return s[i] as i64 }\n',
            "overflow": 'fn main() -> i64 { let mut i: i64 = 9223372036854775807; i += 1; return i }\n',
            "negative_after_call": """
fn change(mut i: i64) { i = -1 }
fn main() -> i64 {
    let s = "a"
    let mut i: i64 = 0
    let mut sum: i64 = 0
    change(mut i)
    while i < s.len() { sum += s[i] as i64; i += 1 }
    return sum
}
""",
            "negative_after_init": """
fn main() -> i64 {
    let s = "a"
    let mut i: i64 = 0
    let mut sum: i64 = 0
    i = -1
    while i < s.len() { sum += s[i] as i64; i += 1 }
    return sum
}
""",
            "access_after_increment": """
fn main() -> i64 {
    let s = "a"
    let mut i: i64 = 0
    let mut sum: i64 = 0
    while i < s.len() { i += 1; sum += s[i] as i64 }
    return sum
}
""",
            "non_monotonic": r'''
fn main() -> i64 {
    let s = "a"
    let mut i: i64 = 0
    while i < s.len() { let _ = s[i]; i -= 1 }
    return 0
}
''',
            "decrement_nonnegative": r'''
fn main() -> i64 {
    let s = "abc"
    let mut i: i64 = 2
    while i < s.len() { let _ = s[i]; i -= 1 }
    return 0
}
''',
            "nested_slice_mutation": r'''
fn main() -> i64 {
    let mut s = "ab"
    let mut i: i64 = 0
    while i < s.len() {
        if i == 0 { s = "" }
        let _ = s[i]
        i += 1
    }
    return 0
}
''',
            "nested_loop_induction_mutation": r'''
fn main() -> i64 {
    let s = "ab"
    let mut i: i64 = 0
    while i < s.len() {
        let mut j: i64 = 0
        while j < 1 {
            i += 1
            j += 1
        }
        let _ = s[i]
    }
    return 0
}
''',
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                if name in {"decrement_nonnegative", "nested_slice_mutation", "nested_loop_induction_mutation"}:
                    with tempfile.TemporaryDirectory(prefix="kova-rfc04-ir-negative-") as directory:
                        work = Path(directory)
                        entry = work / "main.kova"
                        entry.write_text(source, encoding="utf-8")
                        ir = self.run_kova(work, "check", "--opt=0", "--emit-llvm", entry).stdout
                        self.assertIn("@keel_trap_with_kind(i32 2", ir)
                        if name == "nested_loop_induction_mutation":
                            main_ir = re.split(r"define [^\n]*i64 @kova_fn_main", ir, maxsplit=1)[1].split("\ndefine", 1)[0]
                            self.assertNotIn("add nsw", main_ir)
                result = self.build_and_run(source)
                self.assertNotEqual(result.returncode, 0)


    def test_outer_loop_backedge_negative_assign_disables_overflow_proof(self):
        source = r'''
fn outer_neg(s: String) -> i64 {
    let mut i: i64 = 0
    let mut k: i64 = 2
    let mut sum: i64 = 0
    while k != 0 {
        while i < s.len() {
            sum += 1
            i += 1
        }
        i = -100000
        k -= 1
    }
    return sum
}

fn main() -> i64 {
    assert(outer_neg("ab") == 100004)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-outer-neg-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            result = self.run_kova(work, "check", "--opt=0", "--emit-llvm", "--prove-stats", entry)
            self.assertIn("overflow=0", result.stderr)
            fn_ir = re.split(r"define [^\n]*i64 @kova_fn_outer_neg", result.stdout, maxsplit=1)[1].split("\ndefine", 1)[0]
            self.assertNotIn("add nsw", fn_ir)
        result = self.build_and_run(source)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_outer_loop_backedge_negative_assign_keeps_slice_bounds_trap(self):
        source = r'''
fn main() -> i64 {
    let s = "ab"
    let mut i: i64 = 0
    let mut k: i64 = 0
    let mut sum: i64 = 0
    while k < 2 {
        while i < s.len() {
            sum += s[i] as i64
            i += 1
        }
        i = -100000
        k += 1
    }
    return sum
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-outer-oob-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            result = self.run_kova(work, "check", "--opt=0", "--emit-llvm", "--prove-stats", entry)
            self.assertIn("bounds=0", result.stderr)
            self.assertIn("@keel_trap_with_kind(i32 2", result.stdout)
        result = self.build_and_run(source)
        self.assertNotEqual(result.returncode, 0)

    def test_nested_loop_redeclared_inner_iv_still_proves_bce(self):
        source = r'''
fn nested_checksum(s: String) -> i64 {
    let mut total: i64 = 0
    let mut k: i64 = 0
    while k < 3 {
        let mut j: i64 = 0
        while j < s.len() {
            total += s[j] as i64
            j += 1
        }
        k += 1
    }
    return total
}

fn main() -> i64 {
    assert(nested_checksum("abc") == 882)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-nested-ok-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            result = self.run_kova(work, "check", "--opt=0", "--emit-llvm", "--prove-stats", entry)
            m = re.search(r"bounds=(\d+)\s+overflow=(\d+)", result.stderr)
            self.assertIsNotNone(m, result.stderr)
            self.assertGreaterEqual(int(m.group(1)), 1, result.stderr)
            self.assertGreaterEqual(int(m.group(2)), 1, result.stderr)
        result = self.build_and_run(source)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
