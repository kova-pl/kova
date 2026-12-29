"""Turn finite-workload completion into a bounded safety obligation."""
from functools import reduce
from operator import or_

from .engine import Protocol


def workload(model):
    # A scheduler step must do work until completion. A stranded state
    # stutters with a visible fault instead of disappearing from the frontier.
    def steps(state, mutant):
        guards = []
        for name, enabled, updates in model.steps(state, mutant):
            guards.append(enabled)
            yield name, enabled, dict(updates, tick=state.tick + 1)
        yield "stranded", reduce(or_, guards) == False, dict(blocked=1)

    def properties(state):
        return dict(model.safe(state), deadlock=state.blocked == 0,
                    completion=(state.tick < model.depth) | model.terminal(state))

    return Protocol(dict(model.initial, tick=0, blocked=0), steps, properties,
                    model.covers, model.mutants, model.anchors, depth=model.depth)
