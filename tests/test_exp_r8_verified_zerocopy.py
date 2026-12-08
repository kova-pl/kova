#!/usr/bin/env python3
from __future__ import annotations
import pathlib, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

class TestExpR8VerifiedZeroCopy(unittest.TestCase):
    def test_zerocopy_facts_in_flight_op_anchor_and_external_capsule(self) -> None:
        zc_src = (ROOT / "stage1/zerocopy_boundary_facts.keel").read_text(encoding="utf-8")
        cap_src = (ROOT / "std/bytes/external_capsule.keel").read_text(encoding="utf-8")
        rt_io_src = (ROOT / "rt/io/in_flight_op.keel").read_text(encoding="utf-8")
        self.assertNotIn("++", zc_src)
        self.assertNotIn("++", cap_src)
        self.assertIn("E0980", zc_src)
        self.assertIn("E0981", zc_src)
        self.assertIn("OrphanedCanceling", rt_io_src)
        self.assertIn("release_once", cap_src)

if __name__ == "__main__":
    unittest.main()
