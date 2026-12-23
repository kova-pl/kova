"""End-to-end const generics and compile-time evaluation regressions."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova-dev")).resolve()
RODATA = "tests/conformance/const_fn_rodata_test.kova"


class ConstGenericsAndConstFn(unittest.TestCase):
    def kova(self, *args):
        return subprocess.run(
            [KOVA, *args],
            cwd=ROOT,
            env=dict(os.environ, KOVA_NO_CACHE="1"),
            text=True,
            capture_output=True,
            timeout=240,
        )

    def rejected(self, source, diagnostic):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "negative.kova"
            path.write_text(source + "\n", encoding="utf-8")
            result = self.kova("check", path)
        output = result.stdout + result.stderr
        self.assertGreater(result.returncode, 0, output)
        self.assertLess(result.returncode, 128, output)
        self.assertIn("[E0202] " + diagnostic, output)

    def project(self, providers, main):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        for name, body in providers.items():
            path = root / "src" / name / f"{name}.kova"
            path.parent.mkdir(parents=True)
            path.write_text(f"package app.{name}\n{body}\n")
        (root / "src/main.kova").write_text("package app.main\n" + main + "\n")
        return root

    def test_private_tables(self):
        root = self.project({
            name: f"const TABLE: [2]i64 = [{value}, 0]\n"
                  f"pub fn {name}_at[const I: usize]() -> i64 {{ return TABLE[I] }}"
            for name, value in (("left", 11), ("right", 22))
        }, """import left.{left_at}
import right.{right_at}
pub fn main() { assert(left_at[0]() == 11 && right_at[0]() == 22) }""")
        result = self.kova("run", root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_imported_symbolic_length(self):
        root = self.project({"provider": """
pub fn size[const N: usize]() -> i64 {
    let data: [N + 1]i64 = [7; N + 1]
    return data.len()
}"""}, """import provider.{size}
struct Padding { field: [19]u8 }
pub fn main() { assert(size[3]() == 4 && size[7]() == 8) }""")
        result = self.kova("run", root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_imported_const_arguments(self):
        provider = {"provider": "pub fn take[T, const B: bool]() {}"}
        root = self.project(provider, """import provider.{take}
pub fn main() { take[i64, 1]() }""")
        result = self.kova("check", root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[E0202] const generic argument type mismatch", result.stdout + result.stderr)

    def test_transitive_imported_const_argument(self):
        root = self.project({"provider": "pub fn take[const N: usize]() {}"},
                            """import provider.{take}
fn forward[const K: usize]() { take[K - 1]() }
pub fn main() { forward[0]() }""")
        result = self.kova("check", root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[E0202] const generic argument for `usize` cannot be negative",
                      result.stdout + result.stderr)

    def test_programs(self):
        for path in (
            "tests/conformance/const_generics_test.kova",
            RODATA,
            "tests/m26_collections_smallvec_test.kova",
        ):
            with self.subTest(path=path):
                result = self.kova("test", path)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_crc32_rodata(self):
        result = self.kova("check", RODATA, "--emit-llvm", "-O0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"(?m)^@CRC32_TABLE = .*\bconstant \[256 x i32\]")

    def test_ring_arguments(self):
        integer = "array length must be an integer constant"
        cases = (
            ("let r: RingBuf[u8, 16] = RingBuf[u8, 32].new()", "`let` initializer type mismatch"),
            ("let n: usize = 4; let r = RingBuf[u8, n].new()",
             "const generic argument must be a compile-time constant"),
            ("let r = RingBuf[u8, i32].new()", integer),
            ("let r = RingBuf[u8, true].new()", integer),
            ("let r = RingBuf[u8, -1].new()", "array length cannot be negative"),
        )
        for body, diagnostic in cases:
            with self.subTest(body=body):
                self.rejected("import std.collections.{RingBuf}\nfn main() { " + body + " }", diagnostic)

    def test_const_parameter_types(self):
        for kind, value, diagnostic in (
            ("bool", "1", "const generic argument type mismatch"),
            ("usize", "false", "const generic argument type mismatch"),
            ("usize", "-1", "const generic argument for `usize` cannot be negative"),
        ):
            with self.subTest(kind=kind, value=value):
                self.rejected(
                    f"fn take[const K: {kind}]() {{}}\nfn main() {{ take[{value}]() }}",
                    diagnostic,
                )
        self.rejected("struct Bad { data: [-1]u8 }", "array length cannot be negative")

    def test_mutable_const_parameter(self):
        self.rejected(
            "const fn inc(mut x: i64) { x += 1 }\n"
            "const fn count() -> i64 { let mut x = 0; inc(mut x); return x }\n"
            "const VALUE: i64 = count()\nfn main() {}",
            "const fn cannot have mutable parameters",
        )

    def test_impure_const_fn(self):
        call = "const fn cannot call a non-const function"
        cases = (
            ("", 'println("side effect"); return 1', call),
            ('extern "C" fn foreign() -> i64', "return unsafe { foreign() }", call),
            ("let mut state: i64 = 1", "return state", "const fn cannot access a non-const global"),
            ("", "return unsafe { 1 }", "impure operation in const fn"),
        )
        for declaration, body, diagnostic in cases:
            with self.subTest(body=body):
                self.rejected(
                    f"{declaration}\nconst fn bad() -> i64 {{ {body} }}\nfn main() {{}}",
                    diagnostic,
                )

    def test_evaluation_limits(self):
        for body, limit in (
            ("while true {} return 0", "1,000,000 steps"),
            ("return forever()", "recursion depth of 128"),
        ):
            with self.subTest(limit=limit):
                self.rejected(
                    f"const fn forever() -> i64 {{ {body} }}\n"
                    "const VALUE: i64 = forever()\nfn main() {}",
                    "const evaluation exceeded " + limit,
                )
