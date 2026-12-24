"""Check debug linkage and release inlining across package boundaries in the linked program."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

PROVIDER = """\
package provider
@inline(never)
pub fn report(value: i64) { print_i64(value) }
@inline(always)
pub fn emit(value: u8) {
    let mut number = builtin.to[i64](value)
    increment(mut number)
    report(number)
}
@inline(never)
fn increment(mut number: i64) { number += 1 }
"""

MAIN = """\
package main
import provider
import std.collections.{Vec, slice_get}
import std.simd.{load_u8x16, bitmask_u8x16}

fn main() {
    let mut values = Vec[u8].new()
    let mut i: i64 = 0
    while i < 16 { values.push(255); i += 1 }
    let Some(first) = values.get(0) else { return }
    provider.emit(first[0])
    print_i64(builtin.to[i64](values.index_get(1)))
    let Some(last) = slice_get[u8](values.as_slice(), 15) else { return }
    print_i64(builtin.to[i64](last))
    let Some(window) = load_u8x16(values.as_slice(), values.len() - 16) else { return }
    print_i64(builtin.to[i64](bitmask_u8x16(window)))
}
"""


class CrossModuleInline(unittest.TestCase):
    def test_debug_simd_callers(self):
        # At -O0 each caller needs a definition even if the provider was pruned.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = root / "inline_test.kova"
            entry.write_text(
                "package inline_test\nimport std.simd.{splat_u8x16}\n" +
                "".join(f"@test\nfn caller_{i}() {{ assert_eq(splat_u8x16({i})[{i}], {i}) }}\n"
                        for i in range(16)))
            result = subprocess.run(
                [KOVA, "test", entry, "--backend=llvm", f"--global-cache-dir={root / 'cache'}"],
                cwd=root, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                                   KOVA_STD_DIR=str(ROOT / "std"), KOVA_CGU_COUNT="4"),
                text=True, capture_output=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_release_calls(self):
        if sys.platform == "darwin":
            disassemble = ["otool", "-tvV"]
        else:
            disassemble = [shutil.which("llvm-objdump") or "objdump", "-d"]
        if not shutil.which(disassemble[0]):
            self.skipTest(f"{disassemble[0]} required for disassembly")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mod.kova").write_text('Mod { name: "inline_test" }\n')
            (root / "provider").mkdir()
            (root / "provider/lib.kova").write_text(PROVIDER)
            (root / "main.kova").write_text(MAIN)
            app = root / "app"
            build = subprocess.run(
                [KOVA, "build", root / "main.kova", "--backend=llvm", "--release",
                 "--obs=off", f"--global-cache-dir={root / 'cache'}", "-o", app],
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std")),
                text=True, capture_output=True, timeout=240)
            self.assertEqual(build.returncode, 0, build.stderr)
            output = subprocess.check_output([app], text=True, timeout=240)
            self.assertEqual(output.split(), ["256", "255", "255", "65535"])
            asm = subprocess.check_output([*disassemble, app], text=True, timeout=240)

        # Include tail calls. The noinline control verifies symbol resolution.
        calls = re.findall(r"\s(?:bl|b|callq?|jmpq?|jal)\s+([^\n]+)", asm)
        self.assertTrue(any("provider__report" in target for target in calls),
                        "missing call to the noinline control")
        forbidden = re.compile(r"provider__emit|load_u8x16|bitmask_u8x16|slice_get\b|Vec\.(?:len|get|index_get)\b")
        self.assertEqual([target for target in calls if forbidden.search(target)], [])


if __name__ == "__main__":
    unittest.main()
