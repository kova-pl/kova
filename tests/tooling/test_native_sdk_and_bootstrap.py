"""Single entry point for the native SDK and bootstrap tooling tests."""

from __future__ import annotations

import unittest


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for module_name in (
        "tests.tooling.test_native_sdk_pack",
        "tests.tooling.test_bootstrap_lock",
        "tests.tooling.test_discover_kova_tests",
    ):
        suite.addTests(loader.loadTestsFromName(module_name))
    return suite


if __name__ == "__main__":
    unittest.main()
