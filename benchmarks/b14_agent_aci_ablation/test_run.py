"""Unit and integration tests for Suite B14 (12-primitive Keel Agent REPL & 4-arm ablation)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SUITE = Path(__file__).resolve().parent
if str(SUITE) not in sys.path:
    sys.path.insert(0, str(SUITE))

SPEC = importlib.util.spec_from_file_location("b14_agent_aci_ablation_run", SUITE / "run.py")
assert SPEC is not None and SPEC.loader is not None
RUN = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = RUN
SPEC.loader.exec_module(RUN)

from repl_engine import (  # noqa: E402
    KeelReplEngine,
    KeelReplSession,
    ReplSandboxError,
    ReplTransactionError,
    ensure_exec_tmpdir,
)
from workloads import (  # noqa: E402
    ORACLE_W3,
    ORACLE_W4,
    ORACLE_W6,
    generate_enterprise_workspace,
    verify_holdout_oracle,
)


def find_test_keelc() -> Path | None:
    env_override = os.environ.get("KEELC")
    if env_override:
        p = Path(env_override).expanduser().resolve()
        if p.is_file() and os.access(p, os.X_OK):
            return p
    try:
        return RUN.default_keelc()
    except FileNotFoundError:
        return None


def sample_report() -> dict:
    provenance = {
        "git_head_sha": "1" * 40,
        "git_dirty": False,
        "keelc_sha256": "2" * 64,
        "libkeel_rt_sha256": "3" * 64,
        "platform": "test-platform",
        "cpu": "Test CPU",
        "logical_cpus": 8,
        "memory_bytes": 16 * 1024**3,
        "rounds": 1,
        "warmup": 0,
        "smoke": True,
        "timestamp_utc": "2026-01-01T00:00:00+00:00",
        "toolchains": {
            "keelc": {"path": "/tmp/keelc", "sha256": "2" * 64, "version": "keelc test"},
            "libkeel_rt": {"path": "/tmp/libkeel_rt.a", "sha256": "3" * 64},
            "python": {"version": "3-test", "executable": "/tmp/python"},
        },
    }
    return {
        "schema_version": "1.0",
        "suite": RUN.SUITE_NAME,
        "provenance": provenance,
        "workloads": {
            "workspace": {"package_count": 15, "analytics_packages": 4, "workspace_sloc": 480},
            "primitives_evaluated": ["k.info"],
            "arms": ["T0_cli_grep_edit", "T4_keel_repl"],
            "workflows": ["W1_local_fee_tweak"],
        },
        "metrics": {
            "arm_totals": [
                {
                    "arm": "T0_cli_grep_edit",
                    "total_turns": 4,
                    "total_schema_tokens": 1280,
                    "total_io_tokens": 900,
                    "total_tokens": 2180,
                    "total_wall_ms": {"median": 400.0, "min": 400.0, "max": 400.0, "rounds": [400.0]},
                    "total_broken_disk_states": 0,
                    "total_tests_executed_files": 14,
                    "total_tests_skipped_files": 0,
                    "public_pass_count": 1,
                    "holdout_oracle_pass_count": 1,
                    "workflow_count": 1,
                },
                {
                    "arm": "T4_keel_repl",
                    "total_turns": 2,
                    "total_schema_tokens": 380,
                    "total_io_tokens": 260,
                    "total_tokens": 640,
                    "total_wall_ms": {"median": 120.0, "min": 120.0, "max": 120.0, "rounds": [120.0]},
                    "total_broken_disk_states": 0,
                    "total_tests_executed_files": 2,
                    "total_tests_skipped_files": 12,
                    "public_pass_count": 1,
                    "holdout_oracle_pass_count": 1,
                    "workflow_count": 1,
                },
            ],
            "workflow_matrix": [
                {
                    "workflow": "W1_local_fee_tweak",
                    "arm": "T4_keel_repl",
                    "turns": 2,
                    "schema_tokens": 380,
                    "io_tokens": 260,
                    "total_tokens": 640,
                    "wall_ms": {"median": 120.0, "min": 120.0, "max": 120.0, "rounds": [120.0]},
                    "broken_disk_states": 0,
                    "tests_executed_files": 2,
                    "tests_skipped_files": 12,
                    "public_tests_ok": True,
                    "holdout_oracle_ok": True,
                }
            ],
            "comparisons": {
                "t4_vs_t0_token_reduction_pct": 70.64,
                "t4_vs_t1_token_reduction_pct": 65.0,
                "t4_vs_t2_token_reduction_pct": 48.0,
                "t4_vs_t0_turn_reduction_pct": 50.0,
                "t4_vs_t0_wall_speedup_x": 3.33,
                "t4_selective_test_skip_pct": 85.71,
            },
        },
        "verification": {
            "t4_all_holdout_oracles_passed": True,
            "t4_zero_broken_disk_states": True,
            "token_counts_deterministic": True,
        },
    }


class CLITest(unittest.TestCase):
    def test_defaults_and_flags(self) -> None:
        args = RUN.parse_args([])
        self.assertIsNone(args.keelc)
        self.assertEqual(args.analytics_packages, 16)
        self.assertEqual(args.rounds, 3)
        self.assertFalse(args.smoke)
        self.assertFalse(args.verify_sync)

        parsed = RUN.parse_args(
            ["--keelc", "/tmp/keelc", "--analytics-packages", "8", "--rounds", "2", "--smoke"]
        )
        self.assertEqual(parsed.keelc, Path("/tmp/keelc"))
        self.assertEqual(parsed.analytics_packages, 8)
        self.assertEqual(parsed.rounds, 2)
        self.assertTrue(parsed.smoke)

    def test_invalid_arguments_rejected(self) -> None:
        for bad in (["--rounds", "0"], ["--analytics-packages", "0"], ["--rounds", "abc"]):
            with self.subTest(bad=bad), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    RUN.parse_args(bad)

    def test_publish_and_verify_sync(self) -> None:
        report = sample_report()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            json_path, md_path = RUN.publish(report, out_dir)
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = RUN.main(["--verify-sync", "--out-dir", str(out_dir)])
            self.assertEqual(rc, 0)
            self.assertIn("B14 reports are in sync", stdout.getvalue())

            md_path.write_text(md_path.read_text(encoding="utf-8") + "\ntamper\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                RUN.verify_sync(out_dir)

    def test_deterministic_workspace_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a"
            b = Path(tmp) / "b"
            info_a = generate_enterprise_workspace(a, analytics_packages=3)
            info_b = generate_enterprise_workspace(b, analytics_packages=3)
            self.assertEqual(info_a, info_b)
            files_a = sorted(p.relative_to(a).as_posix() for p in (a / "src").glob("*.keel"))
            files_b = sorted(p.relative_to(b).as_posix() for p in (b / "src").glob("*.keel"))
            self.assertEqual(files_a, files_b)
            for rel in files_a:
                self.assertEqual((a / rel).read_text(), (b / rel).read_text())


@unittest.skipIf(find_test_keelc() is None, "prebuilt Stage-1 keelc not available")
class LiveReplPrimitivesTest(unittest.TestCase):
    keelc: Path
    exec_root: Path

    @classmethod
    def setUpClass(cls) -> None:
        found = find_test_keelc()
        assert found is not None
        cls.keelc = found
        cls.exec_root = ensure_exec_tmpdir()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=str(self.exec_root), prefix="b14_unit_")
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name) / "ws"
        generate_enterprise_workspace(self.ws, analytics_packages=2)
        self.engine = KeelReplEngine(self.keelc, self.ws)
        self.session = KeelReplSession(self.engine)

    def test_primitives_1_to_4_info_vars_outline_slice(self) -> None:
        tier0 = self.session.eval_cell("k.info()")
        self.assertIn("k.sym.outline", tier0)
        self.assertIn("k.verify.testAffected", tier0)

        tier1 = self.session.eval_cell('k.info("hir", "OverlayTx")')
        self.assertIn("wildcard_match", tier1)
        self.assertIn("patch(symbolOrTest: string", tier1)

        self.session.eval_cell("x = 41 + 1")
        self.assertEqual(json.loads(self.session.eval_cell("k.vars()")), ["x"])
        self.session.eval_cell('k.clear("x")')
        self.assertEqual(json.loads(self.session.eval_cell("k.vars()")), [])

        outline = json.loads(self.session.eval_cell('k.sym.outline("ledger_repo")'))
        by_name = {item["name"]: item for item in outline}
        self.assertIn("TENANT", by_name["book_net_settlement"]["inferred"]["transitiveContextReads"])
        self.assertTrue(by_name["book_net_settlement"]["inferred"]["hasOrelseFallback"])

        sliced = json.loads(self.session.eval_cell('k.sym.slice("quote_merchant_payout")'))
        type_names = {t["qualifiedName"] for t in sliced["referencedTypes"]}
        callee_names = {c["name"] for c in sliced["directCallees"]}
        self.assertIn("ent.core_types.OrderRecord", type_names)
        self.assertIn("calc_vip_rebate", callee_names)
        self.assertIn("compute_platform_fee", callee_names)

    def test_primitives_5_to_6_hir_refs_and_impls(self) -> None:
        refs = json.loads(
            self.session.eval_cell(
                'k.hir.refs("OrderStatus", {"access": ["mutate", "wildcard_match"]})'
            )
        )
        access_by_file = {(r["file"], r["access"]) for r in refs}
        self.assertIn(("src/settlement_svc.keel", "mutate"), access_by_file)
        self.assertIn(("src/billing_invoice.keel", "wildcard_match"), access_by_file)
        self.assertIn(("src/risk_reserve.keel", "wildcard_match"), access_by_file)
        self.assertTrue(all(not r["file"].startswith("src/analytics_") for r in refs))

        impls = json.loads(self.session.eval_cell('k.hir.impls("PaymentChannel")'))
        self.assertEqual(len(impls), 4)
        self.assertEqual(
            {i["forType"] for i in impls},
            {"StripeChannel", "AdyenChannel", "WechatChannel", "AlipayChannel"},
        )

    def test_primitives_7_to_10_tx_error_gate_preserves_disk(self) -> None:
        orig_bytes = (self.ws / "src/pricing_rules.keel").read_bytes()
        bad_res = json.loads(
            self.session.eval_cell(
                'tx = k.tx.begin("bad")\n'
                'tx.patch("compute_platform_fee", "return fee", "return \\"wrong_type\\"")\n'
                "tx.commit()"
            )
        )
        self.assertFalse(bad_res["committed"])
        self.assertGreaterEqual(len(bad_res["check"]["newDiagnostics"]), 1)
        self.assertEqual((self.ws / "src/pricing_rules.keel").read_bytes(), orig_bytes)
        self.session.eval_cell("tx.rollback()")

        with self.assertRaises(ReplTransactionError):
            self.session.eval_cell(
                'tx2 = k.tx.begin("dup")\n'
                'tx2.patch("compute_platform_fee", "rate_bps =", "rate_bps =")'
            )

    def test_primitives_11_to_12_semantic_rename_and_selective_tests(self) -> None:
        commit_res = json.loads(
            self.session.eval_cell(
                'tx = k.tx.begin("ren")\n'
                'k.refactor.rename(tx, "calc_vip_rebate", "compute_tier_rebate")\n'
                'tx.commit({"runAffectedTests": True})'
            )
        )
        self.assertTrue(commit_res["committed"])
        self.assertTrue(commit_res["tests"]["ok"])
        self.assertGreater(commit_res["tests"]["skippedFiles"], 0)
        self.assertTrue(verify_holdout_oracle(self.keelc, self.ws, ORACLE_W6))

    def test_sandbox_forbids_imports_dunders_and_excess_fuel(self) -> None:
        for snippet in ("import os", "__builtins__", "k._engine"):
            with self.subTest(snippet=snippet):
                with self.assertRaises(ReplSandboxError):
                    self.session.eval_cell(snippet)

        with self.assertRaises(ReplSandboxError):
            self.session.eval_cell("s = 0\nfor i in range(500):\n    s = s + i\ns", fuel=25)

    def test_smoke_ablation_end_to_end(self) -> None:
        out_dir = Path(self._tmp.name) / "smoke-out"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = RUN.main(
                ["--keelc", str(self.keelc), "--smoke", "--out-dir", str(out_dir)]
            )
        self.assertEqual(rc, 0, stderr.getvalue())
        RUN.verify_sync(out_dir)
        report = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
        self.assertTrue(report["verification"]["t4_all_holdout_oracles_passed"])
        self.assertTrue(report["verification"]["t4_zero_broken_disk_states"])
        self.assertTrue(report["verification"]["t5_all_holdout_oracles_passed"])
        self.assertTrue(report["verification"]["t5_zero_broken_disk_states"])
        # Verify holdout W3 and W4 caught semantic bugs in T0/T1 while T4 passed.
        matrix = {(m["workflow"], m["arm"]): m for m in report["metrics"]["workflow_matrix"]}
        self.assertFalse(matrix[("W3_enum_wildcard_evolution", "T1_serena_classic")]["holdout_oracle_ok"])
        self.assertTrue(matrix[("W3_enum_wildcard_evolution", "T4_keel_repl")]["holdout_oracle_ok"])
        self.assertFalse(matrix[("W4_implicit_context_cron", "T1_serena_classic")]["holdout_oracle_ok"])
        self.assertTrue(matrix[("W4_implicit_context_cron", "T4_keel_repl")]["holdout_oracle_ok"])
        self.assertTrue(matrix[("W3_enum_wildcard_evolution", "T5_keelc_mcp_native")]["holdout_oracle_ok"])
        self.assertTrue(matrix[("W5_trait_sig_multi_pkg", "T5_keelc_mcp_native")]["holdout_oracle_ok"])


if __name__ == "__main__":
    unittest.main()
