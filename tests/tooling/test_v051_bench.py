"""Budget and sample accounting checks, independent of local host speed."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from bench_v051 import compare, p95, review, summary


def stats(wall=10.0, peak=100, tail=100):
    return dict(median_ms=wall, median_peak_mib=peak, p95_ms=tail)


class BudgetTests(unittest.TestCase):
    def test_nearest_rank_has_sample_floor(self):
        self.assertIsNone(p95(range(29)))
        self.assertEqual(p95(range(1, 31)), 29)
        self.assertEqual(p95(range(100, 0, -1)), 95)

    def test_short_private_uses_absolute_threshold(self):
        self.assertEqual(compare("debug.private", stats(), stats(11)), [])
        self.assertEqual(compare("debug.private", stats(), stats(11.01)), ["private_edit"])
        self.assertEqual(compare("release.private", stats(30), stats(31.51)), ["private_edit"])

    def test_cold_peak_tail_and_warm(self):
        self.assertEqual(compare("check.cold", stats(), stats(11.01, 111, 116)),
                         ["cold_build", "peak_rss", "p95"])
        self.assertEqual(compare("debug.warm", stats(), stats(12, 110, 115)), [])

    def test_lsp_counts_all_edits(self):
        observed = summary([dict(edits_ms=list(range(1, 31)), peak_rss_mib=9)] * 10)
        self.assertEqual(observed["samples"], 300)
        self.assertEqual(observed["p95_ms"], 29)
        self.assertEqual(observed["median_ms"], 15.5)

    def test_missing_phase_is_not_reported_as_zero(self):
        observed = summary([dict(wall_ms=12, peak_rss_mib=9, timings={"a": 2, "b": 2}),
                            dict(wall_ms=14, peak_rss_mib=10, timings={"a": 4})])
        self.assertEqual(observed["phase_medians"], {"a": 3})
        self.assertIsNone(observed["p95_ms"])

    def test_mismatched_sources(self):
        with self.assertRaisesRegex(ValueError, "different inputs"):
            review([{k: {"cold": {"source_hash": k}} for k in ("baseline", "candidate")}])


if __name__ == "__main__":
    unittest.main()
