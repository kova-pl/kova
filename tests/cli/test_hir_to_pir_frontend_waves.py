"""Regression coverage for the incremental frontend HIR body handoff."""

import json
import unittest

from test_direct_x86_64_pir_diff import CompilerTest


class FrontendHirToPirWaves(CompilerTest):
    def test_scalar_return_uses_typed_body_in_check(self):
        source = self.directory / "scalar-return.kova"
        source.write_text(
            """package frontend_hir_scalar

pub fn signed_min() -> i64 { return -9223372036854775808 }
pub fn mask(value: u64) -> u64 { return (value << 1) | 0xff }
pub fn ordered(a: i64, b: i64) -> bool { return a < b && true }
fn main() -> i64 { return (21 + 20) - 41 }
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn("kova stage memory: frontend_released ", trace)
        self.assertIn("kova stage memory: frontend_typed_hir_to_pir ", trace)

        sema = json.loads(self.command(
            self.compiler, "check", source, "--emit-sema-json", read=True,
        ))
        self.assertTrue(sema["body_facts_available"])
        self.assertLess(sema["fn_hir_arena_high_watermark"], 2_000_000)

        # The LLVM compatibility route preserves execution with instrumentation.
        self.command(self.compiler, "run", source, "--sanitize=mem")

    def test_multiple_statements_keep_compatibility_body(self):
        source = self.directory / "compatibility-return.kova"
        source.write_text(
            """package frontend_hir_compatibility

fn main() -> i64 {
    let result = 41
    return result - 41
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn("kova stage memory: stage1_verify_emitted_kir ", trace)
        self.assertNotIn("kova stage memory: frontend_typed_hir_to_pir ", trace)


if __name__ == "__main__":
    unittest.main()
