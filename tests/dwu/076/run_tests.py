#!/usr/bin/env python3
"""DWU 076 acceptance runner for registry lock, trust, and offline replay."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
for path in (REPO_ROOT, TEST_DIR):
    value = str(path)
    if value not in sys.path:
        sys.path.insert(0, value)


def main() -> int:
    suite = unittest.defaultTestLoader.discover(
        str(TEST_DIR),
        pattern="test_*.py",
        top_level_dir=str(TEST_DIR),
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
