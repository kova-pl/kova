import unittest
from pathlib import Path

from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestCpaC3OwnershipDomain(unittest.TestCase):
    def test_lean4_transfer_join_allow_soundness(self) -> None:
        root = Path(__file__).resolve().parents[1]
        lean_file = root / "tools/fv_verify/lean4/KovarCpaOwnership.lean"
        theorems = [
            "KovarCpaOwnership.cpa_c3_transfer_sound",
            "KovarCpaOwnership.cpa_c3_join_sound",
            "KovarCpaOwnership.cpa_c3_allow_use_sound",
            "KovarCpaOwnership.cpa_c3_may_live_moved_rejected",
        ]
        res = replay_lean4_file(lean_file, theorems)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
