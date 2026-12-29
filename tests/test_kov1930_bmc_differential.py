"""Compare projections of the production SMT relation with frozen BFS observations."""
from itertools import product
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from tools.fv_verify import small_domain_enum as oracle, bmc_transition
from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_solver import session_run, solve
from test_kov1927_bmc_transition import contracts

FIXTURES = Path(__file__).parent / "fixtures/bmc_small_domain"


def graph(model):
    keys = [v.id for v in model.variables]
    states = list(product(*(range(v.minimum, v.maximum + 1) for v in model.variables)))
    ids = {s: f"s{i}" for i, s in enumerate(states)}
    actions = []
    for s in states:
        for t in model.transitions:
            if t.guard(s):
                target = t.update(s)
                actions.append({"id": f"{t.id}#{ids[s]}", "actor": "worker", "from": ids[s],
                                "to": ids[target], "frame": [k for k, x, y in zip(keys, s, target) if x == y]})
    return Schedule(dict(schema="kova.bmc.model.v1", actors=[dict(id="worker")],
                         check=dict(max_steps=model.max_depth, kind="bounded_safety",
                                    disclaimer="Bounded results are not unbounded proofs."),
                         variables=[dict(id=v.id, min=v.minimum, max=v.maximum) for v in model.variables],
                         states=[dict(id=ids[s], values=dict(zip(keys, s))) for s in states],
                         actions=actions, source_map=[], terminal=[], init=[ids[s] for s in model.initial_states],
                         safety_goals=[dict(id=g.id, holds_in=[ids[s] for s in states if g.allowed(s)])
                                       for g in model.safety_properties]))


def layers(schedule, bound):
    def project(session, *symbols):
        session.send("(push 1)")
        rows = set()
        while session.sat():
            row = tuple(session.value(s) for s in symbols)
            rows.add(row)
            block = " ".join(f"(= {s} {v})" for s, v in zip(symbols, row))
            session.send(f"(assert (not (and {block})))")
        session.send("(pop 1)")
        return rows

    def observe(session):
        session.send(schedule.initial())
        seen, result = set(), []
        for i in range(bound + 1):
            frontier = {x for x, in project(session, f"s{i}")} - seen
            seen |= frontier
            edges = set()
            if i < bound:
                session.send(schedule.step(i))
                edges = {(x, a, y) for x, a, y in project(session, f"s{i}", f"a{i}", f"s{i+1}")
                         if x in frontier}
            result.append((frontier, seen.copy(), edges))
        return result

    return session_run("z3", 10000, observe)[1]


@unittest.skipUnless(shutil.which("z3"), "requires Z3")
class DifferentialTests(unittest.TestCase):
    def test_frozen(self):
        for name, model in oracle.MODELS.items():
            baseline = json.loads((FIXTURES / (name + ".json")).read_text(encoding="utf-8"))["observation"]
            schedule = graph(model)
            states = [s["values"] for s in schedule.model["states"]]
            actions = [a["id"] for a in schedule.actions]
            observed = layers(schedule, 3)
            self.assertEqual(len(observed), len(baseline["depths"]))
            for (frontier, seen, edges), ref in zip(observed, baseline["depths"]):
                self.assertEqual(frontier, {states.index(v) for v in ref["frontier_states"]})
                self.assertEqual(seen, {states.index(v) for v in ref["reachable_states"]})
                self.assertEqual(edges, {(states.index(e["from"]), actions.index(
                    f"{e['id']}#s{states.index(e['from'])}"), states.index(e["to"])) for e in ref["edges"]})
            for bound in range(4):
                results = solve(schedule, bound)[1]
                for goal in baseline["safety_properties"]:
                    d = goal["first_failure_depth"]
                    result = results[goal["id"]]
                    self.assertEqual(result.get("status"), "failed" if d is not None and d <= bound
                                     else "bounded_safe")
                    if "path" in result:
                        self.assertEqual(len(result["path"]["actions"]), d)

    def test_minimal_mutants(self):
        # One field, two states, one step. Dropping the sole frame admits a change.
        doc = contracts()
        m = doc["model"]
        m["states"].pop()
        m["terminal"] = ["s1"]
        m["variables"][0].update(min=-1, max=0)
        m["states"][0]["values"]["count"] = -1
        m["states"][1]["values"]["count"] = 0
        step = doc["contracts"]["step"]
        step.update(inputs={}, writes={}, requires=["lt", ["old", "count"], ["const", "i8", 0]])
        schedule = Schedule(*bmc_transition.lower(doc))
        expected = layers(schedule, 1)
        self.assertEqual(expected[0][2], {(0, 0, 0)})
        with patch.dict(bmc_transition.COMPARE, lt=lambda x, y: x % 256 < y % 256):
            self.assertNotEqual(layers(Schedule(*bmc_transition.lower(doc)), 1), expected)
        original = schedule.step
        with patch.object(schedule, "step", lambda i: original(i).replace("(= s1 0)", "(or (= s1 0) (= s1 1))")):
            self.assertNotEqual(layers(schedule, 1), expected)
