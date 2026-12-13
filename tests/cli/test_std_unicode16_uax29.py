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
conformance.KOVA = os.environ.get("KOVA_BIN", str(ROOT / "build/kova"))


def text_encoder(name, length):
    return f'''fn {name}(codes: [{length}]i64, offset: i64, count: i64) -> String {{
    let mut text = ""
    let mut index = 0
    while index < count {{
        text = text + (encode_scalar_utf8(codes[offset + index]) ?? "")
        index += 1
    }}
    return text
}}
'''


conformance.text_encoder = text_encoder


class Unicode16Conformance(unittest.TestCase):
    def run_fixture(self, source, label):
        with tempfile.TemporaryDirectory(prefix="kova-unicode16-") as directory:
            temporary = Path(directory)
            fixture = temporary / "fixture.kova"
            source = source.replace("import std.internal.rt", "import std.unicode.text.{encode_scalar_utf8}")
            fixture.write_text(source, encoding="utf-8")
            conformance.run_keel(fixture, temporary, label)

    def test_grapheme_break_vectors(self):
        cases = conformance.parse_grapheme_vectors()
        self.assertEqual(len(cases), 1093)
        self.run_fixture(conformance.grapheme_fixture(cases), "grapheme vectors")

    def test_nfd_normalization_vectors(self):
        lines = conformance.NORMALIZATION_TEST.read_text(encoding="utf-8").splitlines()
        self.assertIn("NormalizationTest-16.0.0.txt", lines[0])
        assertions = set()
        for raw in lines:
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("@"):
                continue
            columns = [tuple(int(c, 16) for c in field.split())
                       for field in line.split(";")[:5]]
            c1, c2, c3, c4, c5 = columns
            assertions.update(((c1, c3), (c2, c3), (c3, c3),
                               (c4, c5), (c5, c5)))
        self.assertGreater(len(assertions), 30000)
        assertions = sorted(assertions)
        for start in range(0, len(assertions), 1000):
            source = conformance.normalization_fixture(assertions[start:start + 1000])
            source = source.replace("{nfc, default_nfc_limits}", "{nfd, default_nfc_limits}")
            source = source.replace("nfc(text, limits)", "nfd(text, limits)")
            self.run_fixture(source, f"NFD vectors {start}")


if __name__ == "__main__":
    unittest.main()
