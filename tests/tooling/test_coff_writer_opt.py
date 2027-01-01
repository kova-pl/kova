"""Check C08-COFF heapsort tie-break and O(S+D) COMDAT leader indexing."""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
COFF_WRITER = ROOT / "compiler/opt/coff_x86_64_writer.kova"


class CoffWriterOpt(unittest.TestCase):
    def test_unwind_sort_uses_deterministic_heapsort(self):
        source = COFF_WRITER.read_text()
        comp = source.split("fn coff_indexed_unwind_less(", 1)[1].split("\n}", 1)[0]
        self.assertIn("a.begin_offset != b.begin_offset", comp)
        self.assertIn("a.end_offset != b.end_offset", comp)
        self.assertIn("return a.orig_idx < b.orig_idx", comp)

        fn_body = source.split("fn coff_sort_unwind_records(", 1)[1].split("\n}", 1)[0]
        self.assertIn("indexed.sort_by(coff_indexed_unwind_less)", fn_body)
        self.assertIn("orig_idx: i", fn_body)
        # No nested O(N^2) swap loop inside coff_sort_unwind_records.
        self.assertEqual(len(re.findall(r"\bwhile\b", fn_body)), 2)

    def test_comdat_leader_uses_single_pass_index(self):
        source = COFF_WRITER.read_text()
        block = source.split("// 1. Validate definitions and index", 1)[1].split(
            "// 2. Static section symbols", 1
        )[0]
        self.assertIn("let first_zero_def = DomainMap[String, i64].new()", block)
        self.assertIn("if !first_zero_def.contains(mapped_sec)", block)
        self.assertIn("let Some(di) = first_zero_def.get(sec.name) else", block)
        self.assertIn("return Err(ElfError.InvalidSymbol)", block)
        # Two sibling O(D) and O(S) loops only; no nested definition scan inside section loop.
        loops = re.findall(r"^(\s*)while\b", block, re.M)
        self.assertEqual(len(loops), 2)
        self.assertEqual(loops[0], loops[1])


if __name__ == "__main__":
    unittest.main()
