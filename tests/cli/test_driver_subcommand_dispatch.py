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


if __name__ == "__main__":
    unittest.main()
