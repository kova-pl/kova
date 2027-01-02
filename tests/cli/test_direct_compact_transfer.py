"""Bound actual ELF and COFF code size and verify patched prologue copy loops."""
import os
from pathlib import Path
import platform
import re
import struct
import subprocess
import tempfile
import unittest


BRANCH_RE = re.compile(
    r"^\s*([0-9a-f]+):\s+((?:[0-9a-f]{2}\s+)+)\s*(j[a-z]+)\s+0x([0-9a-f]+)",
    re.M,
)


def _check_patched_copy_loops(test: unittest.TestCase, obj: Path, fn_name: str) -> None:
    asm = subprocess.check_output(["objdump", "-d", str(obj)], text=True)
    header = f"<{fn_name}>:"
    test.assertIn(header, asm)
    body = asm.split(header, 1)[1].split("\n\n", 1)[0]

    jbe_fwd = 0
    jne_back = 0
    jmp_fwd = 0
    for addr_s, raw_s, mnemonic, target_s in BRANCH_RE.findall(body):
        addr = int(addr_s, 16)
        raw = raw_s.split()
        target = int(target_s, 16)
        next_ip = addr + len(raw)
        if mnemonic != "jmp":
            # Conditional jump targeting next_ip indicates an unpatched rel32 == 0 fixup.
            test.assertNotEqual(
                target,
                next_ip,
                f"unpatched conditional branch {mnemonic} at 0x{addr:x} in {fn_name}",
            )
        if mnemonic == "jbe" and target > next_ip:
            jbe_fwd += 1
        elif mnemonic == "jne" and target < addr:
            jne_back += 1
        elif mnemonic == "jmp" and target > next_ip:
            jmp_fwd += 1

    # Both the backward and forward bulk loops in the prologue copy must be patched,
    # alongside the overlap check (jbe) and skip jump (jmp) around the forward path.
    test.assertGreaterEqual(jbe_fwd, 1, f"missing forward jbe in {fn_name}")
    test.assertGreaterEqual(jne_back, 2, f"missing patched backward jne loops in {fn_name}")
    test.assertGreaterEqual(jmp_fwd, 1, f"missing forward jmp in {fn_name}")


class CompactTransfer(unittest.TestCase):
    def test_page_copy(self):
        compiler = os.environ.get("KOVA_BIN", "build/kova")
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "page.kova"
            src.write_text("""
struct Page { bytes: [4103]u8 }
fn copy(v: Page) -> Page { return v }
fn main() -> i32 {
    let page = Page { bytes: [7; 4103] }
    let _ = copy(page)
    return 0
}
""")
            for target in ("x86_64-unknown-linux-musl", "x86_64-pc-windows-msvc"):
                with self.subTest(target=target):
                    obj = src.with_suffix(".o")
                    subprocess.run([compiler, "build", src, f"--target={target}",
                                    "--backend=direct-strict", "--emit-obj", "-o", obj],
                                   check=True, timeout=240)
                    data = obj.read_bytes()
                    if "linux" in target:
                        self.assertEqual(data[:4], b"\x7fELF")
                        offset, = struct.unpack_from("<Q", data, 40)
                        stride, count = struct.unpack_from("<HH", data, 58)
                        sections = [offset + i * stride for i in range(count)]
                        size = sum(struct.unpack_from("<Q", data, p + 32)[0]
                                   for p in sections if data[p + 8] & 4)
                    else:
                        machine, count = struct.unpack_from("<HH", data)
                        self.assertEqual(machine, 0x8664)
                        # Long .text$function COMDAT names are string-table references.
                        sections = [20 + i * 40 for i in range(count)]
                        size = sum(struct.unpack_from("<I", data, p + 16)[0]
                                   for p in sections if data[p + 36] & 0x20)
                    self.assertGreater(size, 100)
                    self.assertLess(size, 4096)
                    _check_patched_copy_loops(self, obj, "kova_fn_copy")

    @unittest.skipUnless(platform.machine() in ("x86_64", "AMD64"), "native x86_64 execution")
    def test_odd_page_runtime_bytes(self):
        compiler = os.environ.get("KOVA_BIN", "build/kova")
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "odd_bytes.kova"
            src.write_text("""
struct OddPage { bytes: [4103]u8 }
fn copy(v: OddPage) -> OddPage { return v }
fn main() -> i32 {
    let mut page = OddPage { bytes: [7; 4103] }
    page.bytes[0] = 11
    page.bytes[2047] = 22
    page.bytes[4095] = 33
    page.bytes[4102] = 44
    let out = copy(page)
    if out.bytes[0] != 11 { return 1 }
    if out.bytes[2047] != 22 { return 2 }
    if out.bytes[4095] != 33 { return 3 }
    if out.bytes[4102] != 44 { return 4 }
    return 0
}
""")
            exe = src.with_suffix(".exe" if platform.system() == "Windows" else "")
            subprocess.run([compiler, "build", src, "--backend=direct-strict", "-o", exe],
                           check=True, timeout=240)
            subprocess.run([str(exe)], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
