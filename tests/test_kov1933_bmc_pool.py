import unittest

from models.resource_pool import sys_model_oracle as pool
from tools.fv_verify.bmc_apps import graph, check


def compare(variant, workers=2):
    initial = pool.PoolState(0, 0, ("Idle",) * workers)
    phases = ("Idle", "Waiting", "Holding", "Faulted")

    def values(s):
        return dict(used=s.in_use, faulted=s.faulted,
                    **{f"worker{i}": phases.index(p) for i, p in enumerate(s.workers)})

    def successors(s):
        for label, target in pool.enabled_transitions(s, 1, variant):
            event, actor = label[:-1].split("(")
            yield actor, event, target

    def unique(s):
        owners = s.workers.count("Holding") + s.workers.count("Faulted")
        return owners <= 1 and owners == s.in_use and s.faulted == s.workers.count("Faulted")

    schedule = graph(initial, 4, successors, values,
                     dict(capacity=lambda s: 0 <= s.in_use <= 1, unique=unique))
    result = check(schedule)
    reference = pool.check_safety(1, workers, variant)
    stem = reference.counterexample_stem
    shortest = min((len(t["steps"]) for t in result["counterexamples"].values()), default=None)
    if shortest != (len(stem) - 1 if stem else None):
        raise ValueError("pool oracle disagreement")
    return dict(result, shortest=shortest, enumeration=[s.action for s in stem[1:]])


class PoolTests(unittest.TestCase):
    def test_competition(self):
        self.assertIsNone(compare("buggy_capacity_breach", 1)["shortest"])
        result = compare("buggy_capacity_breach")
        self.assertEqual(result["shortest"], 4)
        for goal in ("unique", "capacity"):
            steps = result["counterexamples"][goal]["steps"]
            self.assertEqual({s["actor"] for s in steps if s["action"].startswith("acquire#")},
                             {"w0", "w1"})

    def test_release(self):
        result = compare("buggy_double_free")
        self.assertEqual(result["shortest"], 1)
        self.assertEqual(result["counterexamples"]["capacity"]["bindings"]["used"], -1)
        safe = compare("safe")
        self.assertEqual(safe["status"], "bounded_safe")
        self.assertEqual(safe["unchecked"], ["liveness", "fairness"])

    def test_repeat_after_valid_return(self):
        # The unconstrained shortest failure releases from initial Idle.
        # Also force a full lease cycle before the second release.
        events = ("request", "acquire", "release", "release")
        for variant, expected in (("safe", "bounded_safe"), ("buggy_double_free", "failed")):
            def advance(pair):
                i, state = pair
                for label, target in pool.enabled_transitions(state, 1, variant):
                    if label == events[i] + "(w0)":
                        yield "w0", events[i], (i + 1, target)

            schedule = graph((0, pool.PoolState(0, 0, ("Idle",))), 4, advance,
                             lambda p: dict(pc=p[0], used=p[1].in_use),
                             dict(balance=lambda p: p[1].in_use >= 0))
            self.assertEqual(check(schedule)["status"], expected)
