"""CLI diagnostic regressions for integer `const` identifiers in `match` patterns (KOV-1794)."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


class ConstMatchPatternDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")
        self._tmpdir = tempfile.TemporaryDirectory(prefix="kova-kov1794-const-match-")
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = Path(self._tmpdir.name).resolve()
        self.env = dict(
            os.environ,
            KOVA_INSTALLED_ROOT=str(ROOT),
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_FRONTEND_CACHE="0",
            KOVA_NO_CACHE="1",
        )

    def _run_check(self, name: str, content: str) -> subprocess.CompletedProcess:
        src = self.tmp / name
        src.write_text(content, encoding="utf-8")
        return subprocess.run(
            [str(KOVA), "check", str(src)],
            cwd=str(self.tmp),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=45,
        )

    def test_rejects_type_mismatch_between_const_and_scrutinee(self):
        res = self._run_check(
            "neg_type_mismatch.kova",
            "const TAG_A: u8 = 3\n"
            "fn main() -> i64 {\n"
            "    let x: i32 = 3\n"
            "    return match x {\n"
            "        TAG_A => 1,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n",
        )
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("E0202", combined)
        self.assertIn("TAG_A", combined)

    def test_rejects_out_of_range_u8_const_pattern(self):
        res = self._run_check(
            "neg_out_of_range.kova",
            "const TOO_BIG: u8 = 300\n"
            "fn main() -> i64 {\n"
            "    let t: u8 = 3\n"
            "    return match t {\n"
            "        TOO_BIG => 1,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n",
        )
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("E0202", combined)
        self.assertIn("out of range", combined)

    def test_rejects_negative_value_for_unsigned_const_pattern(self):
        res = self._run_check(
            "neg_signed_u8.kova",
            "const NEG_U8: u8 = -1\n"
            "fn main() -> i64 {\n"
            "    let t: u8 = 0\n"
            "    return match t {\n"
            "        NEG_U8 => 1,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n",
        )
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("E0202", combined)
        self.assertIn("out of range", combined)


if __name__ == "__main__":
    unittest.main()
