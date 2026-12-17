"""Focused tests for the mTLS fixture's native archive ordering."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "tests" / "migrated_l3" / "test_obsd_mtls.py"


@unittest.skipUnless(os.name == "posix", "the mTLS fixture is POSIX-only")
class ObservationLinkerArgumentsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("test_obsd_mtls_linker_arguments", SOURCE)
        cls.subject = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.subject
        spec.loader.exec_module(cls.subject)

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def archive(self, name):
        path = self.work / name
        path.write_bytes(b"!<arch>\n")
        return path

    def test_linux_groups_all_mutually_dependent_archives(self):
        stub = self.archive("libkeel_rt_obs_stub.a")
        core = self.archive("libkova_rt_core.a")
        runtime = self.archive("libkeel_rt.a")

        arguments = self.subject.observation_link_arguments(stub, platform="linux")

        self.assertEqual(
            arguments,
            [
                "-Wl,--start-group",
                stub.resolve(),
                core.resolve(),
                runtime.resolve(),
                "-Wl,--end-group",
            ],
        )

    def test_linux_does_not_group_the_runtime_with_itself(self):
        runtime = self.archive("libkeel_rt.a")
        core = self.archive("libkova_rt_core.a")

        arguments = self.subject.observation_link_arguments(runtime, platform="linux")

        self.assertEqual(
            arguments,
            ["-Wl,--start-group", runtime.resolve(), core.resolve(), "-Wl,--end-group"],
        )

    def test_darwin_keeps_plain_archive_order(self):
        stub = self.archive("libkeel_rt_obs_stub.a")
        core = self.archive("libkova_rt_core.a")
        runtime = self.archive("libkeel_rt.a")

        arguments = self.subject.observation_link_arguments(stub, platform="darwin")

        self.assertEqual(arguments, [stub.resolve(), core.resolve(), runtime.resolve()])

    def test_darwin_keeps_two_archives_without_native_runtime(self):
        stub = self.archive("libkeel_rt_obs_stub.a")
        core = self.archive("libkova_rt_core.a")

        arguments = self.subject.observation_link_arguments(stub, platform="darwin")

        self.assertEqual(arguments, [stub.resolve(), core.resolve()])

    def test_missing_kova_core_keeps_stub_only(self):
        stub = self.archive("libkeel_rt_obs_stub.a")

        arguments = self.subject.observation_link_arguments(stub, platform="linux")

        self.assertEqual(arguments, [stub.resolve()])


if __name__ == "__main__":
    unittest.main()
