#!/usr/bin/env python3
from __future__ import annotations
import json, pathlib, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

class TestExpR9EffectsArchContracts(unittest.TestCase):
    def test_psc01_audit_psc03_tiers_kov308_and_rfc0022(self) -> None:
        keel_src = (ROOT / "stage1/effects_arch_contracts.keel").read_text(encoding="utf-8")
        self.assertNotIn("++", keel_src)
        for code in ["E0985", "E0986", "E0987", "E0988"]:
            self.assertIn(code, keel_src)
        audit = json.loads((ROOT / "contracts/effects-arch-audit/psc01-capability-audit.kov1246.v1.json").read_text(encoding="utf-8"))
        self.assertEqual(len(audit["capabilities"]), 12)
        self.assertEqual(audit["cpp_loc_verified"], 1718)

if __name__ == "__main__":
    unittest.main()
