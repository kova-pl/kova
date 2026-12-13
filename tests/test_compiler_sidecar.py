"""Exercise compiler staging without a toolchain build."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from migrated_l3.compiler_sidecar import stage_distribution_compiler, stage_shared_bridge


class CompilerSidecarTest(unittest.TestCase):
    def test_build_root_and_adjacent_priority(self):
        for platform, library in (("darwin", "libkeel_llvm_bridge.dylib"),
                                  ("win32", "keel_llvm_bridge.dll"),
                                  ("linux", "libkeel_llvm_bridge.so")):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory, \
                    patch("sys.platform", platform):
                root = Path(directory)
                compiler = root / "build" / "self-hosted-bin" / "kova"
                compiler.parent.mkdir(parents=True)
                compiler.write_bytes(b"compiler")
                (root / "build" / library).write_bytes(b"build root")
                bridge = stage_shared_bridge(compiler, root / "probe")
                self.assertEqual(bridge, root / library)
                self.assertEqual(bridge.read_bytes(), b"build root")
                staged = stage_distribution_compiler(compiler, root / "dist")
                self.assertEqual(staged.read_bytes(), b"compiler")
                self.assertEqual(staged.with_name(library).read_bytes(), b"build root")
                compiler.with_name(library).write_bytes(b"adjacent")
                stage_shared_bridge(compiler, staged)
                self.assertEqual(staged.with_name(library).read_bytes(), b"adjacent")
