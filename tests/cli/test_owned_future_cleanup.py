"""Exercise live coroutine frames, not merely a stackless mode request."""
from itertools import product
import os
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
SOURCE = ROOT / "tests/v051_carriers/owned_cleanup.kova"
TRACE = re.compile(r"kova-frame event=(enter|pending|complete|destroy) "
                   r"handle=(0x[0-9a-f]+) header=(0x[0-9a-f]+) pc=(\d+) tid=(\d+)")


def check_frames(trace, minimum):
    live = set()
    completed = set()
    parked = {}
    resumed = 0
    for line in trace.splitlines():
        if not line.startswith("kova-frame"):
            continue
        row = TRACE.fullmatch(line)
        assert row, line
        event, handle, header, pc, _ = row.groups()
        if event == "enter":
            assert handle not in completed
            if handle in live:
                assert parked.pop(handle) == (header, pc)
                resumed += 1
            live.add(handle)
        elif event == "pending":
            assert handle in live and handle not in parked
            parked[handle] = (header, pc)
        elif event == "complete":
            assert handle not in parked
            live.remove(handle)
            completed.add(handle)
        else:
            completed.remove(handle)
    assert not live and not completed and not parked and resumed >= minimum


@pytest.mark.parametrize("level", [0, 2])
def test_owned_caller_and_callee_cleanup(tmp_path, level):
    exe = tmp_path / ("ownership.exe" if os.name == "nt" else "ownership")
    env = dict(os.environ, KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0",
               KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache"))
    build = subprocess.run([KOVA, "build", SOURCE, "--verify-llvm", "--coro-mode=stackless",
                            f"--opt={level}", "-o", exe], cwd=tmp_path,
                           env=env, capture_output=True, text=True, timeout=180)
    assert build.returncode == 0, build.stderr
    for local, capture, mode in product((True, False), (True, False), ("normal", "cancel", "early", "error")):
        settings = dict(env, KOVA_FRAME_TRACE="1", KOVA_TEST_LOCAL=str(int(local)),
                        KOVA_TEST_CAPTURE=str(int(capture)), KOVA_TEST_CANCEL=str(int(mode == "cancel")),
                        KOVA_TEST_ERROR=str(int(mode == "error")), KOVA_TEST_EARLY=str(int(mode == "early")))
        run = subprocess.run([exe], env=settings, text=True, capture_output=True, timeout=20)
        assert run.returncode == 42, (local, capture, mode, run.stdout, run.stderr[-800:])
        if mode == "early":
            assert run.stdout.splitlines() == ["early", "drop 7", "drop 42", "drained"]
        else:
            assert run.stdout.splitlines() == [
                "leaving", "left", *(["rollback"] if mode in ("cancel", "error") else []),
                "drop 42", "outer", *(["void canceled"] if mode == "cancel" else []), "drop 7", "drained",
            ]
        if capture:
            assert "kova-frame" not in run.stderr
        else:
            check_frames(run.stderr, {"early": 3, "error": 4}.get(mode, 5))
