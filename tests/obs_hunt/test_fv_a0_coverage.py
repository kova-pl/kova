#!/usr/bin/env python3
"""Coverage accounting and regression controls for RFC-0012 candidate sites."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from scripts.obs_hunt import run_all_demos as demo
from scripts.obs_hunt.kir_vc import lower_analysis, read_capture


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def coverage_inputs():
    vcs = [
        {"id": "candidate:proved"},
        {"id": "candidate:refuted"},
        {"id": "candidate:infeasible"},
        {"id": "candidate:unreported"},
    ]
    diagnostics = [
        {"vc_id": "candidate:unsupported", "status": "unsupported"},
        {"vc_id": "candidate:missing-diagnostic", "status": "missing"},
    ]
    results = [
        {"vc_id": "candidate:proved", "status": "proved"},
        {"vc_id": "candidate:refuted", "status": "countermodel"},
        {"vc_id": "candidate:infeasible", "status": "infeasible"},
    ]
    return vcs, diagnostics, results


class CandidateCoverageTests(unittest.TestCase):
    def test_full_denominator_accounts_for_every_status(self):
        vcs, diagnostics, results = coverage_inputs()
        coverage = demo.build_candidate_coverage(vcs, diagnostics, results)

        self.assertEqual(coverage.total_sites, 6)
        self.assertEqual(coverage.total_candidate_sites, 6)
        self.assertEqual(
            {
                status: coverage.count(status)
                for status in demo.CANDIDATE_STATUSES
            },
            {
                "proved": 1,
                "refuted": 1,
                "infeasible": 1,
                "unsupported": 1,
                "missing": 2,
            },
        )
        self.assertEqual(
            coverage.as_dict()["sites"],
            {
                "candidate:infeasible": "infeasible",
                "candidate:missing-diagnostic": "missing",
                "candidate:proved": "proved",
                "candidate:refuted": "refuted",
                "candidate:unreported": "missing",
                "candidate:unsupported": "unsupported",
            },
        )

    def test_silent_vc_drop_fails_the_denominator_check(self):
        vcs, diagnostics, results = coverage_inputs()
        complete = demo.build_candidate_coverage(vcs, diagnostics, results)
        expected = complete.as_dict()
        demo.assert_candidate_coverage(complete, expected)

        dropped = demo.build_candidate_coverage(
            [vc for vc in vcs if vc["id"] != "candidate:proved"],
            diagnostics,
            [
                result
                for result in results
                if result["vc_id"] != "candidate:proved"
            ],
        )
        with self.assertRaisesRegex(
            demo.DemoFailure,
            r"total_sites expected 6, got 5",
        ):
            demo.assert_candidate_coverage(dropped, expected)

    def test_increased_unsupported_diagnostic_fails_the_denominator_check(self):
        vcs, diagnostics, results = coverage_inputs()
        complete = demo.build_candidate_coverage(vcs, diagnostics, results)
        expected = complete.as_dict()
        regressed = demo.build_candidate_coverage(
            vcs,
            [
                *diagnostics,
                {"vc_id": "candidate:new-unsupported", "status": "unsupported"},
            ],
            results,
        )

        with self.assertRaisesRegex(
            demo.DemoFailure,
            r"total_sites expected 6, got 7; unsupported expected 1, got 2",
        ):
            demo.assert_candidate_coverage(regressed, expected)

    def test_replaced_candidate_with_same_status_fails_identity_check(self):
        expected = demo.KNOWN_FIXTURE_CANDIDATE_COVERAGE
        expected_sites = dict(expected["sites"])
        replaced_site = next(
            site_id
            for site_id, status in expected_sites.items()
            if status == "proved"
        )
        replacement_site = (
            "rfc12.contracts.replacement:1.1.3.1.1:index.bounds:deadbeef"
        )
        expected_sites[replacement_site] = expected_sites.pop(replaced_site)
        replacement = demo.CandidateCoverage(expected_sites)

        with self.assertRaises(demo.DemoFailure) as raised:
            demo.assert_candidate_coverage(replacement, expected)

        message = str(raised.exception)
        self.assertIn(f"missing candidate site(s): {replaced_site}", message)
        self.assertIn(f"unexpected candidate site(s): {replacement_site}", message)

    def test_lowered_candidates_retains_diagnostics(self):
        vcs, diagnostics, _ = coverage_inputs()
        lowered = demo.LoweredCandidates(vcs, diagnostics)

        self.assertEqual(lowered, tuple(vcs))
        self.assertEqual(lowered.vcs, tuple(vcs))
        self.assertEqual(lowered.diagnostics, tuple(diagnostics))
        coverage = demo.build_candidate_coverage(lowered)
        self.assertEqual(coverage.total_sites, 6)
        self.assertEqual(coverage.unsupported, 1)

    def test_known_fixture_denominator_matches_lowering(self):
        source = FIXTURES / "rfc12_contracts.keel"
        lowering = lower_analysis(
            read_capture(FIXTURES / "rfc12_analysis.json"),
            source,
        )
        coverage = demo.build_candidate_coverage(
            lowering.vcs,
            lowering.diagnostics,
        )

        self.assertEqual(
            coverage.total_sites,
            demo.KNOWN_FIXTURE_CANDIDATE_COVERAGE["total_sites"],
        )
        self.assertEqual(
            coverage.unsupported,
            demo.KNOWN_FIXTURE_CANDIDATE_COVERAGE["unsupported"],
        )
        self.assertEqual(coverage.missing, len(lowering.vcs))
        expected_sites = demo.KNOWN_FIXTURE_CANDIDATE_COVERAGE["sites"]
        self.assertEqual(
            set(expected_sites),
            {vc["id"] for vc in lowering.vcs}
            | {diagnostic["vc_id"] for diagnostic in lowering.diagnostics},
        )

    def test_demo_report_serializes_candidate_coverage(self):
        vcs, diagnostics, results = coverage_inputs()
        coverage = demo.build_candidate_coverage(vcs, diagnostics, results)
        batch = mock.Mock()
        batch.as_dict.return_value = {}
        report = demo.DemoReport(
            z3={},
            cases=[],
            batch=batch,
            candidate_coverage=coverage,
        )

        serialized = report.as_dict()["candidate_coverage"]
        self.assertEqual(serialized["total_sites"], 6)
        self.assertEqual(serialized["total_candidate_sites"], 6)
        self.assertEqual(serialized["unsupported"], 1)
        self.assertEqual(serialized["missing"], 2)

    def test_kir_check_rejects_lowering_regressions_before_success(self):
        fake_module = SimpleNamespace(
            invoke_compiler=lambda source: {},
            lower_analysis=lambda report, source: SimpleNamespace(
                vcs=[
                    {"id": "candidate:a"},
                    {"id": "candidate:b"},
                ],
                diagnostics=[
                    {"vc_id": "candidate:u", "status": "unsupported"},
                ],
            ),
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_optional_module",
            return_value=(fake_module, True, ""),
        ), mock.patch.object(
            demo,
            "REPO_ROOT",
            Path(directory),
        ), mock.patch.object(
            demo,
            "validate_vc_v1",
            lambda vc: None,
        ):
            fixture = (
                Path(directory)
                / "tests"
                / "obs_hunt"
                / "fixtures"
                / "rfc12_contracts.keel"
            )
            fixture.parent.mkdir(parents=True)
            fixture.write_text("fn fixture() {}\n", encoding="utf-8")

            dropped_check, dropped_vcs = demo._check_kir_vc(
                mock.Mock(),
                Path(directory) / "out",
                expected_candidate_coverage={"total_sites": 4, "unsupported": 1},
            )
            unsupported_check, unsupported_vcs = demo._check_kir_vc(
                mock.Mock(),
                Path(directory) / "out",
                expected_candidate_coverage={"total_sites": 3, "unsupported": 0},
            )

        self.assertFalse(dropped_check.ok)
        self.assertIn("total_sites expected 4, got 3", dropped_check.detail)
        self.assertIsNone(dropped_vcs)
        self.assertFalse(unsupported_check.ok)
        self.assertIn(
            "unsupported expected 0, got 1",
            unsupported_check.detail,
        )
        self.assertIsNone(unsupported_vcs)

    def test_failed_backend_check_retains_confirmed_statuses(self):
        vcs = [
            {"id": "candidate:proved"},
            {"id": "candidate:refuted"},
        ]
        diagnostics = [
            {"vc_id": "candidate:unsupported", "status": "unsupported"},
        ]
        lowered = demo.LoweredCandidates(vcs, diagnostics)
        calls: dict[str, int] = {}
        first_pass = {
            "candidate:proved": "proved",
            "candidate:refuted": "countermodel",
        }

        def check_vc(vc, out_dir, *, z3_path, timeout):
            calls[vc["id"]] = calls.get(vc["id"], 0) + 1
            status = first_pass[vc["id"]]
            if vc["id"] == "candidate:refuted" and calls[vc["id"]] > 1:
                status = "proved"
            return {"status": status}

        fake_module = SimpleNamespace(
            check_vc=check_vc,
            emit_why3=lambda vc: f"module Candidate\n  goal {vc['id']}: true\n",
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_optional_module",
            return_value=(fake_module, True, ""),
        ), mock.patch.object(
            demo,
            "validate_vc_v1",
            lambda vc: None,
        ), mock.patch.object(
            demo,
            "validate_result_evidence",
            lambda result, vc: None,
        ):
            check, statuses = demo._check_vc_backends(
                [],
                mock.Mock(binary="/nonexistent", timeout=1),
                Path(directory),
                lowered,
            )

        self.assertFalse(check.ok)
        self.assertIn("nondeterministic", check.detail)
        self.assertEqual(statuses, {})
        self.assertEqual(check.confirmed_statuses, first_pass)

    def test_failed_backend_check_preserves_coverage_ledger(self):
        vcs = [
            {"id": "candidate:proved"},
            {"id": "candidate:refuted"},
        ]
        diagnostics = [
            {"vc_id": "candidate:unsupported", "status": "unsupported"},
        ]
        lowered = demo.LoweredCandidates(vcs, diagnostics)
        calls: dict[str, int] = {}

        def check_vc(vc, out_dir, *, z3_path, timeout):
            out_dir.mkdir(parents=True, exist_ok=True)
            calls[vc["id"]] = calls.get(vc["id"], 0) + 1
            status = {
                "candidate:proved": "proved",
                "candidate:refuted": "countermodel",
            }[vc["id"]]
            if vc["id"] == "candidate:refuted" and calls[vc["id"]] > 1:
                status = "proved"
            return {"status": status}

        fake_module = SimpleNamespace(
            check_vc=check_vc,
            emit_why3=lambda vc: f"module Candidate\n  goal {vc['id']}: true\n",
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_check_trace_ingest",
            return_value=demo.IntegrationCheck(
                "trace_ingest",
                False,
                False,
                True,
                "",
            ),
        ), mock.patch.object(
            demo,
            "_check_kir_vc",
            return_value=(
                demo.IntegrationCheck("kir_vc", True, True, True, "ok"),
                lowered,
            ),
        ), mock.patch.object(
            demo,
            "_optional_module",
            return_value=(fake_module, True, ""),
        ), mock.patch.object(
            demo,
            "_check_solver_runner",
            return_value=demo.IntegrationCheck(
                "solver_runner",
                True,
                True,
                True,
                "ok",
            ),
        ) as runner, mock.patch.object(
            demo,
            "validate_vc_v1",
            lambda vc: None,
        ), mock.patch.object(
            demo,
            "validate_result_evidence",
            lambda result, vc: None,
        ):
            checks = demo.run_integration_checks(
                [],
                mock.Mock(binary="/nonexistent", timeout=1),
                Path(directory),
            )

        self.assertFalse(checks[2].ok)
        self.assertEqual(
            checks.candidate_coverage.as_dict()["sites"],
            {
                "candidate:proved": "proved",
                "candidate:refuted": "refuted",
                "candidate:unsupported": "unsupported",
            },
        )
        self.assertIs(runner.call_args.args[3], lowered)
        self.assertEqual(runner.call_args.args[4], {})


if __name__ == "__main__":
    unittest.main()
