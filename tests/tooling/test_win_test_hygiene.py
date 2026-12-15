"""Exercise the CTest startup hook without changing the host platform."""

import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


HOOK = Path(__file__).resolve().parents[1] / "win_test_hygiene" / "sitecustomize.py"


class WinTestHygieneTests(unittest.TestCase):
    def load_hook(self, platform, flag):
        with patch.dict(os.environ, KOVA_WIN_TEMPDIR_TOLERANT=flag), patch.object(os, "name", platform):
            runpy.run_path(str(HOOK))

    def test_inactive(self):
        original = tempfile.TemporaryDirectory.__init__
        for platform, flag in (("posix", "1"), ("nt", "0")):
            self.load_hook(platform, flag)
            self.assertIs(tempfile.TemporaryDirectory.__init__, original)

    def test_windows_defaults_and_overrides(self):
        with patch.object(tempfile.TemporaryDirectory, "__init__", autospec=True) as init:
            self.load_hook("nt", "1")
            tmp = tempfile.TemporaryDirectory()
            init.assert_called_once_with(tmp, ignore_cleanup_errors=True)
            tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=False)
            init.assert_called_with(tmp, ignore_cleanup_errors=False)
            tmp = tempfile.TemporaryDirectory(None, None, None, False)
            init.assert_called_with(tmp, None, None, None, False)
