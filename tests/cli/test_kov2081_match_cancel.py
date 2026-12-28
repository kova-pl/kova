"""Reuse the reactor and cancellation handshake of the owned-frame suite."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]


class MatchCancellation(unittest.TestCase):
    optimization = "--opt=0"

    def test_selected_arm_survives_parking(self):
        harness = (ROOT / "tests/v051_carriers/owned_cleanup.kova").read_text()
        # Keep the real four-wait cancellation handshake in the caller.
        # The arm drops 8 then 9. An exit in the guard drops the intact pair
        # in reverse declaration order, before the untouched primary.
        start = harness.index("fn outer(")
        end = harness.index("fn main()", start)
        source = harness[:start] + """
enum Pending { Both(Token, Token) }

fn predicate(fail: bool) -> Result[bool, i64] {
    if fail { return Err(19) }
    return Ok(true)
}

fn run_arm(ready: i64, reactor: i64, cancel: bool, failure: bool, early: bool,
           guard_error: bool, guard_return: bool, move primary: Token) -> Result[void, i64] {
    let pending = Pending.Both(Token { id: 8 }, Token { id: 9 })
    match move pending {
        Pending.Both(move skipped, _) if skipped.id == 0 => assert(false),
        Pending.Both(move selected, _) if {
            if guard_return { return Err(20) }
            predicate(guard_error)?
        } => {
            let rest = Token { id: 7 }
            for i in 0..3 {
                assert_eq(unsafe { keel_io_reactor_sleep_ns(reactor, 1000000) }, 0)
                assert_eq(primary.id, 42)
            }
            if early { return Ok(void) }
            leaf(ready, reactor, cancel, failure, move primary)?
            assert_eq(rest.id, 7)
            assert_eq(selected.id, 8)
        },
        _ => assert(false),
    }
    return Ok(void)
}

fn outer(ready: i64, reactor: i64, cancel: bool, failure: bool, early: bool, move primary: Token) {
    let guard_error = (env_get("KOVA_TEST_GUARD_ERROR") ?? "") == "1"
    let guard_return = (env_get("KOVA_TEST_GUARD_RETURN") ?? "") == "1"
    let status = run_arm(ready, reactor, cancel, failure, early, guard_error, guard_return, move primary)
    match status {
        Ok(_) => assert(!cancel && !failure && !guard_error && !guard_return),
        Err(code) => assert_eq(code, if guard_error { 19 } else if guard_return { 20 } else if failure { 17 } else { 4 }),
    }
}

""" + harness[end:]
        with TemporaryDirectory(prefix="kov2081-cancel-") as tmp:
            path = Path(tmp) / "match_cancel.kova"
            path.write_text(source)
            exe = Path(tmp) / "match_cancel"
            # Owned task submission parks in the reactor. The harness waits
            # for the ready signal and a timed-out join before cancellation.
            env = dict(os.environ, KOVA_TEST_CAPTURE="1",
                       KOVA_TEST_LOCAL="1")
            subprocess.run([Path(os.environ["KOVA_BIN"]).resolve(), "build", path,
                            "--verify-llvm", "--coro-mode=stackless", self.optimization, "-o", exe],
                           cwd=tmp, check=True, timeout=180)
            for mode, expected in {
                "normal": [42, 7, 8, 9],
                "cancel": [42, 7, 8, 9],
                "error": [42, 7, 8, 9],
                "early": [7, 8, 9, 42],
                "guard_error": [9, 8, 42],
                "guard_return": [9, 8, 42],
            }.items():
                with self.subTest(mode=mode):
                    env.update(KOVA_TEST_ERROR=str(int(mode == "error")),
                               KOVA_TEST_GUARD_ERROR=str(int(mode == "guard_error")),
                               KOVA_TEST_GUARD_RETURN=str(int(mode == "guard_return")),
                               KOVA_TEST_EARLY=str(int(mode == "early")),
                               KOVA_TEST_CANCEL=str(int(mode == "cancel")))
                    run = subprocess.run([exe], cwd=tmp, env=env, text=True,
                                         capture_output=True, timeout=20)
                    self.assertEqual(run.returncode, 42, (run.stdout, run.stderr[-1200:]))
                    lines = run.stdout.splitlines()
                    self.assertEqual("rollback" in lines, mode in ("cancel", "error"))
                    self.assertEqual("left" in lines, mode in ("normal", "cancel", "error"))
                    self.assertEqual(lines[-1], "drained")
                    self.assertEqual([line for line in lines if line.startswith("drop ")],
                                     [f"drop {i}" for i in expected])
