"""Focused tests for the C4 coverage gate's native archive ordering."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "tests" / "coverage" / "test_c4_full_coverage_gate.py"


@unittest.skipUnless(os.name == "posix", "the coverage gate is POSIX-only")
class CoverageLinkerArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("test_c4_linker_archives", SOURCE)
        cls.subject = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.subject
        with patch.object(subprocess, "check_output", return_value="test-triple\n"):
            spec.loader.exec_module(cls.subject)

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def archive(self, name):
        path = self.work / name
        path.write_bytes(b"!<arch>\n")
        return path

    def test_linux_groups_runtime_and_kova_core(self):
        runtime = self.archive("libkeel_rt.a")
        core = self.archive("libkova_rt_core.a")

        arguments = self.subject.coverage_link_archives(self.work, platform="linux")

        self.assertEqual(
            arguments,
            [
                "-Wl,--start-group",
                str(runtime.resolve()),
                str(core.resolve()),
                "-Wl,--end-group",
            ],
        )

    def test_darwin_keeps_plain_archive_order(self):
        runtime = self.archive("libkeel_rt.a")
        core = self.archive("libkova_rt_core.a")

        arguments = self.subject.coverage_link_archives(self.work, platform="darwin")

        self.assertEqual(arguments, [str(runtime.resolve()), str(core.resolve())])

    def test_missing_kova_core_keeps_runtime_only(self):
        runtime = self.archive("libkeel_rt.a")

        arguments = self.subject.coverage_link_archives(self.work, platform="linux")

        self.assertEqual(arguments, [str(runtime.resolve())])


if __name__ == "__main__":
    unittest.main()
