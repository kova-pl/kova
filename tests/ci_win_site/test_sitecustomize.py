import contextlib
import io
import os
from pathlib import Path
import runpy
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock


HELPER = Path(__file__).with_name("sitecustomize.py")
FLAG = "KOVA_WIN_CI_RETRY_CLEANUP"


def windows_error(code):
    exc = PermissionError("locked") if code in (5, 32) else OSError("other")
    exc.winerror = code
    return exc


class CleanupTests(unittest.TestCase):
    def setUp(self):
        # Isolate the patch even when Windows CI already loaded sitecustomize.
        class Directory(tempfile.TemporaryDirectory):
            pass

        self.remove = mock.Mock()
        Directory._rmtree = classmethod(self.remove)
        with mock.patch.object(tempfile, "TemporaryDirectory", Directory), \
                mock.patch.dict(os.environ, {FLAG: "0"}):
            runpy.run_path(str(HELPER))["_install"]()
        self.directory = Directory()
        self.path = Path(self.directory.name)
        self.addCleanup(shutil.rmtree, self.path, ignore_errors=True)
        self.addCleanup(self.directory._finalizer.detach)
        for target in ("time.sleep", "os.chmod"):
            patch = mock.patch(target)
            setattr(self, target.split(".")[1], patch.start())
            self.addCleanup(patch.stop)

    def test_transient(self):
        def remove(cls, name, *args, **kwargs):
            if self.remove.call_count < 3:
                raise windows_error(32)
            shutil.rmtree(name)

        self.remove.side_effect = remove
        self.directory.cleanup()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.remove.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [mock.call(.05), mock.call(.1)])
        self.chmod.assert_called_with(self.directory.name, stat.S_IWRITE)

    def test_persistent_cleanup_warns_once(self):
        self.remove.side_effect = windows_error(5)
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.directory.cleanup()
        self.assertEqual(self.remove.call_count, 6)
        self.assertEqual(self.sleep.call_args_list,
                         [mock.call(d) for d in (.05, .1, .25, .5, 1.0)])
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)
        self.assertIn("warning", stderr.getvalue())
        self.assertIn(self.path.name, stderr.getvalue())

    def test_direct_removal_propagates_after_retries(self):
        for error in (windows_error(145), *(OSError(n, "busy") for n in (13, 39, 66))):
            with self.subTest(error=error):
                self.remove.reset_mock()
                self.remove.side_effect = error
                with self.assertRaises(OSError) as caught:
                    self.directory._rmtree(self.directory.name, False, repeated=True)
                self.assertIs(caught.exception, error)
                self.assertEqual(self.remove.call_count, 6)
                self.remove.assert_called_with(type(self.directory), self.directory.name,
                                               False, repeated=True)

    def test_unrelated_errors_propagate(self):
        for error in (windows_error(2), ValueError("invalid")):
            with self.subTest(error=error):
                self.remove.side_effect = error
                with self.assertRaises(type(error)) as caught:
                    self.directory.cleanup()
                self.assertIs(caught.exception, error)
        self.sleep.assert_not_called()


class ActivationTests(unittest.TestCase):
    def test_opt_in_only_on_windows(self):
        for platform, flag in (("win32", "0"), ("linux", "1"), ("win32", "1")):
            class Directory(tempfile.TemporaryDirectory):
                pass

            with self.subTest(platform=platform, flag=flag), \
                    mock.patch.object(tempfile, "TemporaryDirectory", Directory), \
                    mock.patch.dict(os.environ, {FLAG: flag}), \
                    mock.patch.object(sys, "platform", platform):
                runpy.run_path(str(HELPER))
                enabled = platform == "win32" and flag == "1"
                for method in ("cleanup", "_rmtree"):
                    self.assertEqual(method in vars(Directory), enabled)
