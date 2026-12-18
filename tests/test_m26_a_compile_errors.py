"""M26-A compile-time negative tests for @derive(Validate) and Zero-KIR extensible @derive."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def compiler_bin() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class M26ACompileErrorTests(unittest.TestCase):
    def run_kova(self, args, cwd, *, env=None):
        run_env = dict(os.environ)
        if env:
            run_env.update(env)
        return subprocess.run(
            [str(compiler_bin()), *args],
            cwd=cwd,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_validate_compile_time_rule_type_errors(self):
        cases = [
            (
                "min_on_string.kova",
                'import std.validate.{validate, Validate}\n@derive(Validate)\nstruct Bad {\n    @validate(min: 1)\n    pub name: String,\n}\nfn main() {}\n',
                "E0820",
                "numeric rule",
            ),
            (
                "email_on_i64.kova",
                'import std.validate.{validate, Validate}\n@derive(Validate)\nstruct Bad {\n    @validate(email: true)\n    pub count: i64,\n}\nfn main() {}\n',
                "E0820",
                "string rule",
            ),
            (
                "min_gt_max.kova",
                'import std.validate.{validate, Validate}\n@derive(Validate)\nstruct Bad {\n    @validate(min: 100, max: 10)\n    pub age: i64,\n}\nfn main() {}\n',
                "E0820",
                "exceeds `max`",
            ),
            (
                "unknown_rule.kova",
                'import std.validate.{validate, Validate}\n@derive(Validate)\nstruct Bad {\n    @validate(not_a_real_rule: 1)\n    pub name: String,\n}\nfn main() {}\n',
                "E0803",
                "unknown or duplicate field",
            ),
            (
                "wrong_arg_type.kova",
                'import std.validate.{validate, Validate}\n@derive(Validate)\nstruct Bad {\n    @validate(min: "not_an_int")\n    pub age: i64,\n}\nfn main() {}\n',
                "E0803",
                "cannot convert value to i64",
            ),
        ]
        for fname, code, expected_code, expected_msg in cases:
            with self.subTest(case=fname), tempfile.TemporaryDirectory(prefix="m26-val-neg-") as tmp:
                src = Path(tmp) / fname
                src.write_text(code, encoding="utf-8")
                res = self.run_kova(["check", "--format=agent", str(src)], tmp)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                records = [json.loads(line) for line in res.stdout.splitlines() if line.strip().startswith("{")]
                self.assertTrue(
                    any(r.get("code") == expected_code and expected_msg in r.get("msg", "") for r in records),
                    f"expected {expected_code} containing {expected_msg!r}, got: {records}\nstderr: {res.stderr}",
                )

    def test_zero_kir_extensible_derive_custom_trait(self):
        """Verify KOVA_ZERO_KIR=1 expands user-defined @derive(FieldSummary) via kova_hir_derive."""
        with tempfile.TemporaryDirectory(prefix="m26-zero-kir-ext-") as tmp:
            src = Path(tmp) / "ext_derive_hir.kova"
            src.write_text(
                '''\
pub trait FieldSummary {
    fn summary(self) -> String {
        let mut out = meta.type_name[Self]() + "("
        comptime for (idx, field) in meta.fields(comptime Self) {
            comptime if idx > 0 {
                out = out + ","
            }
            out = out + field.name + ":" + field.type_name
        }
        return out + ")"
    }
}

@derive(FieldSummary)
pub struct Point {
    pub x: i64,
    pub y: i64,
}

fn main() {
    let p = Point { x: 3, y: 4 }
    assert(p.summary() == "Point(x:i64,y:i64)")
    assert(meta.field_count[Point]() == 2)
    assert(meta.type_name[Point]() == "Point")
    println("zero kir extensible derive ok")
}
''',
                encoding="utf-8",
            )
            out_bin = Path(tmp) / "ext_derive_hir"
            build_res = self.run_kova(["build", str(src), "-o", str(out_bin)], tmp, env={"KOVA_ZERO_KIR": "1"})
            self.assertEqual(build_res.returncode, 0, build_res.stdout + build_res.stderr)
            run_res = subprocess.run([str(out_bin)], cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(run_res.returncode, 0, run_res.stdout + run_res.stderr)
            self.assertIn("zero kir extensible derive ok", run_res.stdout)


if __name__ == "__main__":
    unittest.main()
