"""Map a checked cancellation prefix onto the KOV-1876 Sim fixture."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from .bmc_apps import check, graph
from .bmc_evidence import validate_trace

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "tests/fixtures/bmc_model/cancel_replay.kova.in"


def cancellation(mode):
    returns = {"leak": 0, "clean": 1, "double": 2}[mode]

    def advance(state):
        pc, held = state
        if pc == 0:
            yield "worker", "claim", (1, 1)
        elif pc == 1:
            yield "worker", "suspend", (2, held)
        elif pc == 2:
            yield "controller", "cancel", (3, held)
        elif pc < 3 + returns:
            yield "worker", "return", (pc + 1, held - 1)
        elif pc == 3 + returns:
            yield "worker", "finish", (6, held)

    return graph((0, 0), 6, advance, lambda s: dict(pc=s[0], held=s[1]),
                 dict(ownership=lambda s: s[1] >= 0 and (s[0] != 6 or s[1] == 0)))


def replay(mode):
    schedule = cancellation(mode)
    report = check(schedule)
    trace = report["counterexamples"].get("ownership")
    if trace:
        validate_trace(schedule, "ownership", len(trace["steps"]), trace)
        steps = trace["steps"]
    elif mode == "clean":
        # Single, deterministic control path. No fabricated SAT evidence.
        steps = [dict(action=a["id"], actor=a["actor"]) for a in schedule.actions]
    else:
        raise ValueError("missing failure")
    events = [s["action"].split("#")[0] for s in steps]
    if events[:3] != ["claim", "suspend", "cancel"]:
        raise ValueError("unsupported cancellation prefix")
    unmapped = [s for s, e in zip(steps, events) if e not in ("claim", "suspend", "cancel", "return")]
    cleanup = "\n                    ".join("left -= 1" for e in events if e == "return")
    source = TEMPLATE.read_text(encoding="utf-8").replace("// CLEANUP", cleanup)
    records = [f"expected.ledger.record(7003, 1, {i + 1})" for i in range(events.count("return"))]
    lines, sim = run_sim(source.replace("// EXPECTED_RETURNS", "\n    ".join(records)))
    observed = [line[4:] for line in lines if line.startswith("OBS ")]
    outcome, = [line[7:] for line in lines if line.startswith("RESULT ")]
    decisions = sim["data"]["decisions"]
    expected = [dict(kind="STEP_TASK", subject=1, value=i) for i in (1, 2, 3)]
    expected.append(dict(kind="INJECT_CANCEL", subject=1, value=1))
    if (decisions != expected
            or outcome != mode or observed != [e for e in events if e in ("claim", "suspend", "cancel", "return")]):
        raise ValueError("incomplete or divergent Sim replay")
    return dict(report, outcome=outcome, unmapped=unmapped, decisions=decisions,
                build=sim["build_id"], version=sim["schema_version"],
                dropped=sim["coverage"]["dropped"], events=observed)


def run_sim(source):
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "main.kova"
        src.write_text(source,
                       encoding="utf-8", newline="\n")
        compiler = os.getenv("KOVA_BIN", ROOT / "build/local-dev/kova")
        binary = Path(tmp) / ("replay.exe" if os.name == "nt" else "replay")
        for command in ([compiler, "build", src, "-o", binary], [binary]):
            run = subprocess.run(command, timeout=240, capture_output=True, encoding="utf-8")
            if run.returncode:
                raise ValueError(f"{command[0]} exited {run.returncode}: {run.stderr[-2000:]}")
    lines = run.stdout.splitlines()
    sim, = [json.loads(line[4:]) for line in lines if line.startswith("SIM ")]
    if (sim["coverage"]["dropped"] or sim["coverage"]["missing"]
            or sim["data"]["hash_verified"] is not True or sim["status"] != "ok"
            or not sim["build_id"] or sim["schema_version"] != 1):
        raise ValueError("incomplete Sim replay")
    return lines, sim
