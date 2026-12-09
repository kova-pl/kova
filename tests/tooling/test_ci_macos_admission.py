"""Exercise warmer and Nightly admission policies through the CLI entry point."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import ci_macos_admission as admission


class MacosAdmissionOutputTests(unittest.TestCase):
    def check_admission(self, run, *, defer_on_busy, expected, message, elapsed=0):
        now = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "GITHUB_REPOSITORY": "kova-pl/kova",
            "MAX_WAIT_SECONDS": "600",
            "POLL_INTERVAL_SECONDS": "45",
        }):
            output = Path(temp) / "output"
            output.write_text("existing=value\n", encoding="utf-8")
            args = ["--github-output", str(output)]
            if defer_on_busy:
                args.append("--defer-on-busy")

            logs = []
            status = admission.main(args, run=run, sleep=sleep,
                                    monotonic=lambda: now, log=logs.append)

            self.assertEqual(status, 0)
            self.assertEqual(now, elapsed)
            self.assertEqual(output.read_text(encoding="utf-8"),
                             f"existing=value\nadmitted={expected}\n")
            self.assertIn(message, "\n".join(logs))

    def test_warmer_admits_when_idle(self):
        run = Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout='[{"workflow_runs": []}]'
        ))
        self.check_admission(run, defer_on_busy=True, expected="true",
                             message="granted immediately")
        self.assertEqual(run.call_count, 2)

    def test_cap_expiry_defers_warmer_and_admits_nightly(self):
        for defer_on_busy, expected, action in (
            (True, "false", "deferring macOS."),
            (False, "true", "proceeding."),
        ):
            with self.subTest(defer_on_busy=defer_on_busy):
                run = Mock(return_value=subprocess.CompletedProcess(
                    [], 0, stdout='[{"workflow_runs": [{"id": 100, "status": "queued"}]}]'
                ))
                self.check_admission(
                    run, defer_on_busy=defer_on_busy, expected=expected, elapsed=600,
                    message=f"bounded wait expired after 600s with active CI runs: 100 (queued); {action}",
                )

    def test_api_failure_defers_warmer_and_admits_nightly(self):
        for defer_on_busy, expected, action in (
            (True, "false", "deferring macOS."),
            (False, "true", "proceeding without blocking Nightly."),
        ):
            with self.subTest(defer_on_busy=defer_on_busy):
                run = Mock(side_effect=subprocess.CalledProcessError(
                    1, ["gh", "api"], stderr="transient API failure"
                ))
                self.check_admission(
                    run, defer_on_busy=defer_on_busy, expected=expected,
                    message=f"transient API failure; {action}",
                )
                run.assert_called_once()
