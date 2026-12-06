import unittest
from pathlib import Path

from tools.fv_verify.kovar_verify import cmd_list_goals, cmd_replay


class TestFvF8Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_list_goals_worktree_isolation_and_replay(self) -> None:
        g_a = cmd_list_goals(self.repo_root, "wt-a")
        g_b = cmd_list_goals(self.repo_root, "wt-b")
        self.assertEqual(len(g_a["goals"]), 6)
        self.assertNotEqual(g_a["goals"][0]["goal_id"], g_b["goals"][0]["goal_id"])
        self.assertTrue(all(g["coverage_complete"] for g in g_a["goals"]))

        rep = cmd_replay(self.repo_root, "wt-a")
        self.assertTrue(rep["lean4_replay"]["accepted"])
        self.assertEqual(rep["lean4_replay"]["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
