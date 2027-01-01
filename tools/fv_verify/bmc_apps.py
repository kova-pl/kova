"""Bounded application checks with replay-validated SAT traces."""
import os

from .bmc_evidence import decode
from .bmc_schedule import Schedule
from .bmc_solver import solve


def check(schedule):
    depth = schedule.model["check"]["max_steps"]
    _, results = solve(schedule, depth, os.environ.get("Z3_BIN", "z3"))
    traces = {}
    for goal in schedule.targets:
        row = results[goal]
        if row["status"] == "failed":
            traces[goal] = decode(schedule, goal, row["completed_depth"], row["path"])
        elif row["status"] != "bounded_safe" or (row["completed_depth"] != depth
                and row.get("empty_frontier") != row["completed_depth"] + 1):
            raise ValueError("incomplete check")
    return dict(depth=depth, proved=False, unchecked=["liveness", "fairness"],
                status="failed" if traces else "bounded_safe", counterexamples=traces)


def graph(initial, depth, successors, values, goals):
    """Ground hashable states in breadth-first order, preserving actor choices."""
    ids = {initial: "s0"}
    pending = [(initial, 0)]
    actions = []
    for state, distance in pending:
        if distance == depth:
            break
        before = values(state)
        for actor, event, target in successors(state):
            if target not in ids:
                ids[target] = f"s{len(ids)}"
                pending.append((target, distance + 1))
            after = values(target)
            actions.append({"id": f"{event}#{len(actions)}", "actor": actor,
                            "from": ids[state], "to": ids[target],
                            "frame": [k for k in before if before[k] == after[k]]})
    states = [dict(id=i, values=values(s)) for s, i in ids.items()]
    variables = []
    for key in values(initial):
        domain = [s["values"][key] for s in states]
        variables.append(dict(id=key, min=min(domain), max=max(domain)))
    return Schedule(dict(schema="kova.bmc.model.v1", init=["s0"], terminal=[], source_map=[],
                         actors=[dict(id=a) for a in sorted({a["actor"] for a in actions})],
                         states=states, actions=actions, variables=variables,
                         check=dict(kind="bounded_safety", max_steps=depth,
                                    disclaimer="Bounded results are not unbounded proofs."),
                         safety_goals=[dict(id=g, holds_in=[ids[s] for s in ids if ok(s)])
                                       for g, ok in goals.items()]))
