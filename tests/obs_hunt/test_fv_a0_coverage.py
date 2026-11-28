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


if __name__ == "__main__":
    unittest.main()
