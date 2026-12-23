"""RFC-04 P3a coverage for CPU selection and portable scalar SIMD fallback."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Rfc04P3aSimdCpuTests(unittest.TestCase):
    def run_kova(self, work, *args, status=0):
        result = subprocess.run([str(KOVA), *map(str, args)], cwd=work,
                                capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def test_cpu_attribute_and_simd_splat_ctz(self):
        source = r'''
fn main() -> i64 {
    let lanes: u8x16 = builtin.splat_u8x16(7)
    assert(lanes[0] == 7)
    assert(builtin.ctz_u16(16) == 4)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-p3a-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            generic = self.run_kova(work, "check", "--emit-llvm", "--cpu=generic", entry).stdout
            self.assertIn('target-cpu="generic"', generic)

    def test_cpu_native_is_accepted(self):
        source = "fn main() -> i64 { return 0 }\n"
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-p3a-native-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            result = self.run_kova(work, "check", "--cpu=native", entry)
            self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
