"""Final Wave B acceptance for layered cache invalidation and locked replay."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import FinalWaveBTestCase


class TestKov2026RealDepLayeredCacheInvalidation(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-cache-")

    def test_layered_cache_matrix_body_vs_sig_vs_transitive(self) -> None:
        self.skipTest("skeleton: awaiting layered cache matrix")


class TestKov2032LockedBuildAndCapabilityDiff(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-lock-")

    def test_locked_frozen_offline_build_succeeds_and_tamper_fails(self) -> None:
        self.skipTest("skeleton: awaiting locked build fixture")

    def test_capability_diff_reverification(self) -> None:
        self.skipTest("skeleton: awaiting capability diff fixture")


if __name__ == "__main__":
    unittest.main()
