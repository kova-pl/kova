"""Bound retries for transient Windows CI locks during temporary tree removal."""

import os
import sys


def _suppressible(exc):
    code = getattr(exc, "winerror", None)
    name = os.fsdecode(exc.filename or "").lower()
    return code in (32, 145) or (code == 5 and name.endswith((".dll", ".exe", ".pyd")))


def _install():
    import stat
    import tempfile
    import threading
    import time

    directory = tempfile.TemporaryDirectory
    remove = directory._rmtree.__func__
    cleanup = directory.cleanup
    active = threading.local()

    @classmethod
    def retry(cls, name, *args, **kwargs):
        paths = active.__dict__.setdefault("paths", set())
        key = os.path.normcase(os.path.abspath(name))
        if key in paths:
            # Python 3.10 can revisit the same directory inside onerror.
            if isinstance(sys.exc_info()[1], OSError):
                raise
            error = PermissionError(13, "Recursive temporary directory removal", name)
            error.winerror = 5
            raise error
        # Only the outermost removal owns the retry budget.
        delays = () if paths else (0.1, 0.25, 0.5, 1.0, 2.0)
        paths.add(key)
        try:
            for delay in delays:
                try:
                    return remove(cls, name, *args, **kwargs)
                except OSError as exc:
                    if getattr(exc, "winerror", None) not in (5, 32, 145):
                        raise
                    path = exc.filename or name
                    try:
                        if not os.path.islink(path):
                            os.chmod(path, stat.S_IWRITE)
                    except OSError:
                        pass
                    time.sleep(delay)
            return remove(cls, name, *args, **kwargs)
        finally:
            paths.remove(key)

    def best_effort(self, *args, **kwargs):
        try:
            return cleanup(self, *args, **kwargs)
        except OSError as exc:
            if not _suppressible(exc):
                raise
            print(f"warning: cleanup retries exhausted for {self.name!r}: {exc!r}", file=sys.stderr)

    directory._rmtree = retry
    directory.cleanup = best_effort


if sys.platform == "win32" and os.environ.get("KOVA_WIN_CI_RETRY_CLEANUP") == "1":
    _install()
