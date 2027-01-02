#!/usr/bin/env python3
# verify_cmd: python3 -B -m unittest tests/tooling/test_bench_053_harnesses.py && git diff --check
"""Stage 3 comparison suite. Runtime measurements are scoped, not release certification."""
import argparse
import ast
import json
from pathlib import Path
import re
import sys

import bench_rt053
from bench_compiler_dogfood import ACTIONS, ROOT, Skipped, common, execute, schedule, select

PILLARS = ("runtime", "obs", "fv", "pgo", "compiler")


def fixture(path, name):
    """Read literal fixture data without importing test runners or their environment."""
    for node in ast.parse((ROOT / path).read_text()).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == name:
            return ast.literal_eval(node.value)
    raise ValueError(f"missing {name} in {path}")


def runtime(run):
    directory = run.bin.parent
    binary = directory / "rt053_bench"
    if not binary.is_file():
        binary = run.dir / "rt053_bench"
        sources = [f"benchmarks/runtime/rt053_{name}.c" for name in ("driver", "open_loop", "workloads")]
        libs = [directory / f"libkova_{name}.a" for name in ("rt", "rt_core", "rt", "crypto_rt")]
        run.call("cc", "-std=gnu11", "-O3", "-DNDEBUG", "-Iruntime/native", "-Iruntime/obs",
                 "-Iruntime/abi/include", *sources, *libs, "-pthread", "-lm", "-o", binary, cwd=ROOT)
    for workers in ([1, 2, 4, 8] if run.full else [1]):
        report = run.dir / f"rt-{workers}.json"
        run.call(sys.executable, ROOT / "scripts/bench_rt053.py", "--binary", binary,
                 "--workers", workers, "--output", report, "--probe-seconds", 1,
                 "--seconds", 3 if run.full else 1, "--repetitions", 7 if run.full else 1)
        if run.dry:
            continue
        section = json.loads(report.read_text())["workers"][str(workers)]
        run.details[str(workers)] = section["gates"]
        pairs = {}
        for row in section["runs"]:
            mode = row["workload"]
            prefix = f"w{workers}.{mode}."
            if mode in bench_rt053.CPU:
                run.add(prefix + "jain", *row["weighted_jain"])
                run.add(prefix + "share_error", row["max_relative_error"])
                run.add(prefix + "batches_s", row["batches_s"])
                pairs.setdefault(row["repetition"], {})[mode] = row["batches_s"]
            else:
                run.details[str(workers)][mode + ".load_pct"] = row["load_pct"]
                for key in bench_rt053.METRICS:
                    if row[key]:
                        run.add(prefix + key + ".p99", row[key][1])
                        run.add(prefix + key + ".p99.9", row[key][2])
                primary = "timer_internal_ns" if mode.startswith("timer") else "channel_internal_ns"
                if not row[primary]:
                    raise ValueError(f"missing {mode} latency samples")
        for pair in pairs.values():
            run.add(f"w{workers}.l1_overhead_pct", 100 * (1 - pair["l1"] / pair["l0"]))


def ping_pong(run):
    binary = run.dir / "ping_pong"
    run.call(run.bin, "build", ROOT / "benchmarks/vt_scale/workloads/ping_pong.kova",
             "--release", "-o", binary)
    count = 10000 if run.full else 500
    for workers in (1, 2):
        env = dict(VT_N=str(count), VT_WORKERS=str(workers))
        run.details[str(workers)] = env
        _, text = run.call(binary, env=env)
        if not run.dry:
            header, *values = text.splitlines()
            tag, elapsed, n, checksum = header.split()
            if (tag != "result" or int(n) != count or len(values) != count or
                    int(checksum) != count * (count + 1) // 2):
                raise ValueError("incomplete ping-pong exchange")
            run.add(f"w{workers}.roundtrip_ns", *map(int, values))


def coroutine(run):
    report = run.dir / "coro.json"
    run.call(sys.executable, ROOT / "scripts/bench_coro_ablation.py", "--kova", run.bin,
             "--json", report, "--conns", "32,64,256,1024" if run.full else "32")
    if not run.dry:
        for row in json.loads(report.read_text())["results"]:
            if row["errors"] or row["completed_ops"] != row["planned_ops"]:
                raise ValueError(row["first_error"] or "incomplete coroutine run")
            for key in ("qps", "p99_ns", "p999_ns", "rss_bytes"):
                if row[key] is not None:
                    run.add(f"{row['profile']}.{row['connections']}.{key}", row[key])


def asm_gate(run):
    _, text = run.call(sys.executable, ROOT / "scripts/ci_obs_zero_cost_asm_gate.py",
                       "--compiler", run.bin)
    if not run.dry:
        if text.startswith("SKIP"):
            raise Skipped(text.strip())
        for name, count in re.findall(r"PASS (\S+): (\d+) instructions in both modes", text):
            run.add(name + ".instructions", int(count))


def obs_build(run, name, source):
    path = run.dir / "main.kova"
    if not run.dry:
        path.write_text(source)
    run.env.update(KOVA_OBS_RING_DIR=str(run.dir), KOVA_OBS_RING_SLOTS="4096",
                   KOVA_OBS_SYMBOL_INDEX=str(run.dir / "index.json"))
    run.call(run.bin, "build", "-O2", "--obs=" + ("off" if name == "off" else "lite"),
             path, "-o", run.dir / name)


def overhead(run):
    path = "tests/cli/test_kova_obs_overhead_gate.py"
    source = fixture(path, "KOVA_OBS_WORKLOAD")
    obs_build(run, "off", source)
    obs_build(run, "lite", source.replace("// declarations", fixture(path, "KOVA_OBS_BIND"))
              .replace("// setup", fixture(path, "KOVA_OBS_SETUP")))
    checksums = set()
    for i, mode in enumerate(schedule(["off", "lite"], "abba", 34 if run.full else 6)):
        _, text = run.call(run.dir / mode)
        if not run.dry:
            checksum, elapsed = map(int, text.split())
            checksums.add(checksum)
            if len(checksums) > 1 or elapsed <= 0:
                raise ValueError("OBS checksum or clock mismatch")
            if i >= (8 if run.full else 4):
                run.add(mode + "_ns", elapsed)
                if i % 2:
                    run.add("lite_overhead_pct", 100 * (run.samples["lite_ns"][-1] /
                                                        run.samples["off_ns"][-1] - 1))


SINKS = """
import std.task.{monotonic_now_ns}
import std.obs.causal_graph.{ObsEventRecord, TaskId, BoundaryOp}
import std.obs.exporter.{IsolatedObsHub, ObsOverflowPolicy}
import std.obs.sinks.sim_ledger_sink.{SimLedgerSink}

fn main() {
    let mut hub = IsolatedObsHub.new(64)
    for _ in 0..32 {
        let sink = SimLedgerSink.new()
        let worker = hub.add_sink(sink.into_exporter(), 64, ObsOverflowPolicy.DropNewest)
        worker.drop()
    }
    assert(hub.sink_count() == 32)
    let task = TaskId.from_parts(42, 1)
    let start = monotonic_now_ns()
    for i in 0..32 {
        let event = ObsEventRecord.boundary_event(882, task, BoundaryOp.Io, "op", "req",
            builtin.lossy_to[u64](i+1), 0, i, 0)
        assert(hub.emit(event).admitted)
    }
    let report = hub.drain_ingress(32, 0)
    assert(report.consumed == 32 && report.dropped == 0)
    let elapsed = monotonic_now_ns() - start
    println(f"{elapsed}")
}
"""

INDEX = """
import std.task.{monotonic_now_ns}
import std.collections.{Vec}
import std.obs.capture_index.{IndexedEvent, empty_event, index_capture}

fn main() {
    let mut rows = Vec[IndexedEvent].with_capacity(4096)
    for i in 0..4096 {
        let seq = builtin.lossy_to[u64](i + 1)
        rows.push(empty_event(1, seq, seq, 0))
    }
    let start = monotonic_now_ns()
    let index = index_capture(move rows)
    let elapsed = monotonic_now_ns() - start
    assert(index.event_rows.len() == 4096)
    println(f"{elapsed}")
}
"""


def micro(run, name, source):
    obs_build(run, name, source)
    for i in range(101 if run.full else 6):
        _, text = run.call(run.dir / name)
        if not run.dry and i:
            run.add(name + "_ns", int(text.strip()))


def freeze(run):
    source = fixture("tests/cli/test_kova_obs_e2e_freeze_card.py", "KOVA_OBS_FIXTURE")
    source = "import std.task.{monotonic_now_ns}\n" + source.replace(
        "    if !unsafe", "    let start = monotonic_now_ns()\n    if !unsafe").replace(
        "    return 0", '    let elapsed = monotonic_now_ns() - start\n    println(f"{elapsed}")\n    return 0')
    micro(run, "freeze", source)


def verification(run, pco):
    source = fixture("tests/verify/fv053/s5/run.py", "SAMPLE")
    path = run.dir / "sample.kova"
    run.env.update(KOVA_VERIFY_CACHE_DIR=str(run.dir / "proofs"))
    for i in range(31 if run.full else 4):
        if not run.dry:
            path.write_text(source + f"fn unrelated() -> i64 {{ return {i} }}\n")
        if pco:
            if not i:
                run.call(run.bin, "verify", "--json", "--fn", "safe", path)
            elapsed, _ = run.call(run.bin, "build", "--release", "--prove-stats", "--emit-llvm",
                                  "--use-verified-facts=live", "-o", run.dir / "app.ll", path)
            if run.dry or not i:
                continue
            match = re.search(r"pco-solver: solved=(\d+) reused=(\d+)", run.last_stderr)
            if not match:
                raise ValueError("missing PCO solver telemetry")
            solved, hits = map(int, match.groups())
            total = solved + hits
        else:
            elapsed, text = run.call(run.bin, "verify", "--json", "--fn", "safe", path)
            if run.dry or not i:
                continue
            data = json.loads(text)
            if data["status"] != "proved":
                raise ValueError(data["status"])
            hits, total = data["function_cache_hits"], len(data["targets"])
        if not 0 <= hits <= total or not total:
            raise ValueError("invalid cache counters")
        run.add("warm_ms", elapsed)
        run.add("cache_hit_rate", hits / total)


def pgo(run, direct):
    # Use the wave053 S3 indirect-call workload with a longer hot loop.
    source = ROOT / ("tests/pgo/use.kova" if direct else "tests/wave053/pgo_s3/indirect.kova")
    path = run.dir / source.name
    if not run.dry:
        text = source.read_text()
        if direct:
            text = text.replace("0..100 {", "0..1500000 {")
        else:
            text = text.replace("1500", "1500000").replace("1400", "1400000")
        path.write_text(text)
    run.env.update(KOVA_CGU_COUNT="1", KEEL_CGU_COUNT="1")
    flags = ["--backend=direct-strict", "--pgo-layout=off", "--opt=0"] if direct else ["--backend=llvm", "-O3"]

    def build(name, *args):
        run.call(run.bin, "build", path, "--cpu=generic", *args, "-o", run.dir / name)

    build("train", "--obs=train", "--pgo-profile=test.kpgo", "-O3")
    build("plain", *flags)
    if direct:
        run.call(run.dir / "train")
    else:
        for i, mode in enumerate(schedule(["train", "plain"], "abba", 12 if run.full else 4)):
            elapsed, _ = run.call(run.dir / mode)
            if not run.dry and i >= 4:
                run.add(mode + "_ms", elapsed)
                if i % 2:
                    run.add("train_overhead_pct", 100 * (run.samples["train_ms"][-1] /
                                                         run.samples["plain_ms"][-1] - 1))
    if not run.dry and (run.dir / "test.kpgo").read_bytes()[:6] != b"KPGO\x02\x00":
        raise ValueError("missing v2 KPGO header")
    build("optimized", *flags, "--pgo-use=test.kpgo")
    for i, mode in enumerate(schedule(["plain", "optimized"], "abba", 12 if run.full else 4)):
        elapsed, _ = run.call(run.dir / mode)
        if not run.dry and i >= 4:
            run.add("eval_" + mode + "_ms", elapsed)
            if i % 2:
                run.add("speedup", run.samples["eval_plain_ms"][-1] /
                        run.samples["eval_optimized_ms"][-1])


SUITE = {
    "runtime": {"rt053": runtime, "ping_pong": ping_pong, "coroutine": coroutine},
    "obs": {"asm": asm_gate, "lite": overhead, "freeze": freeze,
            "32_sinks": lambda r: micro(r, "fanout_32", SINKS),
            "obsd_index": lambda r: micro(r, "index_4096", INDEX)},
    "fv": {"verify": lambda r: verification(r, False), "pco": lambda r: verification(r, True)},
    "pgo": {"llvm": lambda r: pgo(r, False), "direct": lambda r: pgo(r, True)},
    "compiler": {k: ACTIONS[k] for k in ("selfhost", "stdlib", "incremental")},
}


def gates(report):
    report["pillars"] = list(dict.fromkeys(w.split(".")[0] for w in report["workloads"]))
    report["scope"] = ("Scoped RT053 gates only. OBS indexing times index_capture on 4096 events. "
                       "Stdlib throughput counts release builds of the compression benchmark.")
    for m in report["metrics"]:
        key = m["metric"]
        if key.endswith(".instructions"):
            m.update(target="identical", verdict="pass")
        elif key == "lite_overhead_pct":
            # The repository gate compares medians, not the median of paired deltas.
            times = {x["metric"]: x["median"] for x in report["metrics"]
                     if x["variant"] == m["variant"] and x["workload"] == m["workload"]}
            delta = 100 * (times["lite_ns"] / times["off_ns"] - 1)
            m.update(target="median lite/off <1.005", gate_value=delta,
                     verdict="pass" if delta < .5 else "fail")
        elif key.endswith(".share_error") and ("groups_" in key or "mixed_" in key):
            m.update(target="max ≤0.05", verdict="pass" if max(m["samples"]) <= .05 else "fail")
        elif re.search(r"(internal|firing|timer_resume)_ns\.p99", key):
            limit = 150000 if key.endswith("p99") else 500000
            m.update(target=f"max ≤{limit}", verdict="pass" if max(m["samples"]) <= limit else "fail")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    common(p)
    p.add_argument("--kova-bin", type=Path, required=True)
    p.add_argument("--baseline-bin", type=Path)
    p.add_argument("--pillars", default="all")
    args = p.parse_args(argv)
    paths = {}
    if args.baseline_bin:
        paths["baseline"] = args.baseline_bin.absolute()
    paths["candidate"] = args.kova_bin.absolute()
    args.order = "abba" if args.mode == "full" else "sequential"
    actions = {f"{pillar}.{name}": fn for pillar in select(p, args.pillars, PILLARS)
               for name, fn in SUITE[pillar].items()}
    statistics = {"warm_ms": ("p95", None, None), "check_ms": ("p95", None, None),
                  "freeze_ns": ("p99", None, None)}
    return execute(args, "Stage 3 cross-pillar benchmarks", paths, "baseline", actions,
                   2 if args.mode == "full" else 1, statistics, gates)


if __name__ == "__main__":
    sys.exit(main())
