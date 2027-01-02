"""An action ID is one atomic actor step with a fixed environment choice.

Interleavings are sequential. They give no hardware memory guarantees.
"""
from .bmc_model import validate


def member(symbol, indices):
    terms = " ".join(f"(= {symbol} {i})" for i in indices)
    return f"(or {terms})" if terms else "false"


class Schedule:
    def __init__(self, model, inputs=None, deadlock=False):
        self.model = validate(model)
        self.states = {s["id"]: i for i, s in enumerate(model["states"])}
        self.actions = model["actions"]
        self.inputs = inputs or {}
        self.targets = {g["id"]: set(self.states) - set(g["holds_in"])
                        for g in model["safety_goals"]}
        if deadlock:
            if "deadlock" in self.targets:
                raise ValueError("ambiguous deadlock goal")
            self.targets["deadlock"] = (set(self.states) - set(model["terminal"])
                                        - {a["from"] for a in self.actions})

    def at(self, depth, ids):
        return member(f"s{depth}", sorted(self.states[key] for key in ids))

    def initial(self):
        return "(declare-const s0 Int)\n(assert " + self.at(0, self.model["init"]) + ")"

    def step(self, i):
        # Action index uniquely determines actor, inputs and both full valuations.
        edges = [f"(and (= a{i} {j}) (= s{i} {self.states[a['from']]}) "
                 f"(= s{i+1} {self.states[a['to']]}))" for j, a in enumerate(self.actions)]
        relation = "(or " + " ".join(edges) + ")" if edges else "false"
        return f"(declare-const a{i} Int)\n(declare-const s{i+1} Int)\n(assert {relation})"
