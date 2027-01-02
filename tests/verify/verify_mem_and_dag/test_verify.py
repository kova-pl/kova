"""End-to-end regressions for verify source scanning and proof dependencies."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()
if "KOVA_BIN" not in os.environ and not KOVA.is_file():
    KOVA = ROOT / "build/kova"


class VerifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="verify-dag-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8", newline="\n")
        return path

    def verify(self, target, *args, code=0, measure=False):
        command = [KOVA, "verify", target, "--format=json", *args]
        if measure:
            # Measure this invocation only. RUSAGE_CHILDREN would also include
            # the high-water mark of any earlier solver or compiler process.
            flags = ["-l"] if sys.platform == "darwin" else ["-f", "%M maximum resident set size"]
            command = ["/usr/bin/time", *flags, *command]
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                   KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"), KOVA_NO_CACHE="1")
        start = time.monotonic()
        proc = subprocess.run(command, cwd=self.root, env=env, capture_output=True,
                              encoding="utf-8", timeout=240)
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["schema"], "kova.verify.v1")
        self.assertEqual(report["exit_code"], code)
        if measure:
            peak = re.search(r"(\d+)\s+maximum resident set size", proc.stderr)
            self.assertIsNotNone(peak, proc.stderr)
            rss = int(peak[1]) * (1 if sys.platform == "darwin" else 1024)
            self.assertLess(rss, 100_000_000, f"peak RSS {rss} bytes")
            self.assertLess(elapsed, 1.0, f"verify took {elapsed:.3f}s")
        return report

    @unittest.skipUnless(sys.platform in ("darwin", "linux") and Path("/usr/bin/time").exists(),
                         "requires macOS or GNU time")
    def test_large_contractless_target_skips_heavy_imports(self):
        # Comparable in size to window_op.kova. Repeated suffix copies during
        # lease scanning would exhaust the RSS budget even without the DAG.
        source = """package main
import std.collections.{Vec, HashMap}
import std.json.{JsonBuilder}
import lib.{broken}
""" + "".join(f"pub fn window_{i}(x: i64) -> i64 {{ return x + {i} }}\n" for i in range(2400))
        # A broken dependency makes accidental DAG execution observable.
        self.write("lib/lib.kova", "package lib\npub fn broken() -> i64 { return false }\n")
        report = self.verify(self.write("main.kova", source), measure=True)
        self.assertEqual(report["verdict"], "NO_GOALS")
        self.assertEqual(report["summary"]["goals_total"], 0)
        self.assertEqual(report["targets"], [])

    def test_g2_order_lines_and_lease_state_without_contracts(self):
        target = self.write("scan.kova", """package scan
// @range_bound "size"  1...3  range(2, 7)
// prefix_lease_read ignored
// lease_acquire buf
// lease_write buf
// lease_write buf
// lease_release buf
// lease_read buf
// @lease "another"  lo..hi
pub fn empty() -> i64 { return 0 }
""")
        output = self.root / "obligations.json"
        report = self.verify(target, "--emit-g2-obligations", output, code=10)
        items = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual([(i["kind"], i["subject"], i["span_line"], i["status"]) for i in items], [
            ("lease_acquire", "buf", 4, "proven"),
            ("lease_write", "buf", 5, "proven"),
            ("lease_write", "buf", 6, "violated"),
            ("lease_release", "buf", 7, "proven"),
            ("lease_read", "buf", 8, "violated"),
            ("lease_decl", "another", 9, "unproven"),
            ("range", "1..3", 2, "proven"),
            ("range", "<dynamic>", 9, "unproven"),
            ("range_call", "2,7", 2, "proven"),
            ("range_bound", "size", 2, "unproven"),
        ])
        self.assertEqual(report["summary"]["g2_obligations_count"], len(items))
        self.assertEqual(report["summary"]["g2_obligations_proven"], 5)
        self.assertEqual(report["summary"]["g2_obligations_violated"], 2)

    def assert_proved(self, report, function):
        self.assertEqual(report["verdict"], "PROVED")
        self.assertEqual([t["function"] for t in report["targets"]], [function])
        summary = report["summary"]
        self.assertGreater(summary["goals_total"], 0)
        self.assertEqual(summary["goals_proved"], summary["goals_total"])

    def test_vec_of_string_with_real_proof_goals(self):
        target = self.write("sample.kova", """package sample
import std.collections.{Vec}
pub fn size(names: Vec[String]) -> i64 { return names.len() }

@requires(x >= 0 && x <= 100)
@ensures(res => res > 0)
pub fn inc(x: i64) -> i64 { return x + 1 }
""")
        report = self.verify(target)
        self.assertNotIn("cannot compile proof dependencies", report.get("error", ""))
        self.assert_proved(report, "inc")

    def test_dependency_error_points_to_imported_source(self):
        target = self.write("main.kova", """package main
import lib.{broken}
@ensures(res => res == x)
pub fn identity(x: i64) -> i64 { return x }
""")
        for body, diagnostic in (
            ("let x = )\n    return x", "3:13: error[E0101]: expected an expression"),
            ("return true", "3:5: error[E0202]: return type mismatch: expected `i64`, got `bool`"),
        ):
            with self.subTest(body=body):
                dep = self.write("lib/lib.kova", f"package lib\npub fn broken() -> i64 {{\n    {body}\n}}\n")
                report = self.verify(target, code=2)
                self.assertEqual(report["verdict"], "INFRA_ERROR")
                self.assertEqual(report["error"], f"{dep.as_posix()}:{diagnostic}")

    def test_loop_invariant_alone_selects_its_function(self):
        target = self.write("loops.kova", """package loops
pub fn unrelated() -> i64 { return 0 }
pub fn count() -> i64 {
    let mut i: i64 = 0
    @loop_invariant(i > 0)
    while i < 3 { i += 1 }
    return i
}
""")
        report = self.verify(target, code=10)
        self.assertEqual(report["verdict"], "FAILED")
        self.assertEqual([t["function"] for t in report["targets"]], ["count"])
        self.assertGreater(report["summary"]["goals_failed"], 0)

    def test_standalone_main_ignores_broken_sibling_import(self):
        target = self.write("identity.kova", """package main
@ensures(res => res == x)
pub fn identity(x: i64) -> i64 { return x }
""")
        self.write("unrelated.kova", """package main
import std.missing_sibling_module.{broken}
pub fn other() -> i64 { return broken() }
""")
        self.assert_proved(self.verify(target), "identity")

    def test_standalone_main_follows_explicit_helper_imports(self):
        target = self.write("entry.kova", """package main
import helper.{answer}
@ensures(res => res == 42)
pub fn read_answer() -> i64 { return answer() }
""")
        self.write("helper.kova", """package main
import values.{ANSWER}
@pure @no_suspend
pub fn answer() -> i64 { return ANSWER }
""")
        self.write("values.kova", "package main\npub const ANSWER: i64 = 42\n")
        self.write("unrelated.kova", "package main\nimport std.missing_sibling_module.{broken}\n")
        self.assert_proved(self.verify(target), "read_answer")

    def test_unannotated_functions_inherit_sibling_invariant(self):
        self.write("account.kova", """package accounts
@invariant(self.balance >= 0)
pub struct Account { pub balance: i64, }
""")
        target = self.write("update.kova", """package accounts
pub fn create() -> Account { return Account { balance: -1 } }
pub fn overdraw(mut account: Account) -> void { account.balance = -1 }
""")
        report = self.verify(target, code=10)
        self.assertEqual(report["verdict"], "FAILED")
        self.assertCountEqual([t["function"] for t in report["targets"]], ["create", "overdraw"])
        self.assertTrue(all(t["verdict"] == "failed" for t in report["targets"]))
        self.assertIn("struct_invariant", [r["kind"] for r in report["results"]])

    def test_standalone_inherits_explicitly_imported_invariant(self):
        self.write("account.kova", """package main
@invariant(self.balance >= 0)
pub struct Account { pub balance: i64, }
""")
        target = self.write("create.kova", """package main
import account.{Account}
pub fn create() -> Account { return Account { balance: -1 } }
""")
        report = self.verify(target, code=10)
        self.assertEqual(report["verdict"], "FAILED")
        self.assertEqual([t["function"] for t in report["targets"]], ["create"])

    def test_standalone_inherits_directory_import_invariant(self):
        self.write("helpers/account.kova", """package main
@invariant(self.balance >= 0)
pub struct Account { pub balance: i64, }
""")
        target = self.write("create.kova", """package main
import helpers.{Account}
pub fn create() -> Account { return Account { balance: -1 } }
""")
        report = self.verify(target, code=10)
        self.assertEqual(report["verdict"], "FAILED")
        self.assertEqual([t["function"] for t in report["targets"]], ["create"])
        self.assertIn("struct_invariant", [r["kind"] for r in report["results"]])

    def test_dotted_import_inherits_leaf_directory_invariant(self):
        self.write("helpers/account.kova", """package main
@invariant(self.balance >= 0)
pub struct Account { pub balance: i64, }
""")
        target = self.write("create.kova", """package main
import accounts.helpers
pub fn create() -> Account { return Account { balance: -1 } }
""")
        report = self.verify(target, code=10)
        self.assertEqual(report["verdict"], "FAILED")
        self.assertEqual([t["function"] for t in report["targets"]], ["create"])
        self.assertIn(("create", "struct_invariant", "failed"), [
            (r["function"], r["kind"], r["goal_verdict"]) for r in report["results"]
        ])

    def test_sibling_comments_and_strings_do_not_force_discovery(self):
        self.write("comments.kova", """package accounts
// @invariant(self.balance >= 0)
pub fn example() -> String { return "@invariant(false)" }
""")
        target = self.write("empty.kova", """package accounts
import std.missing_module.{broken}
pub fn empty() -> i64 { return 0 }
""")
        self.assertEqual(self.verify(target)["verdict"], "NO_GOALS")

    def test_fn_selects_inductive_proof_and_replays_receipt(self):
        target = self.write("loops.kova", """package loops
@requires(n >= 0 && n <= 10)
@ensures(res => res == n)
pub fn count(n: i64) -> i64 {
    let mut i: i64 = 0
    @loop_invariant(i >= 0 && i <= n)
    while i < n { i += 1 }
    return i
}

@ensures(res => res == 1)
pub fn wrong() -> i64 { return 0 }
""")
        receipt = self.root / "count.json"
        report = self.verify(target, "--fn", "count", "--emit-receipt", receipt)
        self.assert_proved(report, "count")
        self.assertEqual(report["targets"][0]["proof_mode"], "inductive")
        replay = self.verify(target, "--fn", "count", "--check-receipt", receipt)
        self.assertTrue(replay["receipt_fresh"])
        self.assertEqual(replay["verdict"], "PROVED")
        self.assertEqual(replay["targets"][0]["verdict"], "checked_receipt")
        failure = self.verify(target, "--fn", "wrong", code=10)
        self.assertEqual(failure["verdict"], "FAILED")
        self.assertGreater(failure["summary"]["goals_failed"], 0)

    def test_transitive_proof_source_invalidates_receipt(self):
        target = self.write("api.kova", """package api
import predicates.{valid}
@requires(valid[i64](x))
@ensures(result == x)
pub fn checked(x: i64) -> i64 { return x }
""")
        self.write("predicates.kova", """package predicates
import constants.{LIMIT}
@pure @no_suspend
pub fn valid[T](x: T) -> bool { return LIMIT >= 0 }
""")
        self.write("constants.kova", "package constants\npub const LIMIT: i64 = 0\n")
        receipt = self.root / "proof.json"
        first = self.verify(target, "--emit-receipt", receipt)
        self.assert_proved(first, "checked")
        self.assertTrue(self.verify(target, "--check-receipt", receipt)["receipt_fresh"])
        # Preserve the folded value so only the upstream source identifies the edit.
        self.write("constants.kova", "package constants\npub const LIMIT: i64 = 1 - 1\n")
        stale = self.verify(target, "--check-receipt", receipt, code=11)
        self.assertEqual(stale["verdict"], "STALE")
        self.assertFalse(stale["receipt_fresh"])
        self.assertNotEqual(first["invalidation"]["dependency_digest"],
                            stale["invalidation"]["dependency_digest"])


if __name__ == "__main__":
    unittest.main()
