"""Native flight recorder selection across warm object and link caches."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class KovaObsModes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kova_obs_")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.src = self.work / "main.kova"
        self.src.write_text('fn main() { println("ok") }\n', encoding="utf-8")
        self.exe = self.work / "app"

    def compile_sample(self, *flags):
        return subprocess.run(
            [KOVA, "build", "--global-cache-dir", self.work / "cache",
             *flags, self.src, "-o", self.exe],
            env=dict(os.environ, KOVA_ZERO_KIR_TRACE="1", KOVA_LOCAL_CACHE_DIR=str(self.work / "local")),
            capture_output=True, text=True, timeout=240,
        )

    def test_invalid_mode(self):
        result = self.compile_sample("--obs=bogus")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid value for --obs", result.stderr)
        self.assertFalse(self.exe.exists())

    def test_warm_cache_and_symbols(self):
        for mode in ("lite", None, "off", "train", "lite"):
            with self.subTest(mode=mode):
                result = self.compile_sample(*([f"--obs={mode}"] if mode else []))
                self.assertEqual(result.returncode, 0, result.stderr)
                if mode is None:
                    self.assertIn("cas_misses=0", result.stderr)
                elif mode in ("off", "train"):
                    self.assertRegex(result.stderr, r"cas_misses=[1-9]")
                symbols = subprocess.check_output(["nm", self.exe], text=True, timeout=240)
                if mode == "off":
                    self.assertNotRegex(symbols, r"kova_obs_ring|kova_obs_emit_slot|kova_obs_local")
                else:
                    self.assertIn("kova_obs_ring_freeze", symbols)
                    self.assertIn("kova_obs_emit_slot", symbols)
                self.assertEqual(subprocess.check_output([self.exe], text=True, timeout=240), "ok\n")

    def test_optimized_link(self):
        for mode in ("lite", "off"):
            result = self.compile_sample("-O2", f"--obs={mode}")
            self.assertEqual(result.returncode, 0, result.stderr)
            symbols = subprocess.check_output(["nm", self.exe], text=True, timeout=240)
            self.assertEqual("kova_obs_emit_slot" in symbols, mode == "lite")
