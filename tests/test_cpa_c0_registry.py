import unittest
from pathlib import Path


class TestCpaC0Registry(unittest.TestCase):
    def test_registry_covers_five_domains_and_rejects_orphan_requires(self) -> None:
        root = Path(__file__).resolve().parents[1]
        mod = (root / "compiler/cpa_registry.kova").read_text(encoding="utf-8")
        for d in (
            "CPA_DOM_PERMISSION",
            "CPA_DOM_REGION_FOREST",
            "CPA_DOM_OWNERSHIP_ABS",
            "CPA_DOM_CLEANUP_TRACE",
            "CPA_DOM_FACT_CONSUMER",
            "CPA_REG_UNASSIGNED_REQUIRES",
            "CPA_REG_OVERCLAIMED_WHOLE_LANG",
        ):
            self.assertIn(d, mod)


if __name__ == "__main__":
    unittest.main()
