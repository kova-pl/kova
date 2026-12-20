import unittest
from pathlib import Path


class TestFvF4FrameInvariants(unittest.TestCase):
    def test_pure_kovar_module_and_negative_cases(self) -> None:
        root = Path(__file__).resolve().parents[1]
        test_mod = (root / "tests/stage1_conformance/fv_f4_frame_invariants_test.kova").read_text(encoding="utf-8")
        self.assertIn("import fv_frame_invariants", test_mod)
        for tok in (
            "FV_OLD_HEAP_FIELD_AT_ENTRY",
            "FV_FRAME_OK",
            "FV_FRAME_ERROR_EXIT_LEAK",
            "FV_FRAME_INVALID_OLD_DEREF",
            "fv_obj_open_for_mutation",
            "FV_INV_MIGRATE_VALIDATE_NOT_STATIC",
        ):
            self.assertIn(tok, test_mod)
        self.assertIn("mutation invalidates runtime validate() fact", test_mod)


if __name__ == "__main__":
    unittest.main()
