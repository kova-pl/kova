import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

from scripts.discover_nightly_targets import matrix

NOW = 1800000000
SHA = "a" * 40
STAMP = "202612091435"


def branch(name, seconds):
    return {"name": name, "sha": SHA, "committer_date": datetime.fromtimestamp(
        NOW - seconds, timezone.utc).isoformat()}


class DiscoveryTests(unittest.TestCase):
    def test_reserved_version_and_duplicate_tags(self):
        with self.assertRaisesRegex(ValueError, "reserved for main"):
            matrix([branch("dev/0.0.0", 0)], SHA, NOW, "v0.0.0", STAMP, NOW, 24)
        with self.assertRaisesRegex(ValueError, "reserved for main"):
            self.targets(target="dev/0.0.0")
        with self.assertRaisesRegex(ValueError, "duplicate nightly tag"):
            matrix([branch("dev/0.4.7", 0)], SHA, NOW, "v0.4.7", STAMP, NOW, 24)

    def targets(self, **kwargs):
        return matrix([branch("dev/0.4.7", 7200), branch("dev/0.4.6", 108000),
                       branch("dev/0.4.8", 86340), branch("dev/foo", 0),
                       branch("feature/dev/0.4.7", 0), branch("dev/0.4", 0)],
                      SHA, NOW, "v0.0.0", STAMP, NOW, 24, **kwargs)

    def test_active_targets_and_tags(self):
        main, dev, edge = self.targets()
        self.assertEqual((main["branch"], main["rolling_tag"], main["dated_tag"], main["semver_tag"]),
                         ("main", "nightly", "nightly-" + STAMP, "v0.0.0-nightly." + STAMP))
        self.assertEqual((dev["branch"], dev["version"], dev["dated_tag"], dev["rolling_tag"], dev["artifact_prefix"]),
                         ("dev/0.4.7", "v0.4.7-nightly." + STAMP, "nightly-dev-0.4.7-" + STAMP,
                          "nightly-dev-0.4.7", "dev-0.4.7"))
        self.assertEqual(edge["branch"], "dev/0.4.8")

    def test_disable_and_target(self):
        self.assertEqual([x["branch"] for x in self.targets(include=False)], ["main"])
        self.assertEqual([x["branch"] for x in self.targets(target="dev/0.4.7")], ["dev/0.4.7"])
        inactive = self.targets(include=False, target="dev/0.4.6")
        self.assertEqual([(x["branch"], x["semver_tag"], x["dated_tag"], x["rolling_tag"]) for x in inactive],
                         [("dev/0.4.6", "v0.4.6-nightly." + STAMP,
                           "nightly-dev-0.4.6-" + STAMP, "nightly-dev-0.4.6")])
        self.assertEqual([x["branch"] for x in self.targets(include=False, target="main")], ["main"])
        self.assertEqual([x["branch"] for x in self.targets(include=True, target="main")],
                         ["main", "dev/0.4.7", "dev/0.4.8"])
        with self.assertRaisesRegex(ValueError, "target branch is missing"):
            self.targets(include=False, target="dev/9.9.9")

    def test_window_boundaries(self):
        values = [branch("dev/1.0.0", 86400), branch("dev/1.0.1", 86401),
                  branch("dev/1.0.2", -300), branch("dev/1.0.3", -301)]
        result = matrix(values, SHA, NOW, "v0.0.0", STAMP, NOW, 24)
        self.assertEqual([x["branch"] for x in result], ["main", "dev/1.0.0", "dev/1.0.2"])

    def test_invalid_date_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "branches.json"
            path.write_text(json.dumps([]))
            result = subprocess.run(["python3", "scripts/discover_nightly_targets.py", "--branches-json", str(path),
                                     "--main-sha", SHA, "--main-epoch", str(NOW), "--date-stamp", "20260230"],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not a valid", result.stderr)
