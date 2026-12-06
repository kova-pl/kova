import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "benchmarks" / "web_e1"))
import run_e1_baseline as e1  # noqa: E402


class TestWebE1Baseline(unittest.TestCase):
    def test_full_30_round_abba_and_real_chromium_baseline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-e1-test-") as tmp:
            report = e1.generate_e1_report(rounds=30, seed=20261206, skip_browser=False)
            out_file = pathlib.Path(tmp) / "report.json"
            out_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

            self.assertEqual(report["abba_paired_trials"]["N"], 30)
            self.assertEqual(report["abba_paired_trials"]["protocol"], "ABBA_randomized_paired")
            self.assertIn("handwritten_vanilla_v8_dom_baseline", report["abba_paired_trials"])
            self.assertNotIn("React", json.dumps(report["abba_paired_trials"]["kova_portable_web_profile"]))

            # Passive SSG session must report null INP, not 0
            self.assertIsNone(report["fixtures"]["f1_article_ssg"]["cwv_inp_when_passive"])
            self.assertEqual(report["fixtures"]["f1_article_ssg"]["initial_js_bytes"]["gzip_bytes"], 0)

            # All 4 fixtures pass initial byte budgets and Native SPA parity
            for slug, fdata in report["fixtures"].items():
                self.assertTrue(fdata["budget_pass"], msg=slug)
                self.assertTrue(report["native_spa_parity"][slug]["parity_ok"], msg=slug)

            # Real headless Chromium executed and verified HTTP 200 + semantic DOM
            self.assertTrue(report["chromium_smoke"]["executed"])
            self.assertEqual(len(report["chromium_smoke"]["fixtures"]), 4)
            self.assertGreaterEqual(len(report["provenance"]["uncovered_devices"]), 2)


if __name__ == "__main__":
    unittest.main()
