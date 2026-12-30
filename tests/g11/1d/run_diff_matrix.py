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


def _add_tpc_yield(source):
    lines = source.splitlines(keepends=True)
    last_import = max(i for i, line in enumerate(lines) if line.startswith("import "))
    lines.insert(last_import + 1, 'extern "C" fn keel_coro_yield() -> void\n')
    return "".join(lines)


def specialize_tpc_scope(source, case):
    def change(old, new):
        nonlocal source
        if old not in source:
            raise ValueError(f"missing TPC scope binding for {old}")
        source = source.replace(old, new)

    if case == 1:
        change("import std.task.{TaskMgr, TaskScope, LimitMgr}",
               "import std.task.{ShardGroup, ShardConfig}")
        change(
            "// TaskMgr is one manager word on this ABI. Snapshot word 3 is parked_depth.\n"
            "fn parked(mgr: TaskMgr) -> i64 {\n"
            "    let mut owner = mgr\n"
            "    let mut raw: [7]i64 = [0; 7]\n"
            "    unsafe {\n"
            "        let word = *ptr.from_addr[*const i64](builtin.addr(builtin.stack_addr(owner)))\n"
            "        keel_vthread_pressure_snapshot(word, builtin.addr(builtin.stack_addr(raw)))\n"
            "    }\n"
            "    return raw[3]\n"
            "}",
            "// Snapshot word 3 is parked_depth for the shard-local manager.\n"
            "fn parked(manager: i64) -> i64 {\n"
            "    let mut raw: [7]i64 = [0; 7]\n"
            "    unsafe {\n"
            "        keel_vthread_pressure_snapshot(manager, builtin.addr(builtin.stack_addr(raw)))\n"
            "    }\n"
            "    return raw[3]\n"
            "}",
        )
        change("    let mgr = TaskMgr.local(1)\n    defer mgr.destroy()\n",
               "    let manager = ShardGroup.local_manager_handle()\n"
               "    assert(manager != 0)\n")
        change(
            "    let children = TaskScope.new(mgr, Deadline.none())\n"
            "    let stop = children.handle()\n"
            "    let owner = LimitMgr.from_scope(move children, 1)\n",
            "    let Some(owner) = ShardGroup.local_scope_with(1, Deadline.none()) else { assert(false); return }\n",
        )
        source = source.replace("parked(mgr)", "parked(manager)")
        change("    let _ = mgr.pump(1)\n", "")
        change("for i in 0..1000000 { if parked(manager) != 0 { break } }",
               "for i in 0..1000000 { if parked(manager) != 0 { break }\n"
               "        unsafe { keel_coro_yield() } }")
        change("stop.cancel()", "owner.cancel()")
        change(
            "    // Destruction drives local cancellation while the frame is still live.\n"
            "    owner.destroy()\n"
            "    assert(mgr.join(Deadline.none()))\n"
            "    assert_eq(parked(manager), 0)\n"
            "    assert_eq(mgr.active(), 0)\n",
            "    // Scope cancellation and drainage complete on the shard carrier.\n"
            "    let _ = owner.join()\n"
            "    assert_eq(parked(manager), 0)\n"
            "    let active = owner.active()\n"
            "    assert_eq(active, 0)\n"
            "    owner.destroy()\n"
            "    assert_eq(parked(manager), 0)\n",
        )
        change("fmt_i64(mgr.active())", "fmt_i64(active)")
        change(
            "fn main() {\n    replay(true)\n    replay(false)\n}",
            "fn main() {\n"
            "    let Some(group) = ShardGroup.start(ShardConfig { shards: 2, capacity: 8, strict_affinity: false }) else {\n"
            "        assert(false); return\n"
            "    }\n"
            "    assert(group.submit_to(0, move || {\n"
            "        replay(true)\n"
            "        replay(false)\n"
            "    }).is_ok())\n"
            "    group.shutdown()\n"
            "    assert(group.join())\n"
            "}",
        )
        return _add_tpc_yield(source)

    if case == 2:
        change("import std.task.{TaskMgr, TaskScope, LimitMgr, TaskManager, is_canceled}",
               "import std.task.{ShardGroup, ShardConfig, ShardScope, is_canceled}")
        change(
            "// The owner stays at a stable address until both managers have joined.\n"
            "fn leases(address: usize) -> i64 {\n"
            "    return unsafe { (*ptr.from_addr[*const LimitMgr](address)).active_count() }\n"
            "}",
            "// The owner stays at a stable address until both scopes have joined.\n"
            "fn leases(address: usize) -> i64 {\n"
            "    return unsafe { (*ptr.from_addr[*const ShardScope](address)).active() }\n"
            "}",
        )
        change(
            "    let host = TaskMgr.local(1)\n"
            "    defer host.destroy()\n"
            "    let mgr = TaskMgr.local(2)\n"
            "    defer mgr.destroy()\n"
            "    let mut lim = LimitMgr.from_scope(move TaskScope.new(mgr, Deadline.none()), 2)\n",
            "    let Some(mut parents) = ShardGroup.local_scope_with(1, Deadline.none()) else { assert(false); return }\n"
            "    let parents_address = unsafe { builtin.addr(builtin.stack_addr(parents)) }\n"
            "    let Some(mut lim) = ShardGroup.local_scope_with(2, Deadline.none()) else { assert(false); return }\n",
        )
        change(
            "    let gate = Channel[i64].new(1)\n"
            "    defer gate.destroy()\n",
            "    let gate = Channel[i64].new(1)\n"
            "    defer gate.destroy()\n"
            "    let parent_done = ByteBoundedChannel[i64].create(1)\n"
            "    defer parent_done.destroy()\n"
            "    let child_done = ByteBoundedChannel[i64].create(1)\n"
            "    defer child_done.destroy()\n",
        )
        change("    let parents = TaskScope.new(host, Deadline.none())\n"
               "    let stop = parents.handle()\n", "")
        change("(*ptr.from_addr[*const LimitMgr](address)).try_spawn_permit[i64]()",
               "(*ptr.from_addr[*const ShardScope](address)).try_spawn_permit[i64]()")
        change(
            "                assert(!early)\n"
            "                assert_eq(gate.recv() catch { -1 }, 1)\n"
            "                assert_eq(leases(address), 2)\n"
            "            })\n",
            "                assert(!early)\n"
            "                assert_eq(gate.recv() catch { -1 }, 1)\n"
            "                assert_eq(leases(address), 2)\n"
            "                assert(child_done.try_send(ByteSize.b(1), 1).is_ok())\n"
            "            })\n",
        )
        change(
            "            if !early { stop.cancel() }\n"
            "            assert(is_canceled())\n"
            "            assert_eq(leases(address), if early { 1 } else { 2 })\n"
            "        }).is_ok())\n",
            "            if !early { stop.cancel() }\n"
            "            assert(is_canceled())\n"
            "            assert_eq(leases(address), if early { 1 } else { 2 })\n"
            "            assert(parent_done.try_send(ByteSize.b(1), 1).is_ok())\n"
            "        }).is_ok())\n",
        )
        change("if early { stop.cancel() }",
               "if early { unsafe { (*ptr.from_addr[*const ShardScope](parents_address)).cancel() } }")
        change("if !early { stop.cancel() }",
               "if !early { unsafe { (*ptr.from_addr[*const ShardScope](parents_address)).cancel() } }")
        change(
            "        assert(host.join(Deadline.none()))\n"
            "        assert_eq(host.completed(), 1)\n",
            "        let _ = parents.join()\n"
            "        assert_eq(parents.active(), 0)\n"
            "        let parent_completed = parent_done.try_recv() catch { 0 }\n"
            "        assert_eq(parent_completed, 1)\n"
            "        parents.destroy()\n",
        )
        change("let _ = mgr.pump(1)", "unsafe { keel_coro_yield() }")
        change(
            "    assert(mgr.join(Deadline.none()))\n"
            "    assert_eq(lim.active_count(), 0)\n"
            "    assert_eq(mgr.completed(), if early { 0 } else { 1 })\n"
            "    assert_eq(lim.admitted_count(), mgr.completed())\n"
            "    let order = if early { \"pre\" } else { \"post\" }\n"
            "    println(order + \" parent_cancel=1 drop_leases=2 remaining=1 admitted=\" + fmt_i64(lim.admitted_count())\n"
            "        + \" completed=\" + fmt_i64(mgr.completed()) + \" active=\" + fmt_i64(lim.active_count()))\n"
            "}\n",
            "    assert(lim.join().is_ok())\n"
            "    assert_eq(lim.active(), 0)\n"
            "    let child_completed = child_done.try_recv() catch { 0 }\n"
            "    assert_eq(child_completed, if early { 0 } else { 1 })\n"
            "    assert_eq(lim.admitted(), child_completed)\n"
            "    assert_eq(lim.rejected(), 0)\n"
            "    let order = if early { \"pre\" } else { \"post\" }\n"
            "    println(order + \" parent_cancel=1 drop_leases=2 remaining=1 admitted=\" + fmt_i64(lim.admitted())\n"
            "        + \" completed=\" + fmt_i64(child_completed) + \" active=\" + fmt_i64(lim.active()))\n"
            "    lim.destroy()\n"
            "}\n",
        )
        source = source.replace("lim.active_count()", "lim.active()")
        change(
            "fn main() {\n    replay(true)\n    replay(false)\n}",
            "fn main() {\n"
            "    let Some(group) = ShardGroup.start(ShardConfig { shards: 2, capacity: 8, strict_affinity: false }) else {\n"
            "        assert(false); return\n"
            "    }\n"
            "    assert(group.submit_to(0, move || {\n"
            "        replay(true)\n"
            "        replay(false)\n"
            "    }).is_ok())\n"
            "    group.shutdown()\n"
            "    assert(group.join())\n"
            "}",
        )
        return _add_tpc_yield(source)

    if case == 4:
        change("import std.task.{TaskMgr, TaskScope, is_canceled}",
               "import std.task.{ShardGroup, ShardConfig, ShardScope, is_canceled}")
        main_at = source.index("fn main() {")
        source = source[:main_at] + """fn scenario(scope_ready: Channel[usize], saturated: Channel[i64],
            started: ByteBoundedChannel[i64], ready: ByteBoundedChannel[i64],
            release: Channel[i64], events: ByteBoundedChannel[i64]) {
    let Some(mut scope) = ShardGroup.local_scope_with(3, Deadline.none()) else { assert(false); return }
    assert_eq(scope.capacity(), 3)
    let scope_address = unsafe { builtin.addr(builtin.stack_addr(scope)) }
    assert(scope_ready.send(scope_address).is_ok())
    let tree = Cascade { leaf: Leaf { started: started, events: events } }
    // One shared three-slot scope saturates on the cascade branch plus both held jobs;
    // a nested child scope permits canceling only the cascade branch.
    assert(scope.spawn(move || {
        let Some(mut children) = ShardGroup.local_scope_with(1, Deadline.none()) else { assert(false); return }
        let children_address = unsafe { builtin.addr(builtin.stack_addr(children)) }
        assert(scope_ready.send(children_address).is_ok())
        assert(children.spawn(move || {
            defer tree.drop()
            assert(ready.try_send(ByteSize.b(1), 1).is_ok())
            while !is_canceled() {}
        }).is_ok())
        let _ = children.join()
        children.destroy()
    }).is_ok())
    assert_eq(saturated.recv() catch { -1 }, 1)
    for i in 0..1000000 {
        if scope.active() <= 2 { break }
        unsafe { keel_coro_yield() }
    }
    let held = scope.active()
    assert_eq(held, 2)
    let parent = events.try_recv() catch { -1 }
    let leaf = events.try_recv() catch { -1 }
    assert_eq(parent, 1)
    assert_eq(leaf, 2)
    assert(events.try_recv().is_err())
    assert(release.send(1).is_ok())
    assert(release.send(1).is_ok())
    assert(scope.join().is_ok())
    assert_eq(scope.active(), 0)
    assert_eq(scope.admitted(), 3)
    assert_eq(scope.rejected(), 1)
    assert(started.try_recv().is_ok())
    assert(started.try_recv().is_ok())
    println("saturated=" + fmt_i64(scope.admitted()) + " rejected=" + fmt_i64(scope.rejected())
        + " drops=" + fmt_i64(parent) + "," + fmt_i64(leaf)
        + " held=" + fmt_i64(held) + " active=" + fmt_i64(scope.active()))
    scope.destroy()
}

fn main() {
    let Some(group) = ShardGroup.start(ShardConfig { shards: 2, capacity: 8, strict_affinity: false }) else {
        assert(false); return
    }
    let started = ByteBoundedChannel[i64].create(2)
    defer started.destroy()
    let ready = ByteBoundedChannel[i64].create(1)
    defer ready.destroy()
    let release = Channel[i64].new(2)
    defer release.destroy()
    let events = ByteBoundedChannel[i64].create(4)
    defer events.destroy()
    let saturated = Channel[i64].new(1)
    defer saturated.destroy()
    let scope_ready = Channel[usize].new(2)
    defer scope_ready.destroy()
    assert(group.submit_to(0, move || {
        scenario(scope_ready, saturated, started, ready, release, events)
    }).is_ok())
    let scope_address = scope_ready.recv() catch { 0 }
    let children_address = scope_ready.recv() catch { 0 }
    assert(scope_address != 0 && children_address != 0)
    while ready.try_recv().is_err() {}
    let scope = unsafe { ptr.from_addr[*const ShardScope](scope_address) }
    let children = unsafe { ptr.from_addr[*const ShardScope](children_address) }
    assert_eq(unsafe { (*scope).capacity() }, 3)
    for i in 0..2 {
        assert(unsafe { (*scope).spawn(move || {
            assert(started.try_send(ByteSize.b(1), 1).is_ok())
            assert_eq(release.recv() catch { -1 }, 1)
        }) }.is_ok())
    }
    assert_eq(unsafe { (*scope).active() }, 3)
    assert(unsafe { (*scope).spawn(|| {}) }.is_err())
    assert_eq(unsafe { (*scope).rejected() }, 1)
    assert_eq(unsafe { (*children).active() }, 1)
    assert_eq(unsafe { (*children).rejected() }, 0)
    unsafe { (*children).cancel() }
    assert(saturated.send(1).is_ok())
    group.shutdown()
    assert(group.join())
}
"""
        return _add_tpc_yield(source)

    raise ValueError(f"unsupported TPC scope case F{case}")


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
        if case in (1, 2, 4):
            return specialize_tpc_scope(source, case)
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
