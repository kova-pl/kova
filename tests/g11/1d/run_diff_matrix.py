#!/usr/bin/env python3
"""Build standalone local fixtures and specialize only their executor bindings."""
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[3]
KOVA = os.environ.get("KOVA_BIN") or os.environ.get("KOVA", str(ROOT / "build-052-preview/kova"))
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


def build_f5(src, opt, stem, row):
    obj = stem.with_suffix(".o")
    blob = stem.with_suffix(".cbpir")
    run([KOVA, "build", src, opt, "--emit-cbpir", blob, "--emit-obj", "-o", obj])
    report = json.loads(run([KOVA, "inspect", "--progress", blob]))
    point, = (p for p in report["points"] if p["name"] == "progress_step" and p["instruction"] == -1)
    migrate, = (p for p in report["predicates"] if p["kind"] == "Migrate")
    if (report["schema"] != "kova.progress/1" or point["caps"] != 15 or point["effects"] != 0
            or migrate != dict(kind="Migrate", bit=4, mvs_required=7, guard_required=7)):
        raise AssertionError((point, migrate))
    row.update(point=point, migrate=migrate)
    # Opt into Lane 1B without changing the default runtime archive.
    metered = Path(KOVA).resolve().with_name("metered_stackless.o")
    link = json.loads(run([KOVA, "print-link-args", "--json"]))["args"]
    run([os.environ.get("CC", "cc"), "-std=gnu11", "-Iruntime/native", "-Iruntime/abi/include",
         f"-DF5_CAPS={point['caps']}", CORPUS.parent / "f5_meter.c", obj, metered, *link, "-o", stem])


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
                    if case == 5:
                        build_f5(src, opt, stem, row)
                    else:
                        run([KOVA, "build", src, opt, "-o", stem])
                    trace = run([stem], tmp).strip()
                    oracle = expected
                    if case == 5:
                        if backend == "pool":
                            trace = check_pool_diagnostics(trace, row)
                        ids = re.fullmatch(
                            r"(.+) carriers=([1-9][0-9]*),([1-9][0-9]*) task=([0-9]+) caps=([0-9]+)"
                            r" cpu_ns=([0-9]+) parked_ns=([0-9]+) ready_ns=([0-9]+)", trace)
                        if not ids or (ids[2] != ids[3]) != (backend == "pool"):
                            raise AssertionError(f"{row}: invalid carrier trace {trace!r}")
                        row["carrier_ids"] = [int(ids[2]), int(ids[3])]
                        row["sidecar"] = dict(task_id=int(ids[4]), caps=int(ids[5]), cpu_ns=int(ids[6]),
                                              parked_ns=int(ids[7]), ready_ns=int(ids[8]))
                        oracle += f" carriers={ids[2]},{ids[3]} task=17 caps={row['point']['caps']}"
                        oracle += f" cpu_ns={ids[6]} parked_ns={ids[7]} ready_ns={ids[8]}"
                    if trace != oracle:
                        raise AssertionError(f"{row}: unexpected trace {trace!r}")
                    row.update(status="pass", classification="measured", trace=trace)
    return rows


if __name__ == "__main__":
    print(json.dumps(matrix(), indent=2))
