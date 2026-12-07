#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1160 (MVS-E02 Decision Complexity Scale)."""

from __future__ import annotations

import json
import unittest

from research.mvs_e02_decision_scale.run_e02_decision_scale_experiment import (
    MODULE_DIR,
    SCHEMA_PATH,
    run_experiment,
)


class TestKov1160MvsE02DecisionScale(unittest.TestCase):
    def test_schema_and_experiment_outputs(self) -> None:
        self.assertTrue(SCHEMA_PATH.exists(), "decision_graph_schema.json must exist")
        schema = json.loads(SCHEMA_PATH.read_text())
        self.assertEqual(schema["properties"]["schema_version"]["const"], "mvs.e02.decision_graph.v1")

        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1160")
        self.assertEqual(summary["total_annotated_slices"], 24)
        self.assertGreaterEqual(summary["blind_agreement_rate"], 0.90)
        self.assertGreaterEqual(summary["cohens_kappa"], 0.85)
        self.assertTrue(summary["all_negatives_rejected"])

        agg = summary["variant_raw_dimension_summary"]
        mech = agg["kova_mvs_explicit_mechanical"]
        cow = agg["implicit_cow_or_unchecked_view"]
        self.assertEqual(mech["mean_count_C"], 0.0)
        self.assertGreater(mech["mean_token_annotations_secondary"], cow["mean_token_annotations_secondary"])
        self.assertGreater(cow["mean_count_C"], mech["mean_count_C"])
        self.assertGreater(cow["mean_context_span_level"], mech["mean_context_span_level"])

        kova_contract = MODULE_DIR / "decision_scale_contract.kova"
        self.assertTrue(kova_contract.exists())


if __name__ == "__main__":
    unittest.main()
