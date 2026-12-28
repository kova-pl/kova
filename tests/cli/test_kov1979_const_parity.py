"""KOV-1976 percentage validation at runtime and in required const contexts."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ["KOVA_BIN"]).resolve()
DOMAIN = (Path(__file__).parent / "checked-constructors-immutable/domain.kova").read_text(encoding="utf-8")
CONST_DOMAIN = DOMAIN.replace("fn valid_percentage(", "const fn valid_percentage(", 1)

REQUIRED_CONST = """
const fn require_percentage(value: i64) -> Percentage {
    assert_msg(valid_percentage(value), "invalid percentage in required const context")
    return Percentage { value: value }
}
"""

RUNTIME = """
const VALID: i64 = 50
const INVALID: i64 = 150
const VERIFIED: Percentage = require_percentage(VALID)

fn main() -> i64 {
    assert_eq(VERIFIED.value, VALID)
    let setting = env_get("KOVA_TEST_PERCENT") ?? ""
    let dynamic: i64 = if setting == "valid" { VALID } else { INVALID }
    match Percentage.try_new(dynamic) {
        Ok(value) => {
            assert_eq(setting, "valid")
            let expected = Percentage.try_new(50) catch { return 2 }
            assert_eq(value.value, expected.value)
            assert_eq(value.value, 50)
        }
        Err(error) => {
            assert_eq(setting, "invalid")
            match Percentage.try_new(150) {
                Ok(_) => { return 3 }
                Err(expected) => {
                    assert(error == expected)
                    assert(error == DomainError.InvalidPercentage)
                }
            }
        }
    }
    println(setting)
    return 0
}
"""


class ConstParity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "main.kova"

    def kova(self, verb, opt, *args, setting=""):
        return subprocess.run(
            [BIN, verb, self.source, f"--opt={opt}", *args],
            cwd=self.root, capture_output=True, encoding="utf-8", timeout=90,
            env=dict(
                os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                KOVA_TEST_PERCENT=setting, KEEL_FRONTEND_CACHE="0",
            ),
        )

    def test_constant_and_dynamic_results_match_at_both_optimization_levels(self):
        source = CONST_DOMAIN.replace("package domain_invariants\n", "package domain_invariants\nimport std.process.{env_get}\n", 1)
        self.source.write_text(source + REQUIRED_CONST + RUNTIME, encoding="utf-8")
        ir = self.kova("check", 0, "--emit-llvm")
        self.assertEqual(ir.returncode, 0, ir.stderr)
        self.assertRegex(ir.stdout, r"(?m)^@VERIFIED = .*\bconstant\b")
        for opt in (0, 2):
            for setting in ("valid", "invalid"):
                with self.subTest(opt=opt, setting=setting):
                    result = self.kova("run", opt, setting=setting)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stdout.strip(), setting)

    def test_only_explicitly_required_invalid_value_is_rejected(self):
        self.source.write_text(
            CONST_DOMAIN + REQUIRED_CONST + "\nconst BAD: Percentage = require_percentage(150)\nfn main() {}\n",
            encoding="utf-8",
        )
        for opt in (0, 2):
            with self.subTest(opt=opt):
                result = self.kova("check", opt)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 1, output)
                self.assertIn("[E0202]", output)
                self.assertIn(
                    "const assertion failed: invalid percentage in required const context",
                    output,
                )
                self.assertNotIn("budget exhausted", output)

    def test_evaluation_budget_diagnostic_is_distinct_from_invalid_input(self):
        for body, limit in (
            ("while true {} return 50", "1,000,000 steps"),
            ("return evaluate_percentage()", "recursion depth of 128"),
        ):
            self.source.write_text(
                f"{DOMAIN}\nconst fn evaluate_percentage() -> i64 {{ {body} }}\n"
                "const INPUT: i64 = evaluate_percentage()\n"
                "fn main() { let _ = Percentage.try_new(INPUT) }\n",
                encoding="utf-8",
            )
            for opt in (0, 2):
                with self.subTest(opt=opt, limit=limit):
                    result = self.kova("check", opt)
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 1, output)
                    self.assertIn("[E0202]", output)
                    self.assertIn("const evaluation exceeded " + limit, output)
                    self.assertIn("compile-time evaluation budget exhausted", output)
                    self.assertNotIn("invalid percentage in required const context", output)


if __name__ == "__main__":
    unittest.main()
