"""PR-I3 end-to-end coverage for RTS affected execution and shadow gating."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


@unittest.skipUnless(KOVA.is_file(), "set KOVA_BIN or build build/kova to run CLI coverage")
class Rfc05RtsActivationTests(unittest.TestCase):
    def run_kova(self, root: Path, *args: str, status: int = 0) -> dict:
        cache = root / "cache"
        env = dict(os.environ, KOVA_CACHE_DIR=str(cache), KOVA_GLOBAL_CACHE_DIR=str(cache))
        result = subprocess.run(
            [str(KOVA), *args],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return json.loads(result.stdout.splitlines()[-1])

    def write_source(self, root: Path, helper: str = "return 1", io: bool = False) -> None:
        io_prefix = "@io\n" if io else ""
        (root / "main.kova").write_text(
            "package main\n\n"
            f"{io_prefix}fn helper() -> i64 {{ {helper} }}\n"
            "@test\n"
            "fn test_activation() -> void {\n"
            '    assert_msg(helper() == 1, "helper mismatch")\n'
            "}\n",
            encoding="utf-8",
        )

    def test_cached_package_without_rts_sidecar(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-rts-warm-") as directory:
            root = Path(directory)
            self.write_source(root)
            source = root / "main.kova"
            cache = root / "cache"
            self.run_kova(root, "test", source, "--json")
            self.assertTrue(list(cache.rglob("*.bpir")))
            self.assertFalse(list(cache.rglob("pkg-nodes/*.hex")))

            verify = self.run_kova(root, "test", source, "--affected", "--verify-rts", "--json")
            self.assertEqual(verify["total_tests"], 1)
            self.assertEqual(verify["false_negatives"], 0)
            self.assertTrue(verify["gate_passed"])
            self.assertTrue(list(cache.rglob("pkg-nodes/*.hex")))

            report = self.run_kova(root, "test", source, "--affected", "--dry-run", "--json")
            self.assertEqual(report["predicted_skip_count"], 1)

    def test_warm_shadow_gate_recovers_only_entry_sidecar(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-rts-deps-") as directory:
            root = Path(directory)
            source = ROOT / "tests/conformance/rts_tia_shadow_gate_test.kova"
            cache = root / "cache"
            self.run_kova(root, "test", source, "--json")
            self.assertGreater(len(list(cache.rglob("*.bpir"))), 1)
            self.assertFalse(list(cache.rglob("pkg-nodes/*.hex")))

            verify = self.run_kova(root, "test", source, "--affected", "--verify-rts", "--json")
            self.assertEqual(verify["total_tests"], 6)
            self.assertEqual(verify["false_negatives"], 0)
            self.assertTrue(verify["gate_passed"])
            self.assertEqual(len(list(cache.rglob("pkg-nodes/*.hex"))), 1)

    def test_untouched_pure_test_hits_cas_and_skips(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-rts-pure-") as directory:
            root = Path(directory)
            self.write_source(root)
            self.run_kova(root, "test", root / "main.kova", "--affected", "--json")
            report = self.run_kova(root, "test", root / "main.kova", "--affected", "--dry-run", "--json")
            self.assertEqual(report["selected_run_count"], 0)
            self.assertEqual(report["predicted_skip_count"], 1)

    def test_transitive_helper_edit_forces_a_run_and_shadow_gate_passes(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-rts-transitive-") as directory:
            root = Path(directory)
            self.write_source(root)
            self.run_kova(root, "test", root / "main.kova", "--affected", "--json")
            self.write_source(root, "return 2")
            affected = self.run_kova(root, "test", root / "main.kova", "--affected", "--dry-run", "--json")
            self.assertEqual(affected["selected_run_count"], 1)
            self.assertEqual(affected["predicted_skip_count"], 0)

            self.write_source(root)
            self.run_kova(root, "test", root / "main.kova", "--affected", "--json")
            verify = self.run_kova(root, "test", root / "main.kova", "--verify-rts", "--json")
            self.assertEqual(verify["false_negatives"], 0)
            self.assertTrue(verify["gate_passed"])
            self.assertEqual(verify["change_groups_verified"], 1)

    def test_io_taint_is_forced_to_run_after_a_pass(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-rts-io-") as directory:
            root = Path(directory)
            self.write_source(root, io=True)
            self.run_kova(root, "test", root / "main.kova", "--affected", "--json")
            report = self.run_kova(root, "test", root / "main.kova", "--affected", "--dry-run", "--json")
            self.assertEqual(report["predicted_skip_count"], 0)
            self.assertEqual(report["uncacheable_forced_count"], 1)

    def test_verify_shadow_gate_fails_when_cumulative_false_negative_is_present(self):
        with tempfile.TemporaryDirectory(prefix="kova-rfc05-rts-gate-") as directory:
            root = Path(directory)
            self.write_source(root)
            self.run_kova(root, "test", root / "main.kova", "--verify-rts", "--json")
            counter_files = list((root / "cache").rglob("shadow-counters.v1"))
            self.assertTrue(counter_files)
            counter_files[0].write_text("0\n1\n1\n", encoding="utf-8")
            report = self.run_kova(
                root,
                "test",
                root / "main.kova",
                "--verify-rts",
                "--dry-run",
                "--json",
                status=1,
            )
            self.assertGreater(report["false_negatives"], 0)
            self.assertEqual(counter_files[0].read_text(encoding="utf-8"), "0\n1\n1\n")
            self.assertFalse(report["gate_passed"])


if __name__ == "__main__":
    unittest.main()
