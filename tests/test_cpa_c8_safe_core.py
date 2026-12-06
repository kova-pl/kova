import unittest
from pathlib import Path

from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestCpaC8SafeCore(unittest.TestCase):
    def test_lean4_safe_core_progress_and_counterexamples(self) -> None:
        root = Path(__file__).resolve().parents[1]
        lean_file = root / "tools/fv_verify/lean4/KovarCpaSafeCore.lean"
        theorems = [
            "KovarCpaSafeCore.cpa_c8_well_typed_progress_never_illegal_stuck",
            "KovarCpaSafeCore.cpa_c8_double_move_without_typing_is_stuck",
            "KovarCpaSafeCore.cpa_c8_popped_region_blocks_deref",
            "KovarCpaSafeCore.cpa_c8_ro_write_without_perm_is_stuck",
        ]
        res = replay_lean4_file(lean_file, theorems)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
