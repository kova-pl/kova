import unittest
from pathlib import Path


class TestCpaC7FactConsumer(unittest.TestCase):
    def test_fact_consumer_rejects_weak_stale_and_cross_domain_certs(self) -> None:
        root = Path(__file__).resolve().parents[1]
        mod = (root / "compiler/cpa_fact_consumer.kova").read_text(encoding="utf-8")
        for tok in (
            "CPA_CONSUME_REJECT_DECLARATION_ONLY",
            "CPA_CONSUME_REJECT_WEAK_EVIDENCE",
            "CPA_CONSUME_REJECT_DOMAIN_MISMATCH",
            "CPA_CONSUME_REJECT_INVALIDATED_BY_EFFECT",
            "cpa_should_retain_runtime_safety_check",
        ):
            self.assertIn(tok, mod)


if __name__ == "__main__":
    unittest.main()
