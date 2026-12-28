import os
from pathlib import Path
import re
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
            for line in path.read_text().splitlines():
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
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("E0202", result.stdout + result.stderr)

    def test_native(self):
        subprocess.run([KOVA, "run", "tests/fixtures/kov2037_std_counts.kova"],
                       cwd=ROOT, check=True, timeout=120)

    def test_targets(self):
        for target in ("wasm32-unknown-unknown", "i686-unknown-linux-gnu"):
            with self.subTest(target=target):
                subprocess.run([KOVA, "check", "--target=" + target,
                                "tests/fixtures/kov2037_target_counts.kova"],
                               cwd=ROOT, check=True, timeout=120)


if __name__ == "__main__":
    unittest.main()
