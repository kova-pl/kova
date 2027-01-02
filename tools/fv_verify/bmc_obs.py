"""Controlled replay evidence. Quarantine applies to a trace, never to unrelated facts."""
from . import bmc_cancel, bmc_refund
from .bmc_evidence import validate_trace
from .bmc_receipt import digest, encode

CODES = ("read", "reserve", "pay", "lost_ack", "retry")


def refund_capture(variant, report):
    trace = report["counterexamples"]["payout"]
    validate_trace(bmc_refund.schedule(variant), "payout", len(trace["steps"]), trace)
    commands = []
    for step in trace["steps"]:
        actor = step["actor"]
        event = step["action"].split("#")[0]
        subject = ("a", "b").index(actor) + 1
        code = CODES.index(event) + 1
        commands.append(f"assert(log.push(STEP_TASK, {subject}, {code}))")
        if event in ("reserve", "read"):
            commands.extend(["assert(external + 60 <= 100)", f"ready_{actor} = true"])
        elif event == "retry":
            commands.extend([f"assert(unknown_{actor})", "external += 60"])
        else:
            commands.extend([f"assert(ready_{actor})", f"ready_{actor} = false", "external += 60"])
            if event == "lost_ack":
                commands.append(f"unknown_{actor} = true")
        commands.extend([f"sim.ledger.record(7010, {subject}, {code})",
                         f'println("OBS {actor} {event}")'])
    template = bmc_cancel.TEMPLATE.with_name("refund_replay.kova.in").read_text(encoding="utf-8")
    source = template.replace("// EVENTS", "\n    ".join(commands))
    expected = [f"expected.ledger.record(7010, {('a', 'b').index(actor) + 1}, {CODES.index(event) + 1})"
                for actor, event in report["events"]]
    lines, sim = bmc_cancel.run_sim(source.replace("// EXPECTED", "\n    ".join(expected)))
    return dict(build=sim["build_id"], version=sim["schema_version"],
                dropped=sim["coverage"]["dropped"], decisions=sim["data"]["decisions"],
                events=[line[4:] for line in lines if line.startswith("OBS ")],
                outcome="overpaid" if "RESULT overpaid" in lines else "within_limit")


def compare(variant, trace, build, observation=None):
    """Compare against a pinned Sim build and model. Only retain allowlisted evidence."""
    cancellation = variant in ("leak", "double")
    if cancellation:
        schedule = bmc_cancel.cancellation(variant)
        goal = "ownership"
    else:
        schedule = bmc_refund.schedule(variant)
        goal = "payout"
    validate_trace(schedule, goal, len(trace["steps"]), trace)
    actions = [(s["actor"], s["action"].split("#")[0]) for s in trace["steps"]]
    if cancellation:
        events = [e for _, e in actions if e in ("claim", "suspend", "cancel", "return")]
        decisions = [dict(kind="STEP_TASK", subject=1, value=i) for i in (1, 2, 3)]
        decisions.append(dict(kind="INJECT_CANCEL", subject=1, value=1))
        outcome = variant
    else:
        events = [f"{a} {e}" for a, e in actions]
        decisions = [dict(kind="STEP_TASK", subject=("a", "b").index(a) + 1,
                          value=CODES.index(e) + 1) for a, e in actions]
        outcome = "overpaid"

    classification = "model_violation"
    if observation is not None:
        obs = observation
        if (type(build) is not str or not build or type(obs.get("version")) is not int
                or not all(obs.get(k) for k in ("events", "build", "decisions", "outcome"))
                or type(obs.get("dropped")) is not int or obs["dropped"] != 0
                or len(obs["events"]) < len(events) or len(obs["decisions"]) < len(decisions)):
            classification = "unobserved"
        elif (obs["version"] != 1 or obs["build"] != build or obs["outcome"] != outcome
              or obs["events"] != events or encode(obs["decisions"]) != encode(decisions)):
            classification = "model_deviation"
        else:
            classification = "runtime_reproduction"
    return dict(case=variant, goal=goal, depth=len(actions), trace=digest(trace),
                build=digest(build), classification=classification, proved=False,
                quarantined=classification != "runtime_reproduction", unchecked=["liveness", "fairness"])


def review(previous, variant, trace, build, fresh):
    """Release corroborated evidence only. The original violation remains a failure."""
    current = compare(variant, trace, build, fresh)
    if (previous["classification"] not in ("model_violation", "model_deviation", "unobserved")
            or previous["quarantined"] is not True or current["quarantined"]
            or any(current[k] != previous[k] for k in ("case", "trace", "build"))):
        raise ValueError("review lacks matching runtime evidence")
    return dict(current, reviewed_from=previous["classification"])
