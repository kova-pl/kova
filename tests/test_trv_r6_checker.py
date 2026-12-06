import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict
from research.trv_formal_verif.r6_checker.attack_suite import _baseline_valid_candidate, run_attack_suite
from research.trv_formal_verif.r6_checker.proof_checker import (
    IndependentProofChecker,
    ProofReceiptCAS,
)


class TestTrvR6Checker(unittest.TestCase):
    def test_valid_candidate_accepted_and_atomically_cached(self) -> None:
        checker = IndependentProofChecker()
        frozen, valid = _baseline_valid_candidate()
        dec = checker.verify(valid, frozen)
        self.assertTrue(dec.accepted)
        self.assertEqual(dec.effective_level, VerificationLevel.SMT_VERDICT)
        self.assertIsNotNone(dec.receipt_digest)

        with tempfile.TemporaryDirectory() as tmp:
            cas = ProofReceiptCAS(Path(tmp))
            self.assertTrue(cas.publish(valid, dec))
            hit, entry, status = cas.lookup(valid)
            self.assertTrue(hit)
            self.assertEqual(status, "cache_hit")
            assert entry is not None
            self.assertEqual(entry["receipt_digest"], dec.receipt_digest)

    def test_unknown_or_failed_never_cached(self) -> None:
        checker = IndependentProofChecker()
        frozen, valid = _baseline_valid_candidate()
        unk = replace(valid, claimed_verdict=Verdict.UNKNOWN)
        dec = checker.verify(unk, frozen)
        cas = ProofReceiptCAS()
        self.assertFalse(cas.publish(unk, dec))
        hit, _, _ = cas.lookup(unk)
        self.assertFalse(hit)

    def test_all_10_attack_vectors_rejected_with_zero_false_acceptances(self) -> None:
        report = run_attack_suite()
        self.assertEqual(report["total_attacks"], 10)
        self.assertEqual(report["false_acceptances"], 0)
        self.assertTrue(report["all_rejected"])


if __name__ == "__main__":
    unittest.main()
