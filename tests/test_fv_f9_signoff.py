import json
import subprocess
import unittest
from pathlib import Path

from tools.fv_verify.corpus_24x24 import build_24x24_corpus
from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestFvF9Signoff(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_24x24_corpus_zero_leakage_and_all_5_negative_classes(self) -> None:
        data = build_24x24_corpus()
        self.assertEqual(data["counts"]["positive"], 24)
        self.assertEqual(data["counts"]["negative"], 24)
        self.assertEqual(data["counts"]["family_leakage_count"], 0)
        cats = {c["negative_category"] for c in data["negatives"]}
        self.assertEqual(
            cats,
            {
                "impl_bug_in_contract",
                "caller_or_ctor_boundary",
                "semantic_translation_bug",
                "evidence_acceptance_attack",
                "scope_misreport",
            },
        )
        saved = self.repo_root / "tools/fv_verify/corpus_24x24.json"
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["counts"]["total"], 48)

    def test_zero_cpp_files_added_on_pure_kovar_fv_lane(self) -> None:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "lane/fv-v04x-pure-kovar...HEAD"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            check=True,
        )
        changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        cpp_files = [f for f in changed if f.endswith((".c", ".cc", ".cpp", ".cxx", ".h", ".hpp"))]
        self.assertEqual(cpp_files, [], f"De-C++ violation: C/C++ files modified/added: {cpp_files}")

    def test_lean4_kernel_checked_signoff(self) -> None:
        lean_file = self.repo_root / "tools/fv_verify/lean4/KovarVerif.lean"
        res = replay_lean4_file(
            lean_file,
            [
                "KovarVerif.hir_ref_subtype_exact",
                "KovarVerif.no_privilege_escalation_to_mut",
                "KovarVerif.hir_adapt_ref_owned_stays_none",
                "KovarVerif.push_island_preserves_valid_forest",
                "KovarVerif.ownership_join_sound",
                "KovarVerif.core_if_wp_sound",
                "KovarVerif.core_assign_wp_sound",
            ],
        )
        self.assertTrue(res["accepted"])
        self.assertEqual(res["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
