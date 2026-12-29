"""Replay SAT assignments independently of the SMT relation before export."""
import re

from .bmc_receipt import encode
from .bmc_transition import require


def location(spans, key):
    span = spans.get(key)
    if span is None:
        return None
    return dict(span, file=re.split(r"[/\\]", span["file"])[-1])


def public(values):
    return {k: "[redacted]" if re.search("secret|password|token|credential|private|api.key", k, re.I)
            else v for k, v in values.items()}


def decode(schedule, goal, depth, path):
    model = schedule.model
    require(type(depth) is int and 0 <= depth <= model["check"]["max_steps"])
    require(type(path) is dict and set(path) == {"states", "actions"})
    require(goal in schedule.targets)
    for key, size in (("states", depth + 1), ("actions", depth)):
        require(type(path[key]) is list and len(path[key]) == size)
        require(all(type(i) is int and 0 <= i < len(model[key]) for i in path[key]))
    states = [model["states"][i] for i in path["states"]]
    require(states[0]["id"] in model["init"])
    spans = {s["id"]: s for s in model["source_map"]}
    steps = []
    for i, index in enumerate(path["actions"]):
        action = model["actions"][index]
        before, after = states[i:i+2]
        require((before["id"], after["id"]) == (action["from"], action["to"]))
        require(before["id"] not in model["terminal"])
        changes = {k: [v, after["values"][k]] for k, v in before["values"].items()
                   if v != after["values"][k]}
        require(set(action["frame"]) == before["values"].keys() - changes.keys())
        key = action["id"]
        steps.append(dict(step=i, actor=action["actor"], action=key,
                          inputs=public(schedule.inputs.get(key, {})), changes=public(changes),
                          source=location(spans, key)))
    target = next((g for g in model["safety_goals"] if g["id"] == goal), None)

    def violates(sid):
        if target:
            return sid not in target["holds_in"]
        return (goal == "deadlock" and sid not in model["terminal"]
                and all(a["from"] != sid for a in model["actions"]))

    require(violates(states[-1]["id"]) and not any(violates(s["id"]) for s in states[:-1]))
    source = location(spans, goal) or (steps[-1]["source"] if steps else None) or {}
    return dict(verdict="FAILED", status="failed", evidence_class="counterexample",
                exit_code=10, proved=False, ok=False, goal_status="failed",
                function="z3-bmc", goal=goal, file=source.get("file"),
                line=source.get("start_line"), col=source.get("start_column"),
                bindings=public(states[-1]["values"]), initial=public(states[0]["values"]),
                states=[s["id"] for s in states], steps=steps)


def validate_trace(schedule, goal, depth, trace):
    """Reconstruct IDs and require canonical equality including all metadata."""
    actions = {a["id"]: i for i, a in enumerate(schedule.actions)}
    try:
        path = dict(states=[schedule.states[s] for s in trace["states"]],
                    actions=[actions[s["action"]] for s in trace["steps"]])
        require(encode(trace) == encode(decode(schedule, goal, depth, path)))
    except (TypeError, KeyError, IndexError) as exc:
        raise ValueError("malformed counterexample") from exc
