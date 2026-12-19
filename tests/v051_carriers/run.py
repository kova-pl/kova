"""Native M7 acceptance. Requires the matching local compiler and trace-enabled runtime."""
import argparse
from dataclasses import dataclass, field
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODES = ("local", "1", "2", "4", "8")
DRAIN = ("overloaded", "cancel requested", "last read 42", "child defer", "child drained",
         "parent defer", "parent drained", "root defer", "root drained")
EVENT = re.compile(r"kova-frame event=(enter|pending|complete|destroy) "
                   r"handle=(0x[0-9a-f]+) header=(0x[0-9a-f]+) pc=(\d+) tid=(\d+)")


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


@dataclass
class Frame:
    header: str
    state: str
    tid: int
    pc: int = 0
    leaf: str = ""
    points: list[int] = field(default_factory=list)


def analyze(trace, owner, mode, tasks=32, *, cancel=False, cleanup=False):
    """Check every stepped handle, counting only the innermost timer frame once."""
    points = [1, 2] if cleanup else [1] if cancel else [1, 2] * 4
    active, headers = {}, set()
    tids = set()
    migrations, timers, edges, completed = 0, 0, 0, 0
    first_move = None
    for index, line in enumerate(trace.splitlines(), 1):
        if not line.startswith("kova-frame"):
            continue
        record = EVENT.fullmatch(line)
        require(record, (index, line))
        event, handle, header, raw_pc, raw_tid = record.groups()
        tid, pc = int(raw_tid), int(raw_pc)
        require(tid and int(handle, 16) and int(header, 16), (index, line))
        tids.add(tid)
        frame = active.get(handle)
        if not frame:
            require(event == "enter" and pc == 0 and header not in headers, (index, line))
            active[handle] = Frame(header, event, tid)
            headers.add(header)
            continue
        if event == "enter":
            require((frame.state, frame.leaf, frame.pc) == ("pending", header, pc),
                    ("resume must match the pending handle, leaf and PC", index, line, frame))
            if header == frame.header:
                edges += 1
                if frame.tid != tid:
                    migrations += 1
                    if first_move is None:
                        first_move = dict(handle=handle, header=header, pc=pc,
                                          suspended_on=frame.tid, resumed_on=tid)
        elif event == "pending":
            require(frame.state == "enter" and frame.tid == tid and pc > 0 and header in headers,
                    (index, line, frame))
            frame.leaf = header
            if header == frame.header:
                frame.points.append(pc)
        elif event == "complete":
            require(frame.state == "enter" and frame.tid == tid and header == frame.header,
                    (index, line, frame))
        else:
            require((frame.state, frame.tid, frame.header, frame.pc) == ("complete", tid, header, pc),
                    ("destroy must follow completion exactly once", index, line, frame))
            if frame.points:
                require(frame.points == points, (index, line, frame))
                timers += 1
            completed += 1
            del active[handle]
            headers.remove(header)
        frame.state, frame.pc, frame.tid = event, pc, tid
    require(not active and timers == tasks and edges == tasks * len(points), (active, timers, edges))
    if mode == "local":
        require(tids == {owner}, ("local work left the owner", owner, tids))
    else:
        require(owner not in tids and len(tids) <= int(mode), ("invalid carrier", owner, mode, tids))
        # A single canceled timer cannot occupy an entire worker pool.
        if not cancel:
            require(len(tids) == int(mode), ("carrier coverage", owner, mode, tids))
        if not cancel and int(mode) > 1:
            require(migrations, ("no timer frame migrated", mode, tids))
    return dict(owner=owner, carriers=sorted(tids), destroyed_frames=completed,
                timers=timers, resumes=edges, migrations=migrations, first_migration=first_move)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compile_case(compiler, case, opt, folder, env):
    binary = folder / f"{case}-O{opt}"
    command = [compiler, "build", HERE / f"{case}.kova", "--coro-mode=stackless",
               "--verify-llvm", "--emit-llvm", f"--opt={opt}", "-o", binary]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, env=env, timeout=240)
    require(result.returncode == 0, (command, result.stderr[-4000:]))
    frames = {"timer": ("timed",), "cancel": ("parked",), "cleanup": ("parked", "completed")}
    for frame in frames.get(case, ()):
        require(f"@keel_fn_{frame}.sl.resume(" in result.stdout, f"no stackless frame for {frame}")
    return binary


def execute(binary, env, mode, report, trace=False):
    proc = subprocess.run([binary], cwd=ROOT, env=dict(env, KOVA_TEST_CARRIERS=mode,
                          KOVA_FRAME_TRACE="1" if trace else "0"),
                          capture_output=True, text=True, timeout=45)
    if report:
        prefix = report / f"{binary.name}-{mode}"
        prefix.with_suffix(".stderr").write_text(proc.stderr)
        prefix.with_suffix(".stdout").write_text(proc.stdout)
    require(proc.returncode == 42, (binary, mode, proc.returncode, proc.stdout, proc.stderr[-1500:]))
    return proc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--report", type=Path, help="write native event logs and summary to this directory")
    args = parser.parse_args()
    compiler = args.compiler.resolve(strict=True)
    if args.report:
        args.report.mkdir(parents=True, exist_ok=True)
    summary = dict(compiler=digest(compiler), host=platform.platform(), complete=False,
                   sources={source.name: digest(source) for source in sorted(HERE.glob("*.kova"))},
                   adjacent_archives={file.name: digest(file) for file in
                                      (compiler.parent / "libkeel_rt.a", compiler.parent / "libkova_rt_core.a")
                                      if file.is_file()}, runs=[])

    def checkpoint():
        if args.report:
            (args.report / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")

    checkpoint()
    with tempfile.TemporaryDirectory(prefix="kova-m7-") as name:
        folder = Path(name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        env.update(KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0",
                   KEEL_GLOBAL_CACHE_DIR=str(folder / "cache"))
        for opt in (0, 2):
            timer = compile_case(compiler, "timer", opt, folder, env)
            drain = compile_case(compiler, "drain", opt, folder, env)
            cancel = compile_case(compiler, "cancel", opt, folder, env)
            for mode in MODES:
                proc = execute(timer, env, mode, args.report, trace=True)
                owner = re.fullmatch(r"owner ([1-9][0-9]*)\ndrained\n", proc.stdout)
                require(owner, proc.stdout)
                evidence = analyze(proc.stderr, int(owner[1]), mode)
                # The cleanup sample may require stackful fallback. Its
                # ordering evidence is independent of the timer trace.
                ordered = execute(drain, env, mode, args.report)
                require(tuple(ordered.stdout.splitlines()) == DRAIN, (mode, ordered.stdout))
                canceled = execute(cancel, env, mode, args.report, trace=True)
                control = re.fullmatch(r"owner ([1-9][0-9]*)\ncancel requested\ncanceled\ndrained\n",
                                       canceled.stdout)
                require(control, (mode, canceled.stdout))
                cancellation = analyze(canceled.stderr, int(control[1]), mode, tasks=1, cancel=True)
                run = dict(opt=opt, mode=mode, binary=digest(timer), drain_binary=digest(drain),
                           cancel_binary=digest(cancel), cancellation=cancellation,
                           drains=ordered.stdout.splitlines(), **evidence)
                print(json.dumps(run), flush=True)
                summary["runs"].append(run)
                checkpoint()
    summary["complete"] = True
    checkpoint()


if __name__ == "__main__":
    main()
