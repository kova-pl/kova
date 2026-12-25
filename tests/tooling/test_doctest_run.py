"""Regression tests for race-safe timeout cleanup in tools/doc/doctest/run.py."""

from __future__ import annotations

import errno
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "doc" / "doctest"))

import extract as doctest_extract
import run as doctest_run
import snippets as doctest_snippets


class _FakeStream:
    def __init__(self) -> None:
        self.closed = False
        self.close_calls = 0

    def close(self) -> None:
        self.closed = True
        self.close_calls += 1


class _FakeProcess:
    def __init__(self, pid: int, communicate_side_effect, *, returncode: int | None = None):
        self.pid = pid
        self.returncode = returncode
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
        self._communicate = mock.Mock(side_effect=communicate_side_effect)
        self.kill = mock.Mock()
        self.wait = mock.Mock(return_value=-9)

    def communicate(self, timeout=None):
        return self._communicate(timeout=timeout)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.stdout:
            self.stdout.close()
        if self.stderr:
            self.stderr.close()
        self.wait()
        return False


class DoctestInvokeTimeoutCleanupTests(unittest.TestCase):
    def test_invoke_normal_success(self):
        with tempfile.TemporaryDirectory() as directory:
            status, stdout, stderr = doctest_run.invoke(
                [sys.executable, "-c", "import sys; print('ok'); print('warn', file=sys.stderr)"],
                Path(directory),
                os.environ.copy(),
                timeout=5.0,
            )
        self.assertEqual(status, 0)
        self.assertEqual(stdout.strip(), "ok")
        self.assertEqual(stderr.strip(), "warn")

    def test_posix_killpg_process_lookup_error_race_returns_timeout_and_preserves_output(self):
        cwd = Path(".")
        fake_proc = _FakeProcess(
            pid=4242,
            communicate_side_effect=[
                subprocess.TimeoutExpired(["kova"], 0.1, output=b"partial-out", stderr=b"partial-err"),
                ("full-out\n", "full-err\n"),
            ],
        )
        with (
            mock.patch.object(doctest_run.os, "name", "posix"),
            mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc) as popen_mock,
            mock.patch.object(
                doctest_run.os,
                "killpg",
                side_effect=ProcessLookupError(errno.ESRCH, "No such process"),
                create=True,
            ) as killpg_mock,
        ):
            status, stdout, stderr = doctest_run.invoke(["kova"], cwd, {}, timeout=0.1)

        self.assertIsNone(status)
        self.assertEqual(stdout, "full-out\n")
        self.assertEqual(stderr, "full-err\n")
        self.assertTrue(popen_mock.call_args.kwargs["start_new_session"])
        killpg_mock.assert_called_once_with(4242, signal.SIGKILL)
        self.assertEqual(
            fake_proc._communicate.call_args_list,
            [mock.call(timeout=0.1), mock.call(timeout=doctest_run.KILL_REAP_TIMEOUT)],
        )

    def test_execute_reports_timeout_instead_of_no_such_process_on_killpg_race(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "mod.kova"
            source.write_text("/// ```@doctest\n/// fn main() {}\n/// ```\n", encoding="utf-8")
            examples = list(doctest_extract.extract(source, source.read_text(encoding="utf-8")))
            self.assertEqual(len(examples), 1)
            context = doctest_snippets.context_for(source, None)
            args = SimpleNamespace(compiler="kova", timeout=0.1, sanitize=None)
            fake_proc = _FakeProcess(
                pid=4343,
                communicate_side_effect=[
                    subprocess.TimeoutExpired(["kova"], 0.1),
                    ("", ""),
                ],
            )
            with (
                mock.patch.object(doctest_run.os, "name", "posix"),
                mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
                mock.patch.object(
                    doctest_run.os,
                    "killpg",
                    side_effect=ProcessLookupError(errno.ESRCH, "No such process"),
                    create=True,
                ),
            ):
                status, diagnostics = doctest_run.execute(examples[0], context, args)

        self.assertEqual(status, "failed")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["message"], "compiler timed out")

    def test_reap_timeout_closes_pipes_waits_and_preserves_decoded_output(self):
        cwd = Path(".")
        fake_proc = _FakeProcess(
            pid=5151,
            communicate_side_effect=[
                subprocess.TimeoutExpired(["kova"], 0.1, output=b"first-out\n", stderr=b"first-err\n"),
                subprocess.TimeoutExpired(
                    ["kova"],
                    doctest_run.KILL_REAP_TIMEOUT,
                    output=b"first-out\nmore\n",
                    stderr=b"first-err\n",
                ),
            ],
        )
        with (
            mock.patch.object(doctest_run.os, "name", "posix"),
            mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(doctest_run.os, "killpg", create=True),
        ):
            status, stdout, stderr = doctest_run.invoke(["kova"], cwd, {}, timeout=0.1)

        self.assertIsNone(status)
        self.assertEqual(stdout, "first-out\nmore\n")
        self.assertEqual(stderr, "first-err\n")
        self.assertTrue(fake_proc.stdout.closed)
        self.assertTrue(fake_proc.stderr.closed)
        self.assertGreaterEqual(fake_proc.wait.call_count, 1)

    def test_reap_timeout_with_none_output_returns_empty_strings(self):
        cwd = Path(".")
        fake_proc = _FakeProcess(
            pid=5252,
            communicate_side_effect=[
                subprocess.TimeoutExpired(["kova"], 0.1, output=None, stderr=None),
                subprocess.TimeoutExpired(["kova"], doctest_run.KILL_REAP_TIMEOUT, output=None, stderr=None),
            ],
        )
        with (
            mock.patch.object(doctest_run.os, "name", "posix"),
            mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(doctest_run.os, "killpg", create=True),
        ):
            status, stdout, stderr = doctest_run.invoke(["kova"], cwd, {}, timeout=0.1)

        self.assertIsNone(status)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        self.assertTrue(fake_proc.stdout.closed)
        self.assertTrue(fake_proc.stderr.closed)
        self.assertGreaterEqual(fake_proc.wait.call_count, 1)

    @unittest.skipUnless(os.name == "posix", "POSIX grandchild session test")
    def test_posix_grandchild_holding_pipes_does_not_hang_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "grandchild.pid"
            script = (
                "import pathlib, subprocess, sys, time\n"
                f"pid_file = pathlib.Path({str(pid_file)!r})\n"
                "print('child-stdout-line', flush=True)\n"
                "print('child-stderr-line', file=sys.stderr, flush=True)\n"
                "grandchild = subprocess.Popen(\n"
                "    [sys.executable, '-c', 'import time; time.sleep(15)'],\n"
                "    start_new_session=True,\n"
                ")\n"
                "pid_file.write_text(str(grandchild.pid), encoding='utf-8')\n"
                "time.sleep(15)\n"
            )
            try:
                with mock.patch.object(doctest_run, "KILL_REAP_TIMEOUT", 0.2):
                    started = time.monotonic()
                    status, stdout, stderr = doctest_run.invoke(
                        [sys.executable, "-c", script],
                        Path(directory),
                        os.environ.copy(),
                        timeout=0.3,
                    )
                    elapsed = time.monotonic() - started
            finally:
                if pid_file.is_file():
                    try:
                        os.kill(int(pid_file.read_text(encoding="utf-8").strip()), signal.SIGKILL)
                    except (OSError, ValueError):
                        pass

        self.assertIsNone(status)
        self.assertLess(elapsed, 4.0)
        self.assertIn("child-stdout-line", stdout)
        self.assertIn("child-stderr-line", stderr)

    def test_windows_timeout_uses_taskkill_process_tree_cleanup(self):
        cwd = Path(".")
        fake_proc = _FakeProcess(
            pid=9876,
            communicate_side_effect=[
                subprocess.TimeoutExpired(["kova.exe"], 0.2),
                ("win-out", "win-err"),
            ],
        )
        with (
            mock.patch.object(doctest_run.os, "name", "nt"),
            mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc) as popen_mock,
            mock.patch.object(
                doctest_run.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["taskkill"], 0),
            ) as run_mock,
        ):
            status, stdout, stderr = doctest_run.invoke(["kova.exe"], cwd, {}, timeout=0.2)

        self.assertIsNone(status)
        self.assertEqual(stdout, "win-out")
        self.assertEqual(stderr, "win-err")
        self.assertFalse(popen_mock.call_args.kwargs["start_new_session"])
        run_mock.assert_called_once_with(
            ["taskkill", "/PID", "9876", "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=doctest_run.KILL_REAP_TIMEOUT,
        )
        fake_proc.kill.assert_not_called()

    def test_windows_taskkill_failure_falls_back_to_process_kill(self):
        cwd = Path(".")
        for side_effect in (
            subprocess.CompletedProcess(["taskkill"], 1),
            FileNotFoundError("taskkill not found"),
            subprocess.TimeoutExpired(["taskkill"], doctest_run.KILL_REAP_TIMEOUT),
        ):
            with self.subTest(taskkill_outcome=type(side_effect).__name__):
                fake_proc = _FakeProcess(
                    pid=7777,
                    communicate_side_effect=[
                        subprocess.TimeoutExpired(["kova.exe"], 0.2),
                        ("fallback-out", ""),
                    ],
                )
                run_kwargs = (
                    {"return_value": side_effect}
                    if isinstance(side_effect, subprocess.CompletedProcess)
                    else {"side_effect": side_effect}
                )
                with (
                    mock.patch.object(doctest_run.os, "name", "nt"),
                    mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
                    mock.patch.object(doctest_run.subprocess, "run", **run_kwargs),
                ):
                    status, stdout, stderr = doctest_run.invoke(["kova.exe"], cwd, {}, timeout=0.2)

                self.assertIsNone(status)
                self.assertEqual(stdout, "fallback-out")
                self.assertEqual(stderr, "")
                fake_proc.kill.assert_called_once_with()

    def test_windows_fallback_kill_oserror_does_not_mask_timeout(self):
        cwd = Path(".")
        fake_proc = _FakeProcess(
            pid=8888,
            communicate_side_effect=[
                subprocess.TimeoutExpired(["kova.exe"], 0.2),
                ("", "timed-out-stderr"),
            ],
        )
        fake_proc.kill.side_effect = PermissionError("access denied")
        with (
            mock.patch.object(doctest_run.os, "name", "nt"),
            mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(doctest_run.subprocess, "run", side_effect=FileNotFoundError),
        ):
            status, stdout, stderr = doctest_run.invoke(["kova.exe"], cwd, {}, timeout=0.2)

        self.assertIsNone(status)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "timed-out-stderr")
        fake_proc.kill.assert_called_once_with()

    def test_posix_killpg_permission_error_falls_back_to_kill_and_reports_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "mod.kova"
            source.write_text("/// ```@doctest\n/// fn main() {}\n/// ```\n", encoding="utf-8")
            examples = list(doctest_extract.extract(source, source.read_text(encoding="utf-8")))
            self.assertEqual(len(examples), 1)
            context = doctest_snippets.context_for(source, None)
            args = SimpleNamespace(compiler="kova", timeout=0.1, sanitize=None)
            fake_proc = _FakeProcess(
                pid=4545,
                communicate_side_effect=[
                    subprocess.TimeoutExpired(["kova"], 0.1),
                    ("", ""),
                ],
            )
            with (
                mock.patch.object(doctest_run.os, "name", "posix"),
                mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
                mock.patch.object(
                    doctest_run.os,
                    "killpg",
                    side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
                    create=True,
                ) as killpg_mock,
            ):
                status, diagnostics = doctest_run.execute(examples[0], context, args)

        self.assertEqual(status, "failed")
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["message"], "compiler timed out")
        killpg_mock.assert_called_once_with(4545, signal.SIGKILL)
        fake_proc.kill.assert_called_once_with()

    def test_windows_reap_timeout_with_blocked_reader_thread_does_not_deadlock_and_salvages_stdout(self):
        cwd = Path(".")
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        out_stream = io.TextIOWrapper(
            io.BufferedReader(io.FileIO(out_r, "r", closefd=True)),
            encoding="utf-8",
            errors="replace",
        )
        err_stream = io.TextIOWrapper(
            io.BufferedReader(io.FileIO(err_r, "r", closefd=True)),
            encoding="utf-8",
            errors="replace",
        )
        stdout_buff: list[str] = []
        stderr_buff: list[str] = []
        stderr_reading = threading.Event()

        def _reader(fh, buf, started=None):
            if started is not None:
                started.set()
            try:
                buf.append(fh.read())
            except (OSError, ValueError):
                pass

        try:
            os.write(out_w, b"completed-stdout\n")
            os.close(out_w)
            out_w = -1

            stdout_thread = threading.Thread(target=_reader, args=(out_stream, stdout_buff), daemon=True)
            stderr_thread = threading.Thread(
                target=_reader, args=(err_stream, stderr_buff, stderr_reading), daemon=True
            )
            stdout_thread.start()
            stderr_thread.start()
            stdout_thread.join(timeout=2.0)
            self.assertFalse(stdout_thread.is_alive())
            self.assertTrue(stderr_reading.wait(timeout=2.0))
            # Give stderr_thread a moment to enter BufferedReader.read() and acquire its internal lock.
            time.sleep(0.05)
            self.assertTrue(stderr_thread.is_alive())

            fake_proc = _FakeProcess(
                pid=9999,
                communicate_side_effect=[
                    subprocess.TimeoutExpired(["kova.exe"], 0.1, output=None, stderr=None),
                    subprocess.TimeoutExpired(
                        ["kova.exe"], doctest_run.KILL_REAP_TIMEOUT, output=None, stderr=None
                    ),
                ],
            )
            fake_proc.stdout = out_stream
            fake_proc.stderr = err_stream
            fake_proc.stdout_thread = stdout_thread
            fake_proc.stderr_thread = stderr_thread
            fake_proc._stdout_buff = stdout_buff
            fake_proc._stderr_buff = stderr_buff

            with (
                mock.patch.object(doctest_run.os, "name", "nt"),
                mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
                mock.patch.object(
                    doctest_run.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["taskkill"], 1),
                ),
            ):
                started = time.monotonic()
                status, stdout, stderr = doctest_run.invoke(["kova.exe"], cwd, {}, timeout=0.1)
                elapsed = time.monotonic() - started

            self.assertIsNone(status)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(stdout, "completed-stdout\n")
            self.assertEqual(stderr, "")
            self.assertTrue(out_stream.closed)
            self.assertIsNone(fake_proc.stderr)
            fake_proc.kill.assert_called_once_with()
            fake_proc.wait.assert_called_once_with(timeout=doctest_run.KILL_REAP_TIMEOUT)
        finally:
            if out_w != -1:
                os.close(out_w)
            os.close(err_w)
            stderr_thread.join(timeout=2.0)
            if not out_stream.closed:
                out_stream.close()
            if not err_stream.closed:
                err_stream.close()

    def test_reap_timeout_bounded_wait_timeout_does_not_hang_and_salvages_posix_fileobj_output(self):
        fake_proc = _FakeProcess(
            pid=6161,
            communicate_side_effect=[
                subprocess.TimeoutExpired(["kova"], 0.1, output=None, stderr=None),
                subprocess.TimeoutExpired(
                    ["kova"], doctest_run.KILL_REAP_TIMEOUT, output=None, stderr=None
                ),
            ],
        )
        fake_proc._fileobj2output = {
            fake_proc.stdout: [b"salvaged-", b"stdout\n"],
            fake_proc.stderr: [b"salvaged-stderr\n"],
        }
        fake_proc.wait.side_effect = subprocess.TimeoutExpired(["kova"], doctest_run.KILL_REAP_TIMEOUT)

        with (
            mock.patch.object(doctest_run.os, "name", "posix"),
            mock.patch.object(doctest_run.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(doctest_run.os, "killpg", create=True),
        ):
            status, stdout, stderr = doctest_run.invoke(["kova"], Path("."), {}, timeout=0.1)

        self.assertIsNone(status)
        self.assertEqual(stdout, "salvaged-stdout\n")
        self.assertEqual(stderr, "salvaged-stderr\n")
        self.assertTrue(fake_proc.stdout.closed)
        self.assertTrue(fake_proc.stderr.closed)
        fake_proc.wait.assert_called_once_with(timeout=doctest_run.KILL_REAP_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
