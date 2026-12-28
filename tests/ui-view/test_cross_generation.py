"""KOV-2014 external UI contract oracle. Emit KOV-2118 JSON on success."""
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ROWS = ("reparent", "siblings", "callback_close", "cancel_pending",
        "late_result", "view_snapshot", "slot_reuse")
TIMINGS = ("live", "detached", "remounted", "remounted_twice")


def expected(row, timing):
    """Golden fragments in dispatch order, including interleaved destructor calls."""
    events = ["mount:1", "publish:0"]
    events.extend({
        "siblings": ["callback:12", "drop:12", "callback:11"],
        "callback_close": ["callback:11", "callback:11", "unwind:11", "unwind:11", "drop:11"],
        "cancel_pending": ["drop:16"],
        "late_result": ["complete:17", "publish:8", "drop:17"],
    }.get(row, []))
    if timing == "live":
        events.append("drain:1")
        if row != "callback_close":
            events.append("callback:11")
        if row != "cancel_pending":
            events.append("complete:16")
            if row != "late_result":
                events.append("publish:66" if row == "view_snapshot" else "publish:7")
            events.append("drop:16")

    def stale(generation):
        events.append(f"drain:{generation}")
        if row != "cancel_pending":
            events.extend(["complete:16", "drop:16"])

    if timing == "detached":
        stale(1)
    if row not in ("callback_close", "slot_reuse"):
        events.append("drop:11")
    mount = "mount:2" if row == "reparent" else "mount:1"
    events.extend([mount, "publish:0", "complete:26", "publish:4", "drop:26"])
    if timing == "remounted":
        stale(2)
    if row == "slot_reuse":
        events.append("drop:11")
    if row == "reparent":
        events.append("route:2")
    events.extend(["callback:21", "drop:21"])
    if timing == "remounted_twice" or row == "slot_reuse":
        events.extend([mount, "publish:0", "complete:36", "publish:9", "drop:36"])
        if timing == "remounted_twice":
            stale(3)
        events.extend(["callback:31", "drop:31"])
    return events


def matrix(output):
    lines = iter(output.splitlines())
    results = []
    for i, row in enumerate(ROWS, 1):
        for j, timing in enumerate(TIMINGS):
            observed = []
            for want in [f"case:{i}:{j}"] + expected(row, timing):
                got = next(lines, None)
                if got != want:
                    raise AssertionError(f"{row}/{timing} after {observed}: expected {want}, got {got}")
                observed.append(got)
            trace = observed[1:]

            def values(kind):
                return [int(e.split(":")[1]) for e in trace if e.startswith(kind + ":")]

            drops = values("drop")
            results.append(dict(pattern=row, timing=timing, events=trace,
                                publish=values("publish"), delivery=values("callback"),
                                cleanup=drops, drop_counts=Counter(drops)))
    extra = list(lines)
    if extra or len(results) != 28:
        raise AssertionError(f"{len(results)} cases, unexpected trailing events {extra}")
    return results


def check_rejections(compiler, env):
    rejected = {}
    for name, code in (("group", "E0712"), ("suspend", "E0912"),
                       ("callback", "E0912"), ("captured", "E0912")):
        path = HERE / "reject" / (name + ".kova")
        result = subprocess.run([compiler, "check", "--format=json", path], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=60)
        diagnostics = result.stdout + result.stderr
        if result.returncode != 1:
            raise AssertionError(f"{path}: expected {code}, rc={result.returncode}\n{diagnostics}")
        errors = {diag["code"] for target in json.loads(result.stdout)["targets"]
                  for diag in target["diagnostics"] if diag["severity"] == "error"}
        if errors != {code}:
            raise AssertionError(f"{path}: expected {code}, got {errors}\n{diagnostics}")
        rejected[name] = code
    return rejected


def main():
    compiler = sys.argv[1] if len(sys.argv) > 1 else os.environ["KOVA_BIN"]
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
               KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"))
    output = subprocess.check_output(
        [compiler, "run", "--opt=0", HERE / "cross_generation.kova"],
        cwd=ROOT, env=env, text=True, timeout=180)
    cases = matrix(output)
    print(json.dumps(dict(ticket="KOV-2014", scope="external-ui-model",
                          rejected=check_rejections(compiler, env), passed=len(cases), cases=cases), indent=2))


if __name__ == "__main__":
    main()
