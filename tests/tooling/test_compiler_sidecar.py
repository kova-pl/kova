"""Check shared bridge lookup when relocating a compiler."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.migrated_l3.compiler_sidecar import stage_shared_bridge


class CompilerSidecarTests(unittest.TestCase):
    @patch("sys.platform", "darwin")
    def test_build_root_fallback_and_adjacent_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compiler = root / "self-hosted-bin" / "kova"
            executable = root / "bin" / "kova"
            compiler.parent.mkdir()
            executable.parent.mkdir()
            name = "libkeel_llvm_bridge.dylib"
            destination = executable.with_name(name)

            self.assertIsNone(stage_shared_bridge(compiler, executable))
            (root / name).write_bytes(b"build root")
            self.assertEqual(stage_shared_bridge(compiler, executable), destination)
            self.assertEqual(destination.read_bytes(), b"build root")

            compiler.with_name(name).write_bytes(b"adjacent")
            self.assertEqual(stage_shared_bridge(compiler, executable), destination)
            self.assertEqual(destination.read_bytes(), b"adjacent")
