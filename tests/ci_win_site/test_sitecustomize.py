import contextlib
import io
import os
from pathlib import Path
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


HELPER = Path(__file__).with_name("sitecustomize.py")
FLAG = "KOVA_WIN_CI_RETRY_CLEANUP"


def windows_error(code, filename=None):
    exc = PermissionError("locked") if code in (5, 32) else OSError("other")
    exc.winerror = code
    if filename is not None:
        exc.filename = str(filename)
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
        self.assertEqual(self.sleep.call_args_list, [mock.call(.1), mock.call(.25)])
        self.chmod.assert_called_with(self.directory.name, stat.S_IWRITE)

    def test_persistent_cleanup_warns_once(self):
        for code, name in ((32, "data"), (145, "cas"), (5, "bridge.dll"),
                           (5, "kova.EXE"), (5, "module.pyd")):
            with self.subTest(code=code, name=name):
                self.remove.reset_mock()
                self.sleep.reset_mock()
                self.remove.side_effect = windows_error(code, self.path / name)
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.directory.cleanup()
                self.assertEqual(self.remove.call_count, 6)
                self.assertEqual(self.sleep.call_args_list,
                                 [mock.call(d) for d in (.1, .25, .5, 1.0, 2.0)])
                self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                self.assertIn("warning", stderr.getvalue())
                self.assertIn(self.path.name, stderr.getvalue())

    def test_persistent_access_denial_propagates(self):
        for filename in (self.path / "data.txt", self.path, None):
            with self.subTest(filename=filename):
                self.remove.reset_mock()
                error = windows_error(5, filename)
                self.remove.side_effect = error
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(PermissionError) as caught:
                        self.directory.cleanup()
                self.assertIs(caught.exception, error)
                self.assertEqual(self.remove.call_count, 6)
                self.assertEqual(stderr.getvalue(), "")

    def test_recursive_onerror_shares_outer_retry_budget(self):
        child = str(self.path / "cas")
        error = windows_error(5, child)

        def remove(cls, name, **kwargs):
            if name == self.directory.name:
                return cls._rmtree(child)
            try:
                raise error
            except PermissionError:
                return cls._rmtree(os.path.join(name, "."))

        self.remove.side_effect = remove
        with self.assertRaises(PermissionError) as caught:
            self.directory.cleanup()
        self.assertIs(caught.exception, error)
        self.assertEqual(self.remove.call_count, 12)  # Root and child, six attempts each.
        self.assertEqual(self.sleep.call_count, 5)

    def test_direct_removal_propagates_after_retries(self):
        for error in (windows_error(145), windows_error(32)):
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
        for error in (windows_error(2), OSError(13, "denied"), ValueError("invalid")):
            with self.subTest(error=error):
                self.remove.side_effect = error
                with self.assertRaises(type(error)) as caught:
                    self.directory.cleanup()
                self.assertIs(caught.exception, error)
        self.sleep.assert_not_called()


class ActivationTests(unittest.TestCase):
    def test_cli_pythonpath(self):
        cli = HELPER.resolve().parents[1] / "cli"
        # -S lets non-Windows hosts simulate win32 before importing the hook.
        probe = """
import sys, tempfile
from pathlib import Path
if sys.flags.no_site:
    sys.platform = "win32"
import sitecustomize
cli = Path(sys.argv[1])
assert Path(sitecustomize.__file__).resolve() == cli / "sitecustomize.py"
helper = cli.parent / "ci_win_site" / "sitecustomize.py"
assert str(helper.parent) not in sys.path
for method in (tempfile.TemporaryDirectory.cleanup, tempfile.TemporaryDirectory._rmtree):
    print(Path(method.__code__.co_filename).resolve() == helper)
"""
        for flag in (None, "1"):
            env = dict(os.environ, PYTHONPATH=str(cli))
            env.pop(FLAG, None)
            if flag:
                env[FLAG] = flag
            for options in ([], ["-S"]):
                with self.subTest(flag=flag, options=options):
                    result = subprocess.run(
                        [sys.executable, "-B", *options, "-c", probe, str(cli)],
                        env=env, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    enabled = flag == "1" and (bool(options) or sys.platform == "win32")
                    self.assertEqual(result.stdout.splitlines(), [str(enabled)] * 2)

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
