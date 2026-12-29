import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(os.environ.get("KOVA_SOURCE_ROOT", Path(__file__).resolve().parents[3])).resolve()
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel" / "kova")).resolve()
STD = Path(os.environ.get("KOVA_STD_DIR", ROOT / "std")).resolve()


class KovaCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="arch1-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        self.env.update(KOVA_STD_DIR=str(STD), KOVA_SOURCE_ROOT=str(ROOT),
                        KOVA_CACHE_DIR=str(self.root / "cache"))

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def invoke(self, *args, expect=0):
        result = subprocess.run(args, cwd=self.root, env=self.env, capture_output=True,
                                encoding="utf-8", timeout=240)
        if expect is not None:
            self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        return result
