"""KOV-2134/2135/2136: permission basis and Manager resource flow."""

from __future__ import annotations

import unittest

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pack3_harness import Pack3TestCase


SOURCE = """\
pub struct Manager { scope: i64 }
pub fn access(manager: Manager) -> i64 { return manager.scope }
"""


class PermissionBasisTests(Pack3TestCase):
    def test_permission_basis_is_agent_readable(self):
        path = self.harness.write("main.kova", SOURCE)
        report = self.harness.run_json(["inspect-permissions", path, "--json"], check=False)
        self.assertIn("fn_sym", report)
        self.assertIn("direct_perms", report)
        self.assertIn("manager_origins", report)
        self.assertIn("transitive_callees", report)

    def test_missing_target_is_structured_error(self):
        result = self.harness.run(
            ["inspect-permissions", "missing.kova", "--json"], check=False
        )
        self.assertNotEqual(result.returncode, 0)
        report = self.harness.run_json(
            ["inspect-permissions", "missing.kova", "--json"], check=False
        )
        self.assertTrue(report.get("error"))

    def test_manager_transfer_keeps_permission_basis(self):
        path = self.harness.write("main.kova", """\
struct Manager { scope: i64 }
fn handoff(manager: Manager) -> i64 { return manager.scope }
fn main() -> i64 {
    let manager = Manager { scope: 9 }
    return handoff(manager)
}
""")
        report = self.harness.run_json(["inspect-permissions", path, "--json"])
        self.assertIn("fn_sym", report)
        self.assertIn("transitive_callees", report)


if __name__ == "__main__":
    unittest.main()
