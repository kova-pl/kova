"""Ensure the pure-Kova obsd entry point does not retain compiler-only FFI refs."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def resolve_kova() -> str | None:
    configured = os.environ.get("KOVA_BIN")
    if configured and Path(configured).is_file():
        return configured
    for candidate in (ROOT / "build" / "kova", ROOT / "build" / "kova-stage3"):
        if candidate.is_file():
            return str(candidate)
    return None


@unittest.skipUnless(resolve_kova(), "set KOVA_BIN or build build/kova")
class ObsdLlvmBridgeReachability(unittest.TestCase):
    def test_obsd_archive_has_no_llvm_bridge_undefined_symbols(self) -> None:
        nm = shutil.which("llvm-nm") or shutil.which("nm")
        if nm is None:
            self.skipTest("llvm-nm or nm is required")

        with tempfile.TemporaryDirectory(prefix="obsd-bridge-reachability-") as temp:
            work = Path(temp)
            env = {
                **os.environ,
                "KEEL_SOURCE_ROOT": str(ROOT),
                "KOVA_STD_DIR": str(ROOT / "std"),
                "KEEL_STD_DIR": str(ROOT / "std"),
                "KEEL_NO_CACHE": "1",
                "KEEL_CGU_CACHE": "0",
                "KEEL_FRONTEND_CACHE": "0",
                "KOVA_PRUNE_REACHABLE": "1",
            }
            for mode, optimization in (("release", "--release"), ("opt0", "--opt=0")):
                with self.subTest(mode=mode):
                    archive = work / f"obsd-{mode}.{'lib' if os.name == 'nt' else 'a'}"
                    output = work / f"obsd-{mode}{'.exe' if os.name == 'nt' else ''}"
                    log_path = work / f"build-{mode}.log"
                    command = [
                        resolve_kova(),
                        "build",
                        "compiler/obsd_main.kova",
                        optimization,
                        f"--keep-obj={archive}",
                        "-o",
                        str(output),
                    ]
                    with log_path.open("w") as log:
                        result = subprocess.run(
                            command,
                            cwd=ROOT,
                            env=env,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            timeout=300,
                        )

                    self.assertTrue(archive.is_file(), log_path.read_text(errors="replace"))
                    symbols = subprocess.run(
                        [nm, "-u", str(archive)],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout.splitlines()
                    bridge_refs = [line for line in symbols if "keel_llvm_bridge" in line]
                    log_text = log_path.read_text(errors="replace")
                    self.assertEqual([], bridge_refs, log_text)
                    if result.returncode != 0 and "keel_obs_uds_" not in log_text:
                        self.fail(log_text)


if __name__ == "__main__":
    unittest.main()
