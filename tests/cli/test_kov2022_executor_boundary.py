"""Ordinary-package executor boundary checks for KOV-2022."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(sys.argv.pop(1)).resolve() if len(sys.argv) > 1 else Path(os.environ["KOVA_BIN"]).resolve()


class Kov2022ExecutorBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="kov2022-")
        cls.ws = Path(cls.temp.name) / "ws"
        shutil.copytree(ROOT / "tests/fixtures/kov1994", cls.ws)
        shutil.copyfile(ROOT / "tests/fixtures/kov2022/executor_probe.kova", cls.ws / "src/main.kova")
        env = os.environ.copy()
        env.update(KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                   KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"))
        rsp = KOVA.with_name("keel_backend_libs.rsp")
        if rsp.is_file():
            env.setdefault("KEEL_BACKEND_RSP", str(rsp))
        exe = cls.ws / ("probe.exe" if os.name == "nt" else "probe")
        subprocess.run([str(KOVA), "build", ".", "--opt=0", "-o", str(exe)],
                       cwd=cls.ws, env=env, check=True, capture_output=True, text=True, timeout=240)
        cls.runs = []
        for _ in range(2):
            run = subprocess.run([str(exe)], cwd=cls.ws, env=env, check=True,
                                 capture_output=True, text=True, timeout=60)
            cls.runs.append([json.loads(line.removeprefix("KOV2022 "))
                             for line in run.stdout.splitlines() if line.startswith("KOV2022 ")])

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_ordinary_package_three_policies(self):
        for run in self.runs:
            pairs = [(r.get("policy"), r["case"]) for r in run if "policy" in r]
            self.assertCountEqual(pairs, [(p, c) for p in ("local_pump", "thread_pool", "deterministic")
                                          for c in ("publish", "cancel", "failure", "close")])

    def test_deterministic_replay(self):
        orders = [[r["order"] for r in run if r["case"] == "deterministic"] for run in self.runs]
        self.assertEqual(orders[0], orders[1])
        self.assertEqual(len(orders[0]), 1)
        self.assertCountEqual(orders[0][0], [1, 2])

    def test_policy_lifecycle_equivalence(self):
        for run in self.runs:
            for case in ("publish", "cancel", "failure", "close"):
                results = [{k: v for k, v in r.items() if k != "policy"}
                           for r in run if r["case"] == case]
                self.assertEqual(len(results), 3)
                self.assertTrue(all(r == results[0] for r in results))


if __name__ == "__main__":
    unittest.main()
