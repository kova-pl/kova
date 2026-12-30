#!/usr/bin/env python3
"""Build standalone local fixtures and specialize only their executor bindings."""
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[3]
KOVA = os.environ.get("KOVA", "/private/tmp/wt-kova-052/052-preview/build-052-preview/kova")
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
CORPUS = Path(__file__).parent / "corpus"
EXPECTED = {
    1: "wake parked=1,0 drops=1 active=0\ncancel parked=1,0 drops=1 active=0",
    2: ("pre parent_cancel=1 drop_leases=2 remaining=1 admitted=0 completed=0 active=0\n"
        "post parent_cancel=1 drop_leases=2 remaining=1 admitted=1 completed=1 active=0"),
    3: "target=1 outstanding=2 notices=2 settled=1 old=0 current=0",
    4: "saturated=3 rejected=1 drops=1,2 held=2 active=0",
    5: "generation=17 progress=1,2",
    6: "stale=rejected generation=8 revision=2 target=3",
}


def run(args, cwd=ROOT, expected=0):
    with tempfile.TemporaryFile(mode="w+") as log:
        p = subprocess.run(args, cwd=cwd, env=ENV, stdout=log,
                           stderr=subprocess.STDOUT, timeout=270)
        log.seek(0)
        output = log.read()
    if p.returncode != expected:
        raise AssertionError(f"{args}: exit {p.returncode}, expected {expected}\n" +
                             "\n".join(output.splitlines()[-80:]))
    return output


def specialize(source, case, backend):
    def change(old, new):
        nonlocal source
        if old not in source:
            raise ValueError(f"missing {backend} binding for {old}")
        source = source.replace(old, new)

    if backend == "pool":
        if case == 5:
            change("TaskMgr.local(2)", "TaskMgr.isolated(2, 3)")
            change("let pool = false", "let pool = true")
            return source
        change("TaskMgr.local(", "TaskMgr.isolated(1, ")
    elif backend == "TPC":
        change("import std.task.{TaskMgr}", "import std.task.{ShardGroup, ShardConfig}")
        change("let tasks = TaskMgr.local(2)\n    defer tasks.destroy()",
               "let Some(tasks) = ShardGroup.start(ShardConfig { shards: 2, capacity: 8, "
               "strict_affinity: false }) else { assert(false); return }")
        change("tasks.spawn(", "tasks.submit_to(0, ")
        change("assert(tasks.join(Deadline.none()))", "tasks.shutdown()\n    assert(tasks.join())")
        if case == 5:
            change("let _ = tasks.pump(1)", "")
    return source


def check_pool_diagnostics(trace, row):
    # Deliberately holding the two workers can trip the carrier watchdog.
    warning = re.compile(r"keel: carrier stalled for [0-9]+ ns; consider TaskMgr\.offload_cpu")
    lines = trace.splitlines()
    diagnostics = [line for line in lines if warning.fullmatch(line)]
    if diagnostics:
        row["diagnostics"] = diagnostics
    return "\n".join(line for line in lines if not warning.fullmatch(line))


def matrix():
    rows = []
    with tempfile.TemporaryDirectory(prefix="g11-diff-") as tmp:
        for case, expected in EXPECTED.items():
            path, = CORPUS.glob(f"f{case}_*.kova")
            for backend in ("local", "pool", "TPC"):
                for opt in ("-O0", "-O2"):
                    row = dict(case=f"F{case}", backend=backend, opt=opt)
                    rows.append(row)
                    if backend == "TPC" and case in (1, 2, 4):
                        row.update(status="skip", classification="unsupported",
                                   reason="ShardGroup exposes no owned bounded TaskMgr for scope cancellation")
                        continue
                    stem = Path(tmp) / f"f{case}_{backend}_{opt[1:]}"
                    src = stem.with_suffix(".kova")
                    src.write_text(specialize(path.read_text(), case, backend))
                    run([KOVA, "build", src, opt, "-o", stem])
                    trace = run([stem], tmp).strip()
                    oracle = expected
                    if case == 5:
                        if backend == "pool":
                            trace = check_pool_diagnostics(trace, row)
                        ids = re.fullmatch(r"(.+) carriers=([1-9][0-9]*),([1-9][0-9]*)", trace)
                        if not ids or (ids[2] != ids[3]) != (backend == "pool"):
                            raise AssertionError(f"{row}: invalid carrier trace {trace!r}")
                        row["carrier_ids"] = [int(ids[2]), int(ids[3])]
                        oracle += f" carriers={ids[2]},{ids[3]}"
                    if trace != oracle:
                        raise AssertionError(f"{row}: unexpected trace {trace!r}")
                    row.update(status="pass", classification="measured", trace=trace)
    return rows


if __name__ == "__main__":
    print(json.dumps(matrix(), indent=2))
