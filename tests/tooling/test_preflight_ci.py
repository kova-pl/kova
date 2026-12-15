"""Exercise preflight selection and resume without requiring a compiler."""

import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import preflight_ci as gate


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=os.name == "nt")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state.json"
        stack = patch.object(gate, "raise_stack")
        stack.start()
        self.addCleanup(stack.stop)

    def invoke(self, *args, expected=0):
        output = io.StringIO()
        with redirect_stdout(output):
            code = gate.main(["--json", "--state-file", str(self.state), *args])
        self.assertEqual(code, expected, output.getvalue())
        return json.loads(output.getvalue())

    def test_list(self):
        checks = self.invoke("--list")
        self.assertEqual(checks["stage1_harness"], ["quick", "full"])
        self.assertEqual(checks["cold_seed"], ["full"])
        self.assertFalse(self.state.exists())

    def test_only_and_resume(self):
        passing = Mock(return_value="")
        flaky = Mock(side_effect=[RuntimeError("failed"), ""])
        pending = Mock(return_value="")
        with patch.dict(gate.CHECKS, {"ok": passing, "retry": flaky, "later": pending}, clear=True):
            first = self.invoke("--only", "ok,retry", expected=1)
            self.assertEqual(first["checks"], {"ok": "pass", "retry": "fail"})
            pending.assert_not_called()
            second = self.invoke("--rerun-failed")
            self.assertEqual(set(second["results"]), {"retry", "later"})
            self.assertEqual(self.invoke("--rerun-failed")["results"], {})
            passing.assert_called_once()
            self.assertEqual(flaky.call_count, 2)
            pending.assert_called_once()
            self.assertEqual(json.loads(self.state.read_text())["checks"],
                             {"ok": "pass", "retry": "pass", "later": "pass"})

    def test_prebuilt_override_only_affects_sdk_suite(self):
        harness = Mock(return_value="")
        sdk = Mock(return_value="")
        with patch.dict(gate.CHECKS, {"stage1_harness": harness, "prebuilt_suites": sdk}, clear=True):
            self.invoke("--kova", "build/kova", "--prebuilt-kova", "sdk/bin/kova")
        self.assertEqual(harness.call_args.args[0], Path("build/kova").resolve())
        self.assertEqual(sdk.call_args.args[0], Path("sdk/bin/kova").resolve())

    def test_interrupted_run(self):
        done = Mock(return_value="")
        interrupted = Mock(side_effect=[KeyboardInterrupt, ""])
        with patch.dict(gate.CHECKS, {"done": done, "interrupted": interrupted}, clear=True):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke()
            self.assertEqual(list(self.invoke("--rerun-failed")["results"]), ["interrupted"])
            done.assert_called_once()

    def test_missing_node_is_retryable(self):
        with patch.object(gate.shutil, "which", return_value=None):
            result = self.invoke("--only", "lsp_stdio")
        self.assertEqual(result["checks"]["lsp_stdio"], "skip")
        self.assertIn("node", result["results"]["lsp_stdio"]["detail"])
        with patch.object(gate.shutil, "which", return_value="node"), patch.object(gate, "run"):
            result = self.invoke("--only", "lsp_stdio", "--rerun-failed")
        self.assertEqual(result["checks"]["lsp_stdio"], "pass")


if __name__ == "__main__":
    unittest.main()
