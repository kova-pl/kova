"""Run guarded commands as concrete BFS and as a symbolic transition relation."""
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import z3


def choose(condition, yes, no):
    if isinstance(condition, bool):
        return yes if condition else no
    if type(yes) is int and type(no) is int:
        yes = z3.BitVecVal(yes, 8)
    return z3.If(condition, yes, no)


@dataclass(frozen=True)
class Protocol:
    initial: dict
    steps: Callable
    properties: Callable
    coverage: Callable
    mutants: dict
    anchors: dict
    depth: int = 8


def explore(protocol, mutant):
    """Minimum concrete failure distances. No symbolic state IDs or SMT input."""
    initial = SimpleNamespace(**protocol.initial)
    seen = {tuple(vars(initial).values())}
    queue = [(initial, 0)]
    failures = {}
    covered = {}
    for state, distance in queue:
        for name, holds in protocol.properties(state).items():
            if not holds:
                failures.setdefault(name, distance)
        for name, reached in protocol.coverage(state).items():
            if reached:
                covered.setdefault(name, distance)
        if distance == protocol.depth:
            continue
        for _, enabled, updates in protocol.steps(state, mutant):
            if enabled:
                target = vars(state) | updates
                key = tuple(target.values())
                if key not in seen:
                    seen.add(key)
                    queue.append((SimpleNamespace(**target), distance + 1))
    return failures, covered


def symbolic(protocol, mutant, witnesses=None):
    """Unroll field equations independently. Optional covers are extra SAT queries."""
    solver = z3.SolverFor("QF_BV")
    solver.set(timeout=20000)
    fields = protocol.initial

    def frame(i):
        return SimpleNamespace(**{k: z3.BitVec(f"{k}_{i}", 8) for k in fields})

    states = [frame(0)]
    solver.add(*(vars(states[0])[k] == v for k, v in fields.items()))
    choices = []
    traces = {}
    for i in range(protocol.depth + 1):
        state = states[i]
        if solver.check() != z3.sat:
            raise AssertionError(f"empty or unknown frontier at {i}")
        for name, distance in (witnesses or {}).items():
            if distance == i and solver.check(protocol.coverage(state)[name]) != z3.sat:
                raise AssertionError(f"missing symbolic witness for {name} at {i}")
        pending = {name: z3.Not(holds) for name, holds in protocol.properties(state).items()
                   if name not in traces}
        # One UNSAT answer discharges every remaining goal at this prefix.
        while pending:
            result = solver.check(z3.Or(*pending.values()))
            if result == z3.unknown:
                raise AssertionError(solver.reason_unknown())
            if result == z3.unsat:
                break
            model = solver.model()
            violated = [name for name, bad in pending.items() if z3.is_true(model.eval(bad))]
            if not violated:
                raise AssertionError("SAT without a violated goal")
            for name in violated:
                traces[name] = replay(protocol, mutant, model, states, choices, name)
                del pending[name]
        if i == protocol.depth:
            break
        action = z3.BitVec(f"action_{i}", 8)
        choices.append(action)
        target = frame(i + 1)
        states.append(target)
        alternatives = []
        for index, (_, enabled, updates) in enumerate(protocol.steps(state, mutant)):
            if updates.keys() - fields.keys():
                raise ValueError(updates.keys() - fields.keys())
            equations = [vars(target)[k] == updates.get(k, vars(state)[k]) for k in fields]
            alternatives.append(z3.And(action == index, enabled, *equations))
        solver.add(z3.Or(*alternatives))
    return traces


def replay(protocol, mutant, model, states, choices, goal):
    state = SimpleNamespace(**protocol.initial)
    trace = []
    for i, action in enumerate(choices):
        steps = list(protocol.steps(state, mutant))
        label, enabled, updates = steps[model.eval(action).as_long()]
        state = SimpleNamespace(**(vars(state) | updates))
        actual = {k: model.eval(v).as_signed_long() for k, v in vars(states[i + 1]).items()}
        if not enabled or vars(state) != actual:
            raise AssertionError((label, state, actual))
        trace.append((label, actual))
    if protocol.properties(state)[goal]:
        raise AssertionError((goal, trace))
    return trace


def verify(test, protocol):
    test.assertGreaterEqual(protocol.depth, 6)
    test.assertGreaterEqual(len(protocol.mutants), 2)
    root = Path(__file__).resolve().parents[3]
    for path, fragments in protocol.anchors.items():
        with (root / path).open(encoding="utf-8", newline="\n") as source:
            body = source.read()
        for fragment in fragments:
            _, found, body = body.partition(fragment)
            test.assertTrue(found, f"missing or reordered in {path}: {fragment}")
    for mutant in [None, *protocol.mutants]:
        with test.subTest(mutant=mutant):
            failures, covered = explore(protocol, mutant)
            traces = symbolic(protocol, mutant, covered if mutant is None else None)
            test.assertEqual(failures, {k: len(v) for k, v in traces.items()}, traces)
            if mutant is None:
                test.assertEqual(traces, {})
                test.assertEqual(set(covered), set(protocol.coverage(SimpleNamespace(**protocol.initial))))
            else:
                test.assertTrue(traces.get(protocol.mutants[mutant]), traces)
