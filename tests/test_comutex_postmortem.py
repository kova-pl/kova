"""Inspect public CoMutex ownership, wait registration, and cancellation on Linux."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]


def wait_for_digest(child, inspector, flight_dir, matches):
    deadline = time.monotonic() + 10
    digest = None
    while time.monotonic() < deadline:
        assert child.poll() is None, child.returncode
        paths = list(flight_dir.glob(f"flight-{child.pid}-*.shm"))
        if paths:
            digest = json.loads(subprocess.check_output([inspector, paths[0]], timeout=5))
            if digest["completeness_contract"].get("seqlock_consistent") and matches(digest):
                return paths[0]
        time.sleep(0.02)
    raise AssertionError(digest)


def main(kova, cc="cc"):
    with tempfile.TemporaryDirectory(prefix="comutex-postmortem-") as tmp:
        work = Path(tmp)
        inspector = work / "kova_inspect"
        program = work / "comutex"
        subprocess.run(
            [cc, "-std=c11", "-D_GNU_SOURCE", "-O2", f"-I{ROOT / 'runtime/abi/include'}",
             ROOT / "cmd/kova_inspect/kova_inspect_linux.c", "-o", inspector],
            check=True, timeout=30,
        )
        subprocess.run(
            [kova, "build", ROOT / "tests/fixtures/runtime_vthread/comutex_postmortem.keel", "-o", program],
            cwd=ROOT, check=True, timeout=90,
        )
        env = {**os.environ, "XDG_RUNTIME_DIR": str(work), "KEEL_OBS_FLIGHT_RECORDER": "1"}
        flight_dir = work / "kova" / str(os.geteuid())
        with subprocess.Popen([program], stdin=subprocess.PIPE, env=env) as child:
            try:
                flight = wait_for_digest(
                    child, inspector, flight_dir,
                    lambda d: d["verdict"] == "deadlock_cycle_detected" and d["deadlock_cycle_len"] == 2
                    and d["completeness_contract"]["attribution_permitted"],
                )
                child.stdin.write(b"\n")
                child.stdin.flush()
                wait_for_digest(
                    child, inspector, flight_dir,
                    lambda d: d["deadlock_cycle_len"] == 0
                    and d["completeness_contract"]["has_lock_owner_table"],
                )
                child.communicate(input=b"\n", timeout=10)
                assert child.returncode == 0, child.returncode
                released = json.loads(subprocess.check_output([inspector, flight], timeout=5))
                assert released["completeness_contract"]["seqlock_consistent"], released
                assert not released["completeness_contract"]["has_lock_owner_table"], released
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)


if __name__ == "__main__":
    main(*sys.argv[1:])
