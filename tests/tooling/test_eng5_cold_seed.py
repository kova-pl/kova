import ast
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_escalation as ci


class ColdSeedTest(unittest.TestCase):
    def test_all_050_adapter_paths_escalate(self):
        # Read the staging rules without running them or maintaining a second
        # copy of the path list. The older portable-seed mode is independent.
        tree = ast.parse((ROOT / "cmake/prepare_stage0_std.py").read_text())
        paths = set()
        for node in tree.body:
            if isinstance(node, ast.Assign):
                if not any(isinstance(t, ast.Name) and t.id.startswith("SEED_KEY_ADAPTER_")
                           for t in node.targets):
                    continue
            elif not (isinstance(node, ast.FunctionDef) and node.name in {
                "apply_seed_manifest_default", "apply_seed_key_adapters",
                "rewrite_seed_0_5_0_equality", "stage_seed_distribution",
            }):
                continue
            paths.update(n.value for n in ast.walk(node) if isinstance(n, ast.Constant)
                         and isinstance(n.value, str) and n.value.endswith(".kova"))
        self.assertIn("std/sys/workspace/workspace.kova", paths)
        for path in sorted(paths):
            with self.subTest(path=path):
                self.assertEqual(ci.cold_seed_paths([path]), [path])
                self.assertEqual(ci.match_paths([path]), [path])
                self.assertFalse(ci.merge_group_skips_macos([path], True))


if __name__ == "__main__":
    unittest.main()
