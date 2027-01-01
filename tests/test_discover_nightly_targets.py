import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

from scripts.discover_nightly_targets import discover_remote, matrix
from unittest.mock import patch

NOW = 1800000000
SHA = "a" * 40
STAMP = "202612091435"


def branch(name, seconds):
    date = datetime.fromtimestamp(NOW - seconds, timezone.utc).isoformat()
    return {"name": name, "sha": SHA, "committer_date": date, "recent_committer_date": date}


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
        self.assertEqual([x["branch"] for x in result], ["main", "dev/1.0.0"])

    def test_recent_ancestor_qualifies_with_old_tip(self):
        item = branch("dev/1.0.0", 90000)
        item["recent_committer_date"] = branch("dev/1.0.0", 10)["committer_date"]
        result = matrix([item], SHA, NOW, "v0.0.0", STAMP, NOW, 24)
        self.assertEqual(result[1]["source_date_epoch"], str(NOW - 90000))

    def test_dispatch_on_current_branch_does_not_query_api(self):
        with patch("scripts.discover_nightly_targets.subprocess.check_output") as api:
            branches, sha, epoch = discover_remote("org/repo", SHA, "dev/1.0.0", NOW,
                                                  "dev/1.0.0", False, NOW, 24)
        api.assert_not_called()
        self.assertEqual((branches[0]["sha"], sha, epoch), (SHA, SHA, NOW))

    def test_remote_activity_query_is_pinned_and_bounded(self):
        from urllib.parse import parse_qs, urlsplit
        tip = "b" * 40
        date = branch("dev/1.0.0", 90000)["committer_date"]
        recent = branch("dev/1.0.0", 10)["committer_date"]
        replies = [[[{"name": "dev/1.0.0", "commit": {"sha": tip}}]],
                   {"commit": {"committer": {"date": date}}},
                   [{"commit": {"committer": {"date": recent}}}]]
        with patch("scripts.discover_nightly_targets.subprocess.check_output",
                   side_effect=[json.dumps(x) for x in replies]) as api:
            branches, sha, epoch = discover_remote("org/repo", SHA, "main", NOW,
                                                  "", True, NOW, 24)
        query = parse_qs(urlsplit(api.call_args_list[-1].args[0][-1]).query)
        self.assertEqual(query["sha"], [tip])
        self.assertEqual(query["per_page"], ["1"])
        self.assertEqual(datetime.fromisoformat(query["since"][0]).timestamp(), NOW - 86400)
        self.assertEqual(datetime.fromisoformat(query["until"][0]).timestamp(), NOW)
        result = matrix(branches, sha, epoch, "v0.0.0", STAMP, NOW, 24)
        self.assertEqual([x["branch"] for x in result], ["main", "dev/1.0.0"])

    def test_invalid_date_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "branches.json"
            path.write_text(json.dumps([]))
            result = subprocess.run(["python3", "scripts/discover_nightly_targets.py", "--branches-json", str(path),
                                     "--main-sha", SHA, "--main-epoch", str(NOW), "--date-stamp", "20260230"],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not a valid", result.stderr)

    def test_checkpoint_accepts_approved_branches_with_singleton_matrix(self):
        target = "feat/0.5.3-integration"
        result = matrix(
            [branch("dev/0.4.7", 0)],
            SHA,
            NOW,
            "v0.0.0",
            "202701011435",
            NOW,
            24,
            include=False,
            target=target,
            bootstrap_checkpoint=True,
            expected_sha=SHA,
            event_name="workflow_dispatch",
            event_branch=target,
            event_ref="refs/heads/feat/0.5.3-integration",
        )
        self.assertEqual(len(result), 1)
        entry = result[0]
        self.assertEqual(entry["branch"], target)
        self.assertEqual(entry["source_commit"], SHA)
        self.assertEqual(entry["source_date_epoch"], str(NOW))
        self.assertEqual(entry["base_version"], "v0.0.0")
        self.assertEqual(entry["date_stamp"], "202701011435")
        self.assertEqual(entry["version"], "v0.0.0-nightly.202701011435")
        self.assertEqual(entry["semver_tag"], "v0.0.0-nightly.202701011435")
        self.assertEqual(entry["dated_tag"], "")
        self.assertEqual(entry["rolling_tag"], "")
        self.assertEqual(entry["artifact_prefix"], "bootstrap-053")
        self.assertTrue(entry["bootstrap_checkpoint"])

    def test_checkpoint_rejects_unrelated_branches_and_bad_inputs(self):
        common = dict(
            base="v0.0.0",
            stamp="202701011435",
            now=NOW,
            hours=24,
            include=False,
            target="feat/0.5.3-integration",
            bootstrap_checkpoint=True,
            expected_sha=SHA,
            event_name="workflow_dispatch",
            event_branch="feat/0.5.3-integration",
            event_ref="refs/heads/feat/0.5.3-integration",
        )
        for bad_branch in ("main", "dev/0.4.7", "dev/0.5.3", "feat/other"):
            with self.subTest(branch=bad_branch):
                with self.assertRaisesRegex(ValueError, "target_branch must be feat/0.5.3-integration"):
                    matrix([], SHA, NOW, **{**common, "target": bad_branch, "event_branch": bad_branch,
                                              "event_ref": f"refs/heads/{bad_branch}"})
        with self.assertRaisesRegex(ValueError, "full ref must be"):
            matrix([], SHA, NOW, **{**common, "event_ref": "refs/tags/feat/0.5.3-integration"})
        with self.assertRaisesRegex(ValueError, "include_dev_branches=false"):
            matrix([], SHA, NOW, **{**common, "include": True})
        with self.assertRaisesRegex(ValueError, "workflow_dispatch"):
            matrix([], SHA, NOW, **{**common, "event_name": "schedule"})
        with self.assertRaisesRegex(ValueError, "branch mismatch"):
            matrix([], SHA, NOW, **{**common, "event_branch": "dev/0.5.3"})
        with self.assertRaisesRegex(ValueError, "expected_sha mismatch"):
            matrix([], SHA, NOW, **{**common, "expected_sha": "b" * 40})
        for bad_sha in ("", "A" * 40, "a" * 39):
            with self.subTest(sha=bad_sha):
                with self.assertRaisesRegex(ValueError, "40-char lowercase hex SHA"):
                    matrix([], SHA, NOW, **{**common, "expected_sha": bad_sha})
        for bad_stamp in (
            "20270101", "202612311200", "202701021200",
            "202702301200", "202701012400", "202701011260", "189912312359",
        ):
            with self.subTest(stamp=bad_stamp):
                with self.assertRaises(ValueError):
                    matrix([], SHA, NOW, **{**common, "stamp": bad_stamp})

    def test_checkpoint_discover_remote_makes_no_api_calls(self):
        with patch("scripts.discover_nightly_targets.subprocess.check_output") as api:
            branches, sha, epoch = discover_remote(
                "org/repo",
                SHA,
                "feat/0.5.3-integration",
                NOW,
                "feat/0.5.3-integration",
                False,
                NOW,
                24,
                bootstrap_checkpoint=True,
                expected_sha=SHA,
                event_ref="refs/heads/feat/0.5.3-integration",
            )
        api.assert_not_called()
        self.assertEqual((branches, sha, epoch), ([], SHA, NOW))

    def test_checkpoint_cli_accepts_and_rejects(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "branches.json"
            path.write_text(json.dumps([]))
            ok = subprocess.run(
                [
                    "python3", "scripts/discover_nightly_targets.py",
                    "--branches-json", str(path),
                    "--main-sha", SHA,
                    "--main-epoch", str(NOW),
                    "--date-stamp", "202701011435",
                    "--include-dev-branches", "false",
                    "--target-branch", "feat/0.5.3-integration",
                    "--event-branch", "feat/0.5.3-integration",
                    "--event-ref", "refs/heads/feat/0.5.3-integration",
                    "--bootstrap-checkpoint",
                    "--expected-sha", SHA,
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            payload = json.loads(ok.stdout)
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["artifact_prefix"], "bootstrap-053")
            self.assertEqual(payload[0]["rolling_tag"], "")
            self.assertEqual(payload[0]["dated_tag"], "")
