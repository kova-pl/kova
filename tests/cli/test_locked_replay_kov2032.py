"""R22 consumer contract and negative controls for locked replay."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import locked_replay_kov2032 as replay


class LockedReplay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_query_requires_matching_package_identity(self):
        good = {"defining_package": "identity", "defining_package_id": "id"}
        self.assertTrue(replay.matching_identity(good, good, "identity"))
        for value in (None, "", "  ", 1, False):
            bad = dict(good, defining_package_id=value)
            self.assertFalse(replay.matching_identity(bad, bad, "identity"))
        missing = {"defining_package": "identity"}
        self.assertFalse(replay.matching_identity(missing, missing, "identity"))
        for bad in (missing, dict(good, defining_package_id="other"), dict(good, defining_package="other")):
            self.assertFalse(replay.matching_identity(good, bad, "identity"))
            self.assertFalse(replay.matching_identity(bad, good, "identity"))
        self.assertFalse(replay.matching_identity(good, good, "other"))

    def test_network_requires_effective_sandbox(self):
        with patch.object(replay, "SANDBOX", []):
            self.assertEqual(replay.network_isolation(), "unimplemented")
        connected = subprocess.CompletedProcess([], 0, "connected", "")
        with patch.object(replay, "SANDBOX", ["ineffective"]), patch.object(
                subprocess, "run", return_value=connected):
            with self.assertRaisesRegex(AssertionError, "expected denied"):
                replay.network_isolation()

    def test_materialized_handoff(self):
        base = self.root / "handoff"
        result = subprocess.run([sys.executable, "-B", replay.__file__, "--output", base],
                                text=True, capture_output=True, timeout=120)
        data = json.loads(result.stdout)
        self.assertEqual(data, json.loads((base / "outcomes.json").read_text()))
        self.assertEqual(data["schema"], "kova.locked-replay.v1")
        cases = {r["case"]: r for r in data["cases"]}
        self.assertEqual(result.returncode, 0, [r.get("error") for r in cases.values()])
        self.assertEqual(len(cases), 6)
        for name, offline_ok, update_ok in (
            ("missing_transitive", False, True), ("source_swap", False, True),
            ("withdrawal", True, False), ("legacy", True, True),
            ("corrupt", False, False), ("capability", False, True),
        ):
            with self.subTest(name=name):
                row = cases[name]
                self.assertEqual(row["network_isolation"], "verified" if replay.SANDBOX else "unimplemented")
                steps = row["steps"]
                self.assertEqual(steps["offline"]["exit"] == 0, offline_ok)
                self.assertEqual(steps["update"]["exit"] == 0, update_ok)
                self.assertEqual("locked_check" in steps, offline_ok)
                build = steps["locked_build"]
                self.assertEqual(build["argv"], ["build", "main.kova", "-o", "consumer.exe"])
                self.assertEqual(build["exit"] == 0, offline_ok)
                self.assertEqual(build.get("diagnostic"), steps["offline"].get("diagnostic"))
                self.assertTrue(build["lock_unchanged"])
                self.assertFalse(build["git"])
                self.assertEqual((base / name / "after/consumer.exe").is_file(), offline_ok)
                self.assertFalse(any(step["checker_executed"] for step in steps.values()))
                for side in ("old", "new"):
                    provenance = row["provenance"][side]
                    self.assertEqual(provenance["update_authorized"], "unknown")
                    self.assertEqual(provenance["frozen_provenance"], "unknown")
                if name == "legacy":
                    preview = row["migration_preview"]
                    self.assertEqual(preview, json.loads((base / name / "migration-preview.json").read_text()))
                    self.assertEqual((preview["from"], preview["to"]), ("literal-v1", "canonical-json"))
                    self.assertIn("-/* legacy lock */ .{", preview["diff"])
                    self.assertIn("+{", preview["diff"])
                    self.assertTrue(steps["offline"]["lock_unchanged"])
                    self.assertFalse(steps["update"]["lock_unchanged"])
                    continue
                app = base / name / "app"
                lock = app / "kova.lock"
                pins = json.loads(lock.read_bytes())["packages"]
                pin, = [p for p in pins if p["name"] == "identity"]
                self.assertEqual(row["checker"]["pin"], pin)
                entry = app / ".kova-cache" / f"identity@{pin['rev']}" / row["checker"]["entry"]
                self.assertEqual(entry.is_file(), name != "missing_transitive")
                if name == "source_swap":
                    self.assertEqual(row["query_package_id"], "pass")
                    self.assertNotEqual(pin["url"], row["updated_pin"]["url"])
                    self.assertEqual(pin["hash"], row["updated_pin"]["hash"])
                if name == "withdrawal":
                    self.assertEqual(row["revocation_policy"], "unimplemented")
                    self.assertFalse((base / name / "origin").exists())

    def test_side_effects_fail_even_on_successful_offline_exit(self):
        original = subprocess.run

        def inject(cmd, **kwargs):
            if cmd[-2:] == ["fetch", "--offline"]:
                lock = kwargs["cwd"] / "kova.lock"
                if effect == "lock mutated":
                    lock.replace(lock.with_suffix(".old"))
                    lock.write_bytes(lock.with_suffix(".old").read_bytes())
                else:
                    Path(kwargs["env"][variable]).write_text("unexpected")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return original(cmd, **kwargs)

        for effect, variable in (("lock mutated", None), ("unexpected Git", "GIT_TRACE2_EVENT"),
                                 ("implicit checker", "R22_RECEIPT")):
            with self.subTest(effect=effect), patch.object(subprocess, "run", inject):
                with self.assertRaisesRegex(AssertionError, effect):
                    replay.replay(self.root / effect, {"case": "legacy", "steps": {}})


if __name__ == "__main__":
    unittest.main()
