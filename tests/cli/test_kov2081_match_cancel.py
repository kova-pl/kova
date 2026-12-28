"""Reuse the reactor and cancellation handshake of the owned-frame suite."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]


class MatchCancellation(unittest.TestCase):
    def test_selected_arm_survives_parking(self):
        harness = (ROOT / "tests/v051_carriers/owned_cleanup.kova").read_text()
        # Keep the original four-wait handshake. Token 8 belongs to the arm
        # throughout the nested call, including cancellation and early exit.
        start = harness.index("    let rest = Token")
        end = harness.index("\n}", start)
        source = harness[:start] + """
    let pending: Option[Token] = Some(Token { id: 8 })
    match pending {
        Some(move skipped) if skipped.id == 0 => assert(false),
        Some(move selected) if selected.id == 8 => {
""" + harness[start:end] + """
            assert_eq(selected.id, 8)
        },
        _ => assert(false),
    }
""" + harness[end:]
        with TemporaryDirectory(prefix="kov2081-cancel-") as tmp:
            path = Path(tmp) / "match_cancel.kova"
            path.write_text(source)
            exe = Path(tmp) / "match_cancel"
            # Owned task submission parks in the reactor. The harness waits
            # for the ready signal and a timed-out join before cancellation.
            env = dict(os.environ, KOVA_TEST_CAPTURE="1",
                       KOVA_TEST_LOCAL="1", KOVA_TEST_ERROR="0")
            subprocess.run([Path(os.environ["KOVA_BIN"]).resolve(), "build", path,
                            "--verify-llvm", "--coro-mode=stackless", "--opt=0", "-o", exe],
                           cwd=tmp, check=True, timeout=180)
            for mode in ("normal", "cancel", "early"):
                with self.subTest(mode=mode):
                    env.update(KOVA_TEST_EARLY=str(int(mode == "early")),
                               KOVA_TEST_CANCEL=str(int(mode == "cancel")))
                    run = subprocess.run([exe], cwd=tmp, env=env, text=True,
                                         capture_output=True, timeout=20)
                    self.assertEqual(run.returncode, 42, (run.stdout, run.stderr[-1200:]))
                    lines = run.stdout.splitlines()
                    self.assertEqual("rollback" in lines, mode == "cancel")
                    self.assertEqual("left" in lines, mode != "early")
                    self.assertEqual(lines[-1], "drained")
                    expected = [7, 8, 42] if mode == "early" else [42, 7, 8]
                    self.assertEqual([line for line in lines if line.startswith("drop ")],
                                     [f"drop {i}" for i in expected])
