"""Bound retries for transient Windows CI locks during temporary tree removal."""

import os
import sys


def _transient(exc):
    code = getattr(exc, "winerror", None)
    return code in (5, 32, 145) if code is not None else exc.errno in (13, 39, 66)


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
        # tempfile can recursively call cls._rmtree from its permission handler.
        if getattr(active, "removing", False):
            return remove(cls, name, *args, **kwargs)
        active.removing = True
        try:
            for delay in (0.05, 0.1, 0.25, 0.5, 1.0):
                try:
                    return remove(cls, name, *args, **kwargs)
                except OSError as exc:
                    if not _transient(exc):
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
            active.removing = False

    def best_effort(self, *args, **kwargs):
        try:
            return cleanup(self, *args, **kwargs)
        except OSError as exc:
            if not _transient(exc):
                raise
            print(f"warning: temporary directory cleanup failed after retries: "
                  f"{self.name!r}: {exc!r}", file=sys.stderr)

    directory._rmtree = retry
    directory.cleanup = best_effort


if sys.platform == "win32" and os.environ.get("KOVA_WIN_CI_RETRY_CLEANUP") == "1":
    _install()
