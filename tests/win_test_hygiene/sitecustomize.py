"""Tolerate locked files during Windows CTest temporary directory cleanup."""

import os

if os.name == "nt" and os.environ.get("KOVA_WIN_TEMPDIR_TOLERANT") == "1":
    import tempfile
    from functools import wraps

    _original_init = tempfile.TemporaryDirectory.__init__

    @wraps(_original_init)
    def _init(self, *args, **kwargs):
        # The fourth positional argument is also ignore_cleanup_errors.
        if len(args) < 4:
            kwargs.setdefault("ignore_cleanup_errors", True)
        _original_init(self, *args, **kwargs)

    tempfile.TemporaryDirectory.__init__ = _init
