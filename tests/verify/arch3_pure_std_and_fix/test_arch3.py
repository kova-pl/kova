"""Exercise production std contracts and migrations with the stage-1 CLI."""

import json
import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()
CORES = {
    "collections/ring_core.kova": {"physical", "advance", "retreat", "pushed", "popped", "remaining"},
    "collections/slot_core.kova": {"successor", "after_insert"},
    "mem/region_core.kova": {"growth", "chunk", "activate", "padding", "advance"},
    "mem/handle_core.kova": {"occupied", "recycle"},
    "sync/queue_core.kova": {"reserve", "release", "oldest", "bucket", "publish"},
    "compress/zip_core.kova": {"fits"},
    "http/hpack/integer_core.kova": {"accumulate", "continuation"},
}


class Arch3Tests(unittest.TestCase):
    def kova(self, *args):
        result = subprocess.run(
            [KOVA, *args], cwd=ROOT, capture_output=True, encoding="utf-8", timeout=240
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def test_production_cores(self):
        for core, functions in CORES.items():
            with self.subTest(core=core):
                source = ROOT / "std" / core
                report = json.loads(self.kova("verify", "--json", source))
                # NO_GOALS and PREMISED also exit successfully.
                self.assertEqual(report["verdict"], "PROVED")
                summary = report["summary"]
                self.assertGreater(summary["goals_total"], 0)
                self.assertEqual(summary["goals_proved"], summary["goals_total"])
                self.assertEqual(summary["skipped_targets"], 0)
                proved = {
                    goal["function"]
                    for goal in report["results"]
                    if goal["kind"] == "ensures"
                    and goal["goal_verdict"] == "proved"
                    and Path(goal["file"]).resolve() == source
                }
                self.assertLessEqual(functions, proved)
