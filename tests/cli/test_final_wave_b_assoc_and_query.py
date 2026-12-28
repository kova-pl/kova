"""Final Wave B acceptance for associated-type normalization and query provenance."""

from __future__ import annotations

import unittest

from _final_wave_b_harness import (
    FinalWaveBTestCase,
    clean_env,
    parse_json_stdout,
    run_kova,
)


class TestKov1993AssocTypeNormalization(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-assoc-")

    def test_unique_projection_normalization_self_and_generic(self) -> None:
        self.skipTest("skeleton: awaiting associated-type acceptance fixture")

    def test_ambiguous_projection_rejected_with_e0725(self) -> None:
        self.skipTest("skeleton: awaiting ambiguity diagnostic fixture")

    def test_local_bidirectional_inference_from_assoc_projection(self) -> None:
        self.skipTest("skeleton: awaiting bidirectional inference fixture")


class TestKov2031QueryProvenanceAndBoundedCheck(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-query-")

    def test_query_json_exposes_declared_vs_derived_vs_inherited_provenance(self) -> None:
        self.skipTest("skeleton: awaiting query provenance fixture")

    def test_inspect_api_surface_json_exposes_bounded_check_and_provenance(self) -> None:
        self.skipTest("skeleton: awaiting api-surface fixture")


if __name__ == "__main__":
    unittest.main()
