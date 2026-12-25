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

    def test_warns_unreachable_duplicate_const_arm(self):
        res = self._run_check(
            "warn_dup_const.kova",
            "const TAG_A: u8 = 0x03\n"
            "const TAG_B: u8 = 0x0D\n"
            "fn classify(t: u8) -> i64 {\n"
            "    return match t {\n"
            "        TAG_A => 1,\n"
            "        TAG_A => 2,\n"
            "        TAG_B => 3,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(3) as i32 }\n",
        )
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, combined)
        self.assertIn("W0105", combined)
        self.assertIn("unreachable match arm", combined)

    def test_warns_unreachable_duplicate_value_alias_and_literal(self):
        res = self._run_check(
            "warn_dup_alias.kova",
            "const TAG_A: u8 = 0x03\n"
            "const TAG_ALIAS: u8 = 3\n"
            "fn classify(t: u8) -> i64 {\n"
            "    return match t {\n"
            "        TAG_A => 1,\n"
            "        TAG_ALIAS => 2,\n"
            "        0x03 => 3,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(3) as i32 }\n",
        )
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, combined)
        self.assertGreaterEqual(combined.count("W0105"), 2, combined)

    def test_warns_unreachable_arm_after_wildcard_and_binding(self):
        res_wc = self._run_check(
            "warn_after_wildcard.kova",
            "const TAG_A: u8 = 0x03\n"
            "const TAG_B: u8 = 0x0D\n"
            "fn classify(t: u8) -> i64 {\n"
            "    return match t {\n"
            "        TAG_A => 1,\n"
            "        _ => 0,\n"
            "        TAG_B => 3,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(3) as i32 }\n",
        )
        combined_wc = res_wc.stdout + "\n" + res_wc.stderr
        self.assertEqual(res_wc.returncode, 0, combined_wc)
        self.assertIn("W0105", combined_wc)
        self.assertIn("catch-all", combined_wc)

        res_bind = self._run_check(
            "warn_after_binding.kova",
            "const TAG_A: u8 = 0x03\n"
            "const TAG_B: u8 = 0x0D\n"
            "fn classify(t: u8) -> i64 {\n"
            "    return match t {\n"
            "        TAG_A => 1,\n"
            "        other => builtin.to[i64](other),\n"
            "        TAG_B => 3,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(3) as i32 }\n",
        )
        combined_bind = res_bind.stdout + "\n" + res_bind.stderr
        self.assertEqual(res_bind.returncode, 0, combined_bind)
        self.assertIn("W0105", combined_bind)
        self.assertIn("catch-all", combined_bind)

    def test_no_false_unreachable_warning_on_guarded_or_distinct_const_arms(self):
        res = self._run_check(
            "ok_guarded_const.kova",
            "const TAG_A: u8 = 0x03\n"
            "const TAG_B: u8 = 0x0D\n"
            "fn classify(t: u8, flag: bool) -> i64 {\n"
            "    return match t {\n"
            "        TAG_A if flag => 1,\n"
            "        TAG_A => 2,\n"
            "        TAG_B => 3,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(3, false) as i32 }\n",
        )
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, combined)
        self.assertNotIn("W0105", combined)

    def test_signed_float_patterns_distinguish_positive_and_negative(self):
        res_ok = self._run_check(
            "ok_signed_float.kova",
            "fn classify(x: f64) -> i64 {\n"
            "    return match x {\n"
            "        1.0 => 1,\n"
            "        -1.0 => 2,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(-1.0) as i32 }\n",
        )
        combined_ok = res_ok.stdout + "\n" + res_ok.stderr
        self.assertEqual(res_ok.returncode, 0, combined_ok)
        self.assertNotIn("W0105", combined_ok)

        res_dup = self._run_check(
            "dup_neg_float.kova",
            "fn classify(x: f64) -> i64 {\n"
            "    return match x {\n"
            "        -1.0 => 1,\n"
            "        -1.0 => 2,\n"
            "        _ => 0,\n"
            "    }\n"
            "}\n"
            "fn main() -> i32 { return classify(-1.0) as i32 }\n",
        )
        combined_dup = res_dup.stdout + "\n" + res_dup.stderr
        self.assertEqual(res_dup.returncode, 0, combined_dup)
        self.assertIn("W0105", combined_dup)


if __name__ == "__main__":
    unittest.main()
