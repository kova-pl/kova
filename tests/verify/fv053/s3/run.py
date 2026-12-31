"""Exercise the Kova scheduler with independently timestamped solver processes."""
import os
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
KOVA = os.environ["KOVA_BIN"]

with tempfile.TemporaryDirectory() as tmp:
    subprocess.run([KOVA, "test", HERE / "dag_test.kova"], timeout=240, check=True)
    solver = Path(tmp) / "solver"
    solver.write_text("""#!/usr/bin/env python3
import sys, time
from pathlib import Path
job = int(sys.stdin.read().split('; ')[1].splitlines()[0])
if job >= 20:
    time.sleep(.65 if job == 26 else .1)
    print("sat")
    sys.exit()
if job == 12:
    print("unsat")
    print("unexpected diagnostic", file=sys.stderr)
    sys.exit()
if job == 10:
    print("unsat")
    print("sat")
    sys.exit()
if job == 11:
    print("unsat")
    print(" " * 4300000)
    sys.exit()
log = Path(__file__).with_name('events')
with log.open('a') as f:
    print(job, time.monotonic_ns(), *sys.argv[1:], file=f)
time.sleep(.08 if job < 3 else .04)
print('unsat' if job % 2 else 'sat')
with log.open('a') as f:
    print(job, time.monotonic_ns(), 'done', file=f)
""")
    solver.chmod(0o755)
    subprocess.run([KOVA, "test", HERE / "scheduler_test.kova"], timeout=240,
                   env=dict(os.environ, S3_SOLVER=str(solver)), check=True)
    events = (Path(tmp) / "events").read_text().splitlines()
    assert len(events) == 60
    for i, workers in enumerate((1, 4, 8)):
        active = peak = 0
        starts, ends = {}, {}
        for row in events[20*i:20*i+20]:
            job, when, *args = row.split()
            job = int(job)
            if args == ["done"]:
                active -= 1
                ends[job] = int(when)
            else:
                active += 1
                starts[job] = int(when)
                memory = 512 if job < 3 else 384 if job < 5 else 128
                assert f"-memory:{memory}" in args
                peak = max(peak, active)
        assert active == 0 and 1 <= peak <= workers
        if workers > 1:
            assert peak >= 2 and starts[5] < ends[2]

    model = Path(tmp) / "model"
    model.write_text("""#!/bin/sh
script=$(cat)
case "$script" in
  *extract*get-value*|*shrink*minimize*|*replay*assert*) sleep 1 ;;
  *diverge*assert*) echo unsat ;;
  *minimize*) echo sat; echo '((x #x01))' ;;
  *get-value*) echo sat; echo '((x #x80))' ;;
  *) echo sat ;;
esac
""")
    model.chmod(0o755)
    subprocess.run([KOVA, "test", HERE / "witness_test.kova"], timeout=240,
                   env=dict(os.environ, S3_MODEL=str(model)), check=True)
