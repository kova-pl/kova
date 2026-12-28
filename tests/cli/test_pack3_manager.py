"""KOV-2134/2135/2136: permission basis and Manager resource flow."""

from __future__ import annotations

import unittest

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
        self.assertIn("error", (result.stdout + result.stderr).lower())


if __name__ == "__main__":
    unittest.main()
