"""Run with python3 test_snapshot_lock.py /path/to/keelc [--sanitize=mem] on POSIX."""

import argparse
from contextlib import contextmanager, suppress
import fcntl
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile


@contextmanager
def start_assertion(compiler, work, sanitize, actual, update=False):
    env = dict(os.environ, TMPDIR=str(work), KEEL_GLOBAL_CACHE_DIR=str(work / "cache"))
    env.pop("KEEL_UPDATE_SNAPSHOTS", None)
    if update:
        env["KEEL_UPDATE_SNAPSHOTS"] = "1"
    fixture = Path(__file__).resolve().parent / "fixtures" / "lock_worker.keel"
    flags = ["--sanitize=mem"] if sanitize else []
    command = [compiler, "run", fixture, *flags, "--", actual]
    with subprocess.Popen(
        command, cwd=work, env=env, stdout=subprocess.PIPE, bufsize=0, start_new_session=True
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 30)[0], "worker did not start"
            assert process.stdout.readline() == b"ready\n", "worker did not report readiness"
            yield process
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)


def assert_blocked(process):
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        return
    raise AssertionError("snapshot assertion completed while another process held its lock")


def assert_outcome(process, expected):
    output, _ = process.communicate(timeout=10)
    assert process.returncode == 0, output
    assert output == expected + b"\n", output


def test_sidecar_must_be_regular(compiler, work, sanitize):
    directory = work / "snapshots"
    directory.mkdir()
    sidecar = directory / "shared.lock!"
    target = work / "unrelated"
    target.write_bytes(b"untouched\n")

    for symlink in (True, False):
        if symlink:
            sidecar.symlink_to(target)
        else:
            os.mkfifo(sidecar)
        with start_assertion(compiler, work, sanitize, "baseline", update=True) as process:
            output, _ = process.communicate(timeout=10)
            assert process.returncode == 1, output
            assert output == b"cannot lock snapshot\n", output
        assert not (directory / "shared.snap").exists()
        assert target.read_bytes() == b"untouched\n"
        sidecar.unlink()


def test_snapshot_lock(compiler, work, sanitize):
    with start_assertion(compiler, work, sanitize, "baseline", update=True) as process:
        assert_outcome(process, b"created")
    with start_assertion(compiler, work, sanitize, "replacement") as process:
        assert_outcome(process, b"mismatch")

    directory = work / "snapshots"
    baseline = directory / "shared.snap"
    candidate = directory / "shared.snap.new"
    original = baseline.read_bytes()
    replacement = candidate.read_bytes()
    candidate.write_bytes(original)

    # Stand in for a writer that has acquired the lock and is about to publish.
    # The matching assertion must inspect the candidate after the replacement.
    with (directory / "shared.lock!").open("r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with start_assertion(compiler, work, sanitize, "baseline") as process:
            assert_blocked(process)
            assert candidate.read_bytes() == original
            pending = directory / "replacement"
            pending.write_bytes(replacement)
            pending.replace(candidate)
            fcntl.flock(lock, fcntl.LOCK_UN)
            assert_outcome(process, b"matched")
        assert candidate.read_bytes() == replacement
        assert baseline.read_bytes() == original

        # A mismatch writer and an updater must also wait on the same lock.
        for update, expected in [(False, b"mismatch"), (True, b"updated")]:
            pending_before = candidate.read_bytes()
            fcntl.flock(lock, fcntl.LOCK_EX)
            with start_assertion(compiler, work, sanitize, "different", update) as process:
                assert_blocked(process)
                assert candidate.read_bytes() == pending_before
                assert baseline.read_bytes() == original
                fcntl.flock(lock, fcntl.LOCK_UN)
                assert_outcome(process, expected)
            if not update:
                assert candidate.read_bytes().endswith(b"different\n")

    assert baseline.read_bytes().endswith(b"different\n")
    assert not candidate.exists()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--sanitize", choices=["mem"])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="keel-snapshot-sidecar-") as work:
        test_sidecar_must_be_regular(args.compiler.resolve(), Path(work), args.sanitize == "mem")
    with tempfile.TemporaryDirectory(prefix="keel-snapshot-lock-") as work:
        test_snapshot_lock(args.compiler.resolve(), Path(work), args.sanitize == "mem")
    print("[PASS] snapshot lock confinement, cross-process writes, and stale candidate cleanup")
