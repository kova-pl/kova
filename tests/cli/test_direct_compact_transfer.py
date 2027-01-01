"""Bound actual ELF and COFF code size for a 4 KiB by-value transfer."""
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest


class CompactTransfer(unittest.TestCase):
    def test_page_copy(self):
        compiler = os.environ.get("KOVA_BIN", "build/kova")
        with tempfile.TemporaryDirectory() as folder:
            src = Path(folder) / "page.kova"
            src.write_text("""
struct Page { bytes: [4096]u8 }
fn copy(v: Page) -> Page { return v }
fn main() -> i32 {
    let page = Page { bytes: [7; 4096] }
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


if __name__ == "__main__":
    unittest.main()
