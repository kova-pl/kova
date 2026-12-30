"""Run VT scale workloads on a POSIX host and save a verified JSON report."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import os
import platform
import re
import resource
import shlex
import shutil
import signal
import subprocess as sp
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

sys.dont_write_bytecode = True
from validate import HERE, parse_round, scaling, schedule, validate, write

ROOT = HERE.parents[1]
STD = Path(os.environ.get("KOVA_STD_DIR", ROOT / "std")).resolve()
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
SOURCES = {
    "S1": "spawn_join",
    "S2": "spawn_join",
    "L1": "ping_pong",
    "W1": "work_stealing",
    "M1": "mail_contention",
    "M2": "cross_core",
    "I1": "tcp_echo",
    "I2": "http_echo",
}
FEATURES = {
    "T1": "rt_sched_tpc.c",
    "E1": "rt_sched_policy.c",
    "C1": "rt_sched_sysmon.c",
    "P1": "rt_sched_policy.c",
}
PROBES = {
    "M1": "mail_contention",
    "C1": "carrier_blocking",
    "P1": "policy",
    "E1": "edf",
}
WORKLOADS = (*SOURCES, *FEATURES)
SOURCES["T1"] = "shard_compare"
ECHO = ("I1", "I2")
ADAPTERS = ("S1", "S2", "L1", "I1")
MAC = sys.platform == "darwin"
TIMEOUT = 240


class Skip(Exception):
    pass


def output(*args):
    return sp.check_output(
        args, encoding="utf-8", stderr=sp.PIPE, timeout=TIMEOUT
    ).strip()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git(path, *args):
    return output("git", "-C", path, *args)


def memory_available():
    if MAC:
        stats = output("vm_stat")
        pages = int(re.search(r"Pages free:\s+(\d+)", stats)[1])
        # Darwin keeps file cache even when very few pages are truly free.
        # Credit a quarter of the smaller pool only under normal VM pressure.
        pressure = output("sysctl", "-n", "kern.memorystatus_vm_pressure_level")
        if pressure != "1":
            return 0
        inactive = int(re.search(r"Pages inactive:\s+(\d+)", stats)[1])
        files = int(re.search(r"File-backed pages:\s+(\d+)", stats)[1])
        return (pages + min(inactive, files) // 4) * os.sysconf("SC_PAGE_SIZE")
    info = Path("/proc/meminfo").read_text(encoding="utf-8")
    available = int(re.search(r"MemAvailable:\s+(\d+)", info)[1]) * 1024
    cgroup = Path("/sys/fs/cgroup")
    if (cgroup / "memory.max").exists():
        limit = (cgroup / "memory.max").read_text(encoding="utf-8").strip()
        if limit.isdecimal():
            used = int((cgroup / "memory.current").read_text(encoding="utf-8"))
            available = min(available, int(limit) - used)
    return available


def host():
    if MAC:
        cpu = output("sysctl", "-n", "machdep.cpu.brand_string")
        physical = int(output("sysctl", "-n", "hw.physicalcpu"))
        memory = int(output("sysctl", "-n", "hw.memsize"))
        affinity = "OS managed; no binding, CPU mask unavailable"
    else:
        info = Path("/proc/cpuinfo").read_text(encoding="utf-8")
        models = re.findall(r"model name\s*:\s*(.*)", info)
        cpu = models[0] if models else platform.machine()
        physical = (
            len(
                set(
                    zip(
                        re.findall(r"physical id\s*:\s*(\d+)", info),
                        re.findall(r"core id\s*:\s*(\d+)", info),
                    )
                )
            )
            or None
        )
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        affinity = sorted(os.sched_getaffinity(0))
    return {
        "os": platform.platform(),
        "arch": platform.machine(),
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "physical_cpus": physical,
        "affinity": affinity,
        "memory_bytes": memory,
        "address_space_limit": resource.getrlimit(resource.RLIMIT_AS)[0],
        "fd_limit": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
        "rss_method": "wait4 child ru_maxrss " + ("bytes" if MAC else "KiB x 1024"),
    }


def require(name):
    path = shutil.which(name)
    if not path:
        raise Skip(f"missing_toolchain: {name}")
    return Path(path)


def tool(path, flags, *args):
    return {
        "path": str(path),
        "version": output(path, *args),
        "sha256": digest(path),
        "flags": flags,
    }


def identify(profile):
    if profile == "go":
        go = Path(output(require("go"), "env", "GOROOT")) / "bin/go"
        return tool(go, ["-trimpath"], "version")
    if profile == "rust":
        require("cargo")
        root = Path(output(require("rustc"), "--print", "sysroot")) / "bin"
        cargo = tool(root / "cargo", ["--release", "--locked"], "--version")
        cargo["rustc"] = tool(root / "rustc", ["-C", "opt-level=3"], "--version")
        return cargo
    info = tool(BIN, ["-O3"], "--version")
    info["link_args"] = shlex.split(output(BIN, "print-link-args"))
    info["runtime_archives"] = {
        s: digest(s) for s in info["link_args"] if s.endswith(".a")
    }
    if not info["runtime_archives"]:
        raise RuntimeError("no runtime archives in kova print-link-args")
    info["std_dir"] = str(STD)
    info["source_revision"] = git(STD, "rev-parse", "HEAD")
    info["source_dirty"] = bool(
        git(STD, "status", "--porcelain", "--untracked-files=no")
    )
    return info


def c_compiler(tools):
    if "cc" not in tools:
        tools["cc"] = tool(
            require("cc"), ["-std=gnu11", "-pthread", "-O3"], "--version"
        )
    return tools["cc"]


def compile_binary(cmd, binary, env=None):
    proc = sp.run(cmd, cwd=binary.parent, env=env, capture_output=True, timeout=300)
    if proc.returncode:
        binary.unlink(missing_ok=True)
        raise RuntimeError(
            (proc.stdout + proc.stderr)[-3000:].decode("utf-8", "replace")
        )


def build_launcher(work, tools):
    launcher = work / "measure_exec"
    if not launcher.exists():
        cc = c_compiler(tools)
        source = HERE / "probes/measure_exec.c"
        compile_binary([cc["path"], *cc["flags"], source, "-o", launcher], launcher)
    return launcher


def build(profile, workload, cfg, tools, work):
    info = tools[profile]
    name = (PROBES.get(workload) or SOURCES[workload]) if profile == "kova" else profile
    if workload == "L1" and cfg["mode"] == "tpc":
        name = "shard_ping"
    binary = work / name
    if binary.exists():
        return binary
    flags = info["flags"]
    env = dict(os.environ, KOVA_STD_DIR=str(STD))
    if profile == "go":
        env.update(GOWORK="off", GOFLAGS="", CGO_ENABLED="0")
        cmd = [
            info["path"],
            "build",
            *flags,
            "-o",
            binary,
            HERE / "adapters/go/main.go",
        ]
    elif profile == "rust":
        env.update(
            CARGO_TARGET_DIR=str(work / "target"),
            RUSTC=info["rustc"]["path"],
            RUSTFLAGS="",
        )
        cmd = [
            info["path"],
            "build",
            *flags,
            "--manifest-path",
            HERE / "adapters/rust/Cargo.toml",
        ]
    elif workload in PROBES or name == "shard_ping":
        cc = c_compiler(tools)
        runtime = STD.parent / "runtime"
        cmd = [
            cc["path"],
            *cc["flags"],
            "-I",
            runtime / "native",
            "-I",
            runtime / "abi/include",
            HERE / "probes" / (name + ".c"),
            *info["link_args"],
            "-o",
            binary,
        ]
    else:
        cmd = [
            BIN,
            "build",
            HERE / "workloads" / (name + ".kova"),
            *flags,
            "-o",
            binary,
        ]
    compile_binary(cmd, binary, env)
    if profile == "rust":
        shutil.copy2(work / "target/release/vt-scale-tokio", binary)
    if profile == "kova" and identify("kova") != info:
        binary.unlink(missing_ok=True)
        raise RuntimeError("Kova toolchain changed while building")
    return binary


def measure(binary, w, cfg, pos, launcher):
    n, workers = cfg["size"], cfg["workers"]
    env = dict(
        os.environ,
        VT_N=str(n),
        VT_WORKERS=str(workers),
        VT_CASE=w,
        VT_PRODUCERS=str(cfg["producers"]),
        VT_REQUESTS=str(cfg["requests"]),
        VT_MODE=cfg["mode"],
        VT_POLICY=cfg["policy"],
        GOMAXPROCS=str(workers),
    )
    cmd = [binary]
    if w == "M1":
        cmd += [str(n), str(cfg["producers"])]
    # Keep wait4 data separate from probe output and the echo readiness pipe.
    with (
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
        tempfile.TemporaryFile() as usage,
    ):
        child = sp.Popen(
            [launcher, str(usage.fileno()), *cmd],
            pass_fds=(usage.fileno(),),
            start_new_session=True,
            env=env,
            cwd=binary.parent,
            stdout=sp.PIPE if w in ECHO else out,
            stderr=err,
        )
        try:
            signal.alarm(TIMEOUT)
            if w in ECHO:
                ready = child.stdout.readline().split()
                if len(ready) != 2 or ready[0] != b"ready":
                    raise RuntimeError("missing server readiness")
                load = [
                    sys.executable,
                    HERE / "loadgen/echo.py",
                    w,
                    str(int(ready[1])),
                    str(n),
                    str(cfg["requests"]),
                ]
                client = sp.run(load, check=False, stdout=out, stderr=err, timeout=220)
                if client.returncode:
                    raise RuntimeError(f"loadgen exited {client.returncode}")
            if child.wait():
                raise RuntimeError(f"launcher exited {child.returncode}")
            usage.seek(0)
            status, rss, cpu_us = map(int, usage.read().split())
            code = os.waitstatus_to_exitcode(status)
            if code == 77 and (w in FEATURES or cfg["shards"]):
                raise Skip("feature_unavailable")
            if code:
                raise RuntimeError(f"probe exited {code}")
            out.seek(0)
            return parse_round(
                w,
                cfg,
                out.read().decode("utf-8"),
                rss * (1 if MAC else 1024),
                cpu_us * 1000,
                pos,
            )
        except Skip:
            raise
        except Exception as exc:
            err.seek(0)
            raise RuntimeError(
                f"{exc} {err.read()[-1500:].decode('utf-8', 'replace')}"
            ) from exc
        finally:
            signal.alarm(0)
            if child.returncode is None:
                # A timeout or loadgen failure must also stop the workload.
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            if child.stdout:
                child.stdout.close()


def configurations(args):
    smoke = args.preset == "smoke"
    full = args.preset == "full"
    grid = [1, 2, 4, 8, 16, 32] if full else ([1, 2] if smoke else [1, 2, 4])
    sizes = args.sizes or (
        [100000, 500000, 1000000] if full else [512 if smoke else 100000]
    )
    connections = args.connections or (
        [1000, 5000, 10000] if full else [16 if smoke else 1000]
    )
    for w in args.workloads:
        counts = (
            connections if w in ECHO else sizes if w in ("S1", "S2") else [sizes[0]]
        )
        workers = [args.workers]
        producers = [0]
        policies = ["default"]
        modes = ["ws"]
        if w == "T1":
            modes = ["ws", "tpc"]
        elif w == "P1":
            policies = ["default", "custom", "batch"]
        elif w == "E1":
            workers = [1]
            policies = ["edf"]
        elif w == "C1":
            workers = [1]
            counts = [4 if smoke else 100]
        elif w == "L1":
            workers = [1, 2]
            modes = ["ws", "tpc"]
        elif w == "W1":
            workers = args.worker_grid or grid
        elif w in ("M1", "M2"):
            producers = args.producer_grid or grid
            if w == "M1":
                workers = [1]
        for n, k, p, policy, mode in itertools.product(
            counts, workers, producers, policies, modes
        ):
            if w == "L1" and mode == "tpc" and k != 2:
                continue
            yield (
                w,
                {
                    "size": n,
                    "workers": k,
                    "producers": p,
                    "shards": k if mode == "tpc" else 0,
                    "mode": mode,
                    "policy": policy,
                    "channel_capacity": int(w == "L1"),
                    "payload_bytes": 32 if w in ECHO else 0,
                    "requests": args.requests if w in ECHO else 1,
                },
            )


def preflight(profile, w, cfg, host_info):
    if profile != "kova" and (w not in ADAPTERS or (w == "L1" and cfg["workers"] != 1)):
        raise Skip("unsupported_profile: no matched adapter")
    provider = FEATURES.get("T1" if cfg["shards"] else w)
    if provider and not (STD.parent / "runtime/native" / provider).is_file():
        raise Skip("feature_unavailable")
    n = cfg["size"]
    if w in ECHO and 0 <= host_info["fd_limit"] < n + 64:
        raise Skip(f"resource_limit: need {n + 64} descriptors per process")
    if w == "S2" or n >= 100000 or w in ECHO:
        need = n * (131072 if w in ECHO else 16384) + 256 * 1024**2
        if need > memory_available():
            raise Skip(f"resource_limit: require {need} available bytes")
    if w in ("M1", "M2") and cfg["producers"] > n:
        raise Skip("resource_limit: fewer items than producers")


def implementation(profile, w, cfg):
    if profile == "rust":
        return "Rust Tokio async executor"
    if profile == "go":
        return "Go goroutines"
    if w == "T1":
        return "native callback submission with " + cfg["mode"]
    if w == "E1":
        return "single-owner EDF queue, priorities 0..3, deadlines 0.1..3.2 ms"
    if w == "P1":
        return "policy selection calls"
    if w == "C1":
        return "controlled 30 ms stall, one permitted spare"
    if w == "M1":
        return (
            "runtime mailbox"
            if (STD.parent / "runtime/native/rt_sched_internal.h").exists()
            else "pre-extraction mutex lane"
        )
    if w == "L1" and cfg["shards"]:
        return "scalar channel between two TPC shard callbacks"
    if w == "L1" and cfg["workers"] == 2:
        return "Kova two isolated single-worker managers"
    return "Kova TaskMgr"


def run_case(report, work, w, cfg):
    plan = report["plan"]
    results = {}
    binaries = {}
    for profile in plan["profiles"]:
        row = results[profile] = {"status": "ok", "raw_rounds": []}
        try:
            preflight(profile, w, cfg, report["host"])
            if profile not in report["tools"]:
                report["tools"][profile] = identify(profile)
            launcher = build_launcher(work, report["tools"])
            binary = build(profile, w, cfg, report["tools"], work)
            row.update(
                implementation=implementation(profile, w, cfg),
                binary_sha256=digest(binary),
            )
            binaries[profile] = binary
        except Skip as exc:
            row.update(status="skipped", reason=str(exc))
        except (OSError, RuntimeError, sp.SubprocessError, ValueError) as exc:
            row.update(status="failed", reason=str(exc) or type(exc).__name__)
    for warmup, count in ((True, plan["warmups"]), (False, plan["rounds"])):
        if not count:
            continue
        for pos, profile in enumerate(schedule(plan["profiles"], count)):
            row = results[profile]
            if row["status"] != "ok":
                continue
            try:
                preflight(profile, w, cfg, report["host"])
                r = measure(binaries[profile], w, cfg, pos, launcher)
                if not warmup:
                    row["raw_rounds"].append(r)
            except Skip as exc:
                row.update(
                    status="failed" if row["raw_rounds"] else "skipped", reason=str(exc)
                )
            except (OSError, RuntimeError, sp.SubprocessError, ValueError) as exc:
                row.update(
                    status="failed", reason=str(exc).strip() or type(exc).__name__
                )
    for profile, row in results.items():
        print(
            w,
            cfg["size"],
            cfg["workers"],
            cfg["producers"],
            profile,
            row["status"],
            row.get("reason", ""),
            file=sys.stderr,
            flush=True,
        )
    return {"workload": w, "configuration": cfg, "results": results}


def timeout_error(*_):
    raise TimeoutError("round timed out")


def run(args):
    plan = {
        "preset": args.preset,
        "warmups": args.warmups,
        "rounds": args.rounds,
        "profiles": args.profiles,
    }
    report = {
        "schema_version": 1,
        "suite": "vt_scale",
        "revision": git(ROOT, "rev-parse", "HEAD"),
        "dirty": bool(git(ROOT, "status", "--porcelain")),
        "host": host(),
        "plan": plan,
        "tools": {},
        "cases": [],
    }
    previous = signal.signal(signal.SIGALRM, timeout_error)
    try:
        with tempfile.TemporaryDirectory(prefix="vt-scale-") as scratch:
            for w, cfg in configurations(args):
                report["cases"].append(run_case(report, Path(scratch), w, cfg))
    finally:
        signal.signal(signal.SIGALRM, previous)
    scaling(report["cases"], assign=True)
    return validate(report)


def csv(text):
    items = text.split(",")
    if len(items) != len(set(items)) or "" in items:
        raise argparse.ArgumentTypeError("expected distinct comma-separated values")
    return items


def numbers(limit):
    def parse(text):
        values = list(map(int, csv(text)))
        if len(set(values)) != len(values) or not all(1 <= v <= limit for v in values):
            raise argparse.ArgumentTypeError(f"expected 1..{limit}")
        return values

    return parse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preset", choices=["smoke", "medium", "full"], default="smoke"
    )
    parser.add_argument("--workloads", type=csv, default=list(WORKLOADS))
    parser.add_argument("--profiles", type=csv, default=["kova"])
    parser.add_argument("--warmups", type=int, default=0)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--worker-grid", type=numbers(32))
    parser.add_argument("--producer-grid", type=numbers(32))
    parser.add_argument("--sizes", type=numbers(1000000))
    parser.add_argument("--connections", type=numbers(10000))
    parser.add_argument("--requests", type=int, default=4)
    parser.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args()
    if not set(args.workloads) <= set(WORKLOADS):
        parser.error(f"workloads must be selected from {WORKLOADS}")
    if len(args.profiles) > 2 or not set(args.profiles) <= {"kova", "go", "rust"}:
        parser.error("choose one or two distinct profiles: kova,go,rust")
    if not (
        args.warmups >= 0
        and args.rounds > 0
        and 1 <= args.workers <= 32
        and 1 <= args.requests <= 100
    ):
        parser.error("invalid warmups, rounds, workers or requests")
    report = run(args)
    write(args.output, report)
    return int(
        any(
            r["status"] == "failed"
            for c in report["cases"]
            for r in c["results"].values()
        )
    )


if __name__ == "__main__":
    sys.exit(main())
