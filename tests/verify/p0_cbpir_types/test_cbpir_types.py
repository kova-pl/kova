import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel" / "kova")).resolve()


class TypedCbpirTests(unittest.TestCase):
    def run_fixture(self, name, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / name
            env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_NO_CACHE="1")
            if "--coro-mode=stackless" in flags:
                ir = subprocess.run(
                    [KOVA, "check", *flags, HERE / f"{name}.kova", "--emit-llvm"],
                    cwd=ROOT, env=env, timeout=240, encoding="utf-8",
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(ir.returncode, 0, ir.stderr)
                self.assertIn("exercise$sl_resume", ir.stdout)
            for command in (
                [KOVA, "build", *flags, HERE / f"{name}.kova", "-o", exe],
                [exe],
            ):
                result = subprocess.run(
                    command, cwd=ROOT, env=env, timeout=240, encoding="utf-8",
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_same_name_result_arms(self):
        self.run_fixture("same_name", "--coro-mode=stackless", "--release")

    def test_reassign_slice_pointer(self):
        self.run_fixture("reassign")

    def test_typed_pool(self):
        self.run_fixture("typed_pool")
