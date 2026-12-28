"""Verify event order, retaining actual carrier IDs in the CTest log."""

from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT / "tests/fixtures/manager_flow"
POLICY = """outer allocated
admit 2 size 8
admit 1 size 8
commit 1
commit 2
normal restored
admit 2 size 16
admit 1 size 16
veto 1
veto 2
propagate error
error restored
storage retired"""
TASKS = r"""scoped deadline
ordinary child inherited deadline
offload returned 37
carrier changes [0-9]+
timer resumed [1-9][0-9]* [1-9][0-9]*
explicit deadline
cancel requested
canceled last read 42
child restored
parent drained"""


def trace(compiler, case, pattern, *options):
    result = subprocess.run([compiler, "run", "--opt=0", *options, FLOW / case / "main.kova"],
                            cwd=ROOT, capture_output=True, text=True, timeout=80)
    print(result.stdout, end="")
    if result.returncode or not re.fullmatch(pattern, result.stdout.rstrip("\n")):
        raise AssertionError((case, result.returncode, result.stdout, result.stderr))


if __name__ == "__main__":
    binary = Path(sys.argv[1]).resolve()
    trace(binary, "tasks", TASKS, "--coro-mode=stackless")
    trace(binary, "scoped", POLICY)
