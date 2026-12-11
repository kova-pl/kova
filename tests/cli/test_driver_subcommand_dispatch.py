"""Black-box checks for public and legacy external command names."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


@unittest.skipUnless(os.name == "posix", "requires executable shell scripts")
class ExternalDispatchTest(unittest.TestCase):
    def test_public_name_then_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for prefix in ("kova", "keel"):
                executable = directory / f"{prefix}-kov1513probe"
                executable.write_text(f"#!/bin/sh\nprintf '%s\\n' {prefix} \"$@\"\n")
                executable.chmod(0o755)
            env = os.environ.copy()
            env["KOVA_TOOL_PATH"] = tmp
            env.pop("KEEL_TOOL_PATH", None)
            def invoke():
                return subprocess.run([str(KOVA), "kov1513probe", "two words"],
                                      env=env, text=True, capture_output=True, check=True).stdout
            self.assertEqual(invoke(), "kova\ntwo words\n")
            (directory / "kova-kov1513probe").unlink()
            self.assertEqual(invoke(), "keel\ntwo words\n")

    def test_public_name_wins_across_path_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            for directory, prefix in ((first, "keel"), (second, "kova")):
                directory.mkdir()
                executable = directory / f"{prefix}-kov1513path"
                executable.write_text(f"#!/bin/sh\nprintf '%s\\n' {prefix} \"$@\"\n")
                executable.chmod(0o755)
            env = os.environ.copy()
            env.pop("KOVA_TOOL_PATH", None)
            env.pop("KEEL_TOOL_PATH", None)
            env["PATH"] = os.pathsep.join(map(str, (first, second)))
            command = [str(KOVA), "kov1513path", "--help"]
            result = subprocess.run(command, env=env, text=True, capture_output=True, check=True)
            self.assertEqual(result.stdout, "kova\n--help\n")

            (second / "kova-kov1513path").unlink()
            result = subprocess.run(command, env=env, text=True, capture_output=True, check=True)
            self.assertEqual(result.stdout, "keel\n--help\n")

            (first / "keel-kov1513path").unlink()
            result = subprocess.run(command, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 127)
            self.assertIn("install 'kova-kov1513path'", result.stderr)
            self.assertIn("'keel-kov1513path' is the legacy fallback", result.stderr)


if __name__ == "__main__":
    unittest.main()
