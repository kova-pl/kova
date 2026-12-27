"""KOV-2000 ([P0 · 163]): Control-flow invalidation & borrow witness suite.

Verifies:
1. Pure-Kova `stage1.hir_facts.lifetime_flow` conformance suite (`resource_flow`
   may-origin union vs must-guaranteed intersection, conservative Unknown on
   budget exhaustion, structured creation/invalidation/reuse/peak-memory
   witnesses, R18 guard-failure vs arm-hit move, R22 distinct objects & unknown
   writes, R25 branch-move/reinit/Copy/no-resurrection, R26 MVS reservation/
   short-read end/activation/abnormal exit, plus internal cost benchmark).
2. Reused `tests/stage1_conformance/hir_lifetime_flow_test.kova` fixtures.
3. End-to-end Kova source fixtures compiled/checked with Stage-1 `kova`.
"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kov2000" / "kova.exe")).resolve()


class Kov2000LifetimeFlowWitnessTests(unittest.TestCase):
    def setUp(self):
        self.kova = KOVA_BIN
        self.assertTrue(self.kova.is_file(), f"Missing Kova compiler binary: {self.kova}")
        self.env = {
            **os.environ,
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
            "KEEL_NO_CACHE": "1",
        }

    def run_kova(self, *args, cwd=ROOT, expected_rc=0, timeout=180):
        res = subprocess.run(
            [str(self.kova), *map(str, args)],
            cwd=cwd,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        self.assertEqual(
            res.returncode,
            expected_rc,
            f"cmd={args}\nrc={res.returncode} (expected {expected_rc})\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        return res

    def test_resource_flow_witness_conformance_and_benchmark(self):
        fixture = ROOT / "tests" / "stage1_conformance" / "kov2000_lifetime_flow_witness_test.kova"
        res = self.run_kova("run", "--opt=0", fixture)
        self.assertIn("kov2000_lifetime_flow_witness_test PASS", res.stdout)

    def test_reused_hir_lifetime_flow_fixtures(self):
        src = (ROOT / "tests" / "stage1_conformance" / "hir_lifetime_flow_test.kova").read_text(encoding="utf-8")
        # Give standalone package name so Stage-1 doesn't scan unrelated tests in tests/stage1_conformance/.
        standalone = src.replace("package kova_stage1", "package hir_lifetime_flow_standalone_test", 1)
        with tempfile.TemporaryDirectory(prefix="kov2000-reused-") as td:
            path = Path(td) / "hir_lifetime_flow_standalone_test.kova"
            path.write_text(standalone, encoding="utf-8")
            self.run_kova("run", "--opt=0", path)

    def test_source_guard_fail_vs_arm_hit_and_branch_move_reinit(self):
        with tempfile.TemporaryDirectory(prefix="kov2000-src-") as td:
            tmp = Path(td)
            # Positive: Copy read does not invalidate source; guard-fail fallthrough keeps
            # original value valid; branch partial move followed by field reinit restores whole read.
            pos = tmp / "pos.kova"
            pos.write_text("""\
package kov2000_src_pos

@unique
struct Token { id: i64 }

struct Pair { a: Token, b: Token }

enum Choice { Hit(Token), Other(i64) }

fn guard_fallthrough_ok() -> i64 {
    let x: i64 = 10
    let y = x
    let z = x + y
    let c = Choice.Hit(Token { id: 3 })
    let out = match c {
        Choice.Hit(t) if t.id > 100 => t.id,
        Choice.Hit(t) => t.id + z,
        Choice.Other(v) => v,
    }
    return out
}

fn branch_move_reinit_ok(flag: bool) -> i64 {
    let mut p = Pair { a: Token { id: 1 }, b: Token { id: 2 } }
    if flag {
        let taken = move p.a
        let _ = taken.id
        p.a = Token { id: 9 }
    }
    return p.a.id + p.b.id
}

fn main() -> i64 {
    assert_eq(guard_fallthrough_ok(), 23)
    assert_eq(branch_move_reinit_ok(true), 11)
    assert_eq(branch_move_reinit_ok(false), 3)
    return 0
}
""", encoding="utf-8")
            self.run_kova("run", "--opt=0", pos)

            # Negative: one branch moves a unique field without reinitializing before whole read -> rejected!
            neg_branch = tmp / "neg_branch_move.kova"
            neg_branch.write_text("""\
package kov2000_src_neg_branch

@unique
struct Token { id: i64 }

struct Pair { a: Token, b: Token }

fn consume_pair(move p: Pair) -> i64 { return p.a.id + p.b.id }

fn bad_merge(flag: bool) -> i64 {
    let p = Pair { a: Token { id: 1 }, b: Token { id: 2 } }
    if flag {
        let _taken = move p.a
    }
    return consume_pair(move p)
}

fn main() -> i64 { return bad_merge(true) }
""", encoding="utf-8")
            res_neg = self.run_kova("check", neg_branch, expected_rc=1)
            combined = res_neg.stdout + res_neg.stderr
            self.assertTrue("E0208" in combined or "moved" in combined.lower(), combined)

            # Negative: arm-hit move invalidates source binding -> rejected on subsequent reuse!
            neg_arm = tmp / "neg_arm_consume.kova"
            neg_arm.write_text("""\
package kov2000_src_neg_arm

@unique
struct Token { id: i64 }

enum Choice { Hit(Token), Empty }

fn bad_reuse() -> i64 {
    let c = Choice.Hit(Token { id: 5 })
    let v = match move c {
        Choice.Hit(t) => t.id,
        Choice.Empty => 0,
    }
    let again = match move c {
        Choice.Hit(t) => t.id,
        Choice.Empty => 0,
    }
    return v + again
}

fn main() -> i64 { return bad_reuse() }
""", encoding="utf-8")
            res_arm = self.run_kova("check", neg_arm, expected_rc=1)
            combined_arm = res_arm.stdout + res_arm.stderr
            self.assertTrue("E0208" in combined_arm or "moved" in combined_arm.lower(), combined_arm)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and not sys.argv[1].startswith("-"):
        KOVA_BIN = Path(sys.argv.pop(1)).resolve()
    unittest.main()
