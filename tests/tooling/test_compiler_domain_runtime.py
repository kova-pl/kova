"""Exercise compiler domain handles in real native programs.

Run with KOVA_BIN=build/kova python3 tests/tooling/test_compiler_domain_runtime.py
from a checkout with a matching Stage-1 compiler and runtime.
"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().with_name("domain_runtime")
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class CompilerDomainRuntime(unittest.TestCase):
    def run_native(self, name, opt):
        source = FIXTURES / f"{name}.kova"
        with tempfile.TemporaryDirectory() as work:
            binary = Path(work) / ("probe.exe" if os.name == "nt" else "probe")
            env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                       KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
                       KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0",
                       KEEL_GLOBAL_CACHE_DIR=str(Path(work) / "cache"))
            env.pop("KOVA_PIR_PIPELINE", None)
            build = subprocess.run(
                [KOVA, "build", source, f"--opt={opt}", "--backend=llvm", "--verify-llvm",
                 "-o", binary],
                env=env, cwd=ROOT, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            return subprocess.run([binary], cwd=work, capture_output=True, text=True, timeout=30)

    def test_aliases_growth_and_retirement(self):
        for name in ("map_order", "map_collisions", "vec_alias", "bytes_alias", "bytes_lifetime"):
            for opt in (0, 2):
                with self.subTest(name=name, opt=opt):
                    run = self.run_native(name, opt)
                    self.assertEqual(run.returncode, 42, run.stdout + run.stderr)

    def test_mutation_during_sort_is_rejected(self):
        for opt in (0, 2):
            with self.subTest(opt=opt):
                run = self.run_native("vec_reentry", opt)
                self.assertEqual(run.returncode, 101, run.stdout + run.stderr)
                self.assertIn("collection mutation while iterator is pinned", run.stderr)


if __name__ == "__main__":
    unittest.main()
