"""Instantiate stage1 --emit-smt2 goals at states supplied by a bounded explorer.

Requires z3-solver. The compiler owns all expression and path semantics. An
unsatisfiable query excludes a violation only at the supplied state, for this
one goal. Callers must check every goal, including well-definedness.
"""
from dataclasses import dataclass
import re

import z3


@dataclass(frozen=True)
class Binding:
    symbol: str
    ty: str

    def equality(self, value):
        if self.ty == "bool" and type(value) is bool:
            return z3.Bool(self.symbol) == value
        if not re.fullmatch(r"[iu](8|16|32|64)", self.ty):
            raise ValueError(f"unsupported binding: {self.ty}")
        width = int(self.ty[1:])
        low = -(1 << (width - 1)) if self.ty.startswith("i") else 0
        if type(value) is not int or not low <= value < low + (1 << width):
            raise ValueError(f"{value!r} outside {self.ty}")
        return z3.BitVec(self.symbol, width) == value


class BoundedGoal:
    """A scalar VC and its explicit state-variable to SMT parameter mapping."""

    def __init__(self, script, bindings):
        if "(set-logic QF_BV)" not in script or "(check-sat)" not in script:
            raise ValueError("unsupported or missing scalar VC")
        params = dict(re.findall(
            r"^\(declare-const (p_\w+) (Bool|\(_ BitVec \d+\))\)$", script, re.M))
        metadata = re.findall(
            r"^; kova-param smt_name=(\w+) kova_type=(\w+) bits=(\d+) signed=(true|false)$",
            script, re.M)
        self.bindings = dict(bindings)
        if len(params) != len(bindings) or set(params) != {b.symbol for b in bindings.values()}:
            raise ValueError("expected exactly all scalar parameters")
        expected = {(b.symbol, b.ty, "1" if b.ty == "bool" else b.ty[1:],
                     "true" if b.ty.startswith("i") else "false") for b in bindings.values()}
        if len(metadata) != len(params) or set(metadata) != expected:
            raise ValueError("parameter type or signedness mismatch")
        for b in bindings.values():
            sample = b.equality(False if b.ty == "bool" else 0)
            if sample.arg(0).sort().sexpr() != params[b.symbol]:
                raise ValueError(f"width mismatch for {b.symbol}")
        self.assertions = tuple(z3.parse_smt2_string(script))
        if not self.assertions:
            raise ValueError("empty VC")

    def first_violation(self, states):
        """Consume an existing bounded trace in order, without scheduling it."""
        for step, state in enumerate(states):
            replay = self.check(state)
            if replay is not None:
                return {"step": step, "state": dict(state), "smt2": replay}
        return None

    def check(self, state):
        """Return a standalone SMT-LIB replay for a violation, else None."""
        solver = z3.SolverFor("QF_BV")
        solver.add(*self.assertions)
        for key, binding in self.bindings.items():
            solver.add(binding.equality(state[key]))
        status = solver.check()
        if status == z3.unknown:
            raise RuntimeError(solver.reason_unknown())
        if status == z3.sat:
            return solver.to_smt2() + "(get-model)\n"
        return None
