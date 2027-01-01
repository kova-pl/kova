"""Check direct arm64 Darwin debug maps, source locations and compact unwind."""

import os
import platform
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_direct_aarch64_macos_e2e import ROOT, resolve_kova_bin, resolve_rt_lib


SOURCE = """fn calculate(value: i64) -> i64 {
    let doubled = value * 2
    return doubled + 1
}

fn main() {
    print_i64(calculate(20))
}
"""


def llvm_tool(name):
    return shutil.which(name) or shutil.which(
        name, path="/opt/homebrew/opt/llvm/bin:/usr/local/opt/llvm/bin"
    ) or name


@unittest.skipUnless(platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"),
                     "requires native Apple Silicon")
class DirectArm64Dwarf(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "frame.kova"
        self.src.write_text(SOURCE)
        self.obj = self.root / "frame.o"
        self.exe = self.root / "frame"
        self.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"), KOVA_DIRECT_TRACE="1")
        if runtime := resolve_rt_lib():
            self.env["KOVA_RT_LIB"] = runtime

    def command(self, *args):
        result = subprocess.run(args, env=self.env, text=True, capture_output=True, timeout=240)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, f"{args}\n{output}")
        return output

    def build(self, *flags):
        output = self.command(resolve_kova_bin(), "build", "--backend=direct-strict",
                              self.src, "-o", self.exe, "--keep-obj", self.obj,
                              "--global-cache-dir", self.root / "cache", *flags)
        self.assertNotRegex(output, r"(?i)warning:")
        unwind = self.command(llvm_tool("llvm-objdump"), "--unwind-info", self.obj)
        self.assertIn("__compact_unwind", unwind)
        self.assertIn("_kova_fn_calculate", unwind)
        encodings = re.findall(r"compact encoding:\s+(\w+)", unwind)
        self.assertEqual(len(encodings), 3, unwind)
        for enc in encodings:
            self.assertRegex(enc, r"^0x0400000[0-9a-f]$", unwind)

    def test_debug_map(self):
        self.build()
        # The driver can capture successful linker diagnostics. Link the
        # retained object independently so even a single ld warning fails.
        runtime = self.env.get("KOVA_RT_DYLIB") or Path(self.env["KOVA_RT_LIB"]).with_suffix(".dylib")
        self.command("clang", "-arch", "arm64", self.obj, runtime, "-Wl,-fatal_warnings",
                     "-o", self.root / "relinked")
        dump = llvm_tool("llvm-dwarfdump")
        dsym = self.root / "frame.dSYM"
        self.assertNotRegex(self.command("dsymutil", self.exe, "-o", dsym), r"(?i)warning:")
        for artifact in (self.obj, self.exe, dsym):
            self.assertNotRegex(self.command(dump, "--verify", artifact), r"(?i)error:")
        info = self.command(dump, "--debug-line", "--debug-info", self.obj)
        for expected in ("DWARF32", "version = 0x0005", "DW_TAG_compile_unit", "DW_AT_stmt_list",
                         "DW_TAG_subprogram", "kova_fn_calculate", "DW_OP_reg29", "frame.kova"):
            self.assertIn(expected, info)
        self.assertRegex(info, r'DW_TAG_formal_parameter\s+DW_AT_name\s+\("value"\)\s+'
                               r'DW_AT_location\s+\(DW_OP_fbreg -24\)')
        # `doubled` may live in its stack slot or be promoted to callee-saved x19.
        self.assertRegex(info, r'DW_TAG_variable\s+DW_AT_name\s+\("doubled"\)\s+'
                               r'DW_AT_location\s+\((?:DW_OP_fbreg -16|DW_OP_reg19 W19)\)')
        symbols = self.command("nm", self.exe)
        entry = int(re.search(r"(?m)^([0-9a-f]+) [tT] _kova_fn_calculate$", symbols)[1], 16)
        # Convert object row offsets to linked PCs without assuming the image slide.
        rows = re.findall(r"(?m)^(0x[0-9a-f]+)\s+(\d+)\s+.*is_stmt", info)
        self.assertEqual([line for _, line in rows[:3]], ["1", "2", "3"])
        for pc, line in rows[:3]:
            address = entry + int(pc, 16) - int(rows[0][0], 16)
            self.assertIn(f"frame.kova:{line}", self.command("atos", "-o", self.exe, hex(address)))

    def test_symbols_none(self):
        self.build("--release-symbols=none")
        self.assertNotIn("__DWARF", self.command("otool", "-l", self.obj))


if __name__ == "__main__":
    unittest.main()
