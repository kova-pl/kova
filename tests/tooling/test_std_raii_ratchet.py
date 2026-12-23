# verify_cmd: python3 -B scripts/audit_std_raii_ratchet.py && python3 -B -m unittest -v tests/tooling/test_std_raii_ratchet.py tests/tooling/test_with_capability_corpus.py && cc -std=c11 -fsyntax-only -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c && git diff --check
"""Tests for the standard-library RAII ratchet."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from audit_std_raii_ratchet import audit  # noqa: E402


class StdRaiiRatchetTests(unittest.TestCase):
    def test_requested_handle_trees_have_no_unallowlisted_manual_destroy(self) -> None:
        findings = audit(Path(__file__).resolve().parents[2])
        self.assertEqual(
            [item for item in findings
             if item.path.startswith(("std/testing/", "std/task/", "std/sync/"))],
            [],
        )

    def test_unique_manual_destroy_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "std" / "testing" / "sample.kova"
            path.parent.mkdir(parents=True)
            path.write_text("@unique\npub struct Sample { handle: i64 }\n"
                            "impl Sample { pub fn destroy(self) -> void {} }\n")
            self.assertEqual(audit(root), [])

    def test_public_non_unique_manual_destroy_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "std" / "testing" / "sample.kova"
            path.parent.mkdir(parents=True)
            path.write_text("pub struct Sample { handle: i64 }\n"
                            "impl Sample { pub fn destroy(self) -> void {} }\n")
            findings = audit(root)
            self.assertEqual([(item.path, item.name) for item in findings],
                             [("std/testing/sample.kova", "Sample")])

    def test_public_non_unique_manual_destroy_with_move_self_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "std" / "testing" / "sample.kova"
            path.parent.mkdir(parents=True)
            path.write_text("pub struct Sample { handle: i64 }\n"
                            "impl Sample { pub fn destroy(move self) -> void {} }\n")
            findings = audit(root)
            self.assertEqual([(item.path, item.name) for item in findings],
                             [("std/testing/sample.kova", "Sample")])


if __name__ == "__main__":
    unittest.main()
