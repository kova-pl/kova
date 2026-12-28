"""Unicode 16 text conformance checks against the pinned UCD fixtures."""

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "unicode16_conformance", ROOT / "tests/dwu/039/run_tests.py"
)
conformance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(conformance)
conformance.KOVA = os.environ.get("KOVA_BIN", os.environ.get("KOVA", str(ROOT / "build/kova")))


class Unicode16Conformance(unittest.TestCase):
    def test_grapheme_break_vectors(self):
        with tempfile.TemporaryDirectory(prefix="kova-grapheme16-") as directory:
            rows = conformance.test_graphemes(Path(directory))
        self.assertEqual(rows, 1093)
        print(f"Unicode 16.0.0 GraphemeBreakTest: {rows}/1093 vectors, 0 failed, 0 skipped", flush=True)

    def assert_normalization(self, form):
        with tempfile.TemporaryDirectory(prefix=f"kova-{form.lower()}16-") as directory:
            rows, checks = conformance.test_normalization(Path(directory), form)
        self.assertEqual((rows, checks), (19965, 37505))
        print(f"Unicode 16.0.0 NormalizationTest {form}: {rows}/19965 rows, "
              f"{checks} unique checks, 0 failed, 0 skipped", flush=True)

    def test_nfc_normalization_vectors(self):
        self.assert_normalization("NFC")

    def test_nfd_normalization_vectors(self):
        self.assert_normalization("NFD")


if __name__ == "__main__":
    unittest.main()
