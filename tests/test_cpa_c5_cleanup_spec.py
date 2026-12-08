import unittest
from pathlib import Path


class TestCpaC5CleanupSpec(unittest.TestCase):
    def test_dynamic_cleanup_spec_distinguishes_attempt_and_success(self) -> None:
        root = Path(__file__).resolve().parents[1]
        mod = (root / "compiler/cpa_cleanup_spec.keel").read_text(encoding="utf-8")
        for tok in (
            "activation_epoch",
            "CPA_CLEANUP_KIND_ERRDEFER",
            "CPA_BODY_OUTCOME_DIVERGED",
            "counts_as_released",
            "terminates_unwind_early",
        ):
            self.assertIn(tok, mod)


if __name__ == "__main__":
    unittest.main()
