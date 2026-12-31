import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = os.environ.get("KOVA_BIN", ROOT / "build/kova")


class SignedCounts(unittest.TestCase):
    def test_signed_signatures(self):
        paths = list((ROOT / "std/collections").rglob("*.kova"))
        paths.extend([ROOT / "std/bytes/bytes.kova", ROOT / "std/fmt/buf.kova"])
        declarations = []
        for path in paths:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if re.search(r"pub fn (try_)?reserve(_total)?\(", line) or (
                    path.name == "buf.kova" and "with_capacity(capacity:" in line
                ):
                    self.assertRegex(line, r"(additional|capacity): i64\)")
                    declarations.append(line)
        self.assertEqual(len(declarations), 70)

    def test_native_width_is_not_a_count(self):
        for owner in ("Buf", "Bytes", "Vec[i64]"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "main.kova"
                path.write_text(f"""import std.fmt.{{Buf}}
import std.bytes.{{Bytes}}
import std.collections.{{Vec}}
fn main() {{
    let n: usize = 3
    let mut owner = {owner}.new()
    owner.reserve(n)
}}
""")
                result = subprocess.run([KOVA, "check", path], cwd=ROOT,
                                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("E0202", result.stdout + result.stderr)

    def test_map_rehash_trap(self):
        subprocess.run([KOVA, "run", "tests/conformance/map_rehash_trap.kova"],
                       cwd=ROOT, check=True, timeout=120)

    def test_native(self):
        subprocess.run([KOVA, "run", "tests/fixtures/kov2037_std_counts.kova"],
                       cwd=ROOT, check=True, timeout=120)

    @unittest.skipUnless(shutil.which("node") and shutil.which("wasm-ld"),
                         "requires Node and wasm-ld")
    def test_write_buf_wasm32(self):
        with tempfile.TemporaryDirectory() as tmp:
            wasm = Path(tmp) / "write_buf.wasm"
            subprocess.run([KOVA, "build", "tests/fixtures/kov2037_write_buf.kova",
                            "--target=wasm32-unknown-unknown", "--backend=llvm", "-o", wasm],
                           cwd=ROOT, check=True, timeout=120)
            subprocess.run(["node", "-e", """
                const mod = new WebAssembly.Module(require("fs").readFileSync(process.argv[1]));
                const instance = new WebAssembly.Instance(mod, {});
                process.exitCode = instance.exports.write_buf_case();
            """, wasm], check=True, timeout=30)

    def test_targets(self):
        for target in ("wasm32-unknown-unknown", "i686-unknown-linux-gnu"):
            with self.subTest(target=target):
                for fixture in ("kov2037_target_counts.kova", "kov2037_write_buf.kova"):
                    subprocess.run([KOVA, "check", "--target=" + target,
                                    ROOT / "tests/fixtures" / fixture],
                                   cwd=ROOT, check=True, timeout=120)


if __name__ == "__main__":
    unittest.main()
