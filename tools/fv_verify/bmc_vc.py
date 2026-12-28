"""Instantiate stage1 --emit-smt2 goals at states supplied by a bounded explorer.

Uses z3-solver when installed, otherwise the z3 executable. The compiler owns all expression and path semantics. An
unsatisfiable query excludes a violation only at the supplied state, for this
one goal. Callers must check every goal, including well-definedness.
"""
from dataclasses import dataclass
import re
import os
import shutil

import subprocess

try:
    import z3
except ModuleNotFoundError as exc:
    if exc.name != "z3":
        raise
    z3 = None


def run_smt2(script):
    """Evaluate SMT-LIB via the CLI, failing closed on solver errors."""
    z3_env = os.environ.get("Z3_BIN")
    solver = shutil.which(z3_env) if z3_env else shutil.which("z3")
    if not solver:
        raise RuntimeError("z3 not installed in environment")
    proc = subprocess.run([solver, "-in", "-smt2"], input=script, capture_output=True,
                          text=True, timeout=25)
    if proc.returncode or "(error " in proc.stdout:
        raise RuntimeError((proc.stderr or proc.stdout)[:1000])
    return proc.stdout.splitlines()


@dataclass(frozen=True)
class Binding:
    symbol: str
    ty: str

    def equality(self, value):
        if self.ty == "bool" and type(value) is bool:
            return f"(= {self.symbol} {str(value).lower()})"
        if not re.fullmatch(r"[iu](8|16|32|64)", self.ty):
            raise ValueError(f"unsupported binding: {self.ty}")
        width = int(self.ty[1:])
        low = -(1 << (width - 1)) if self.ty.startswith("i") else 0
        if type(value) is not int or not low <= value < low + (1 << width):
            raise ValueError(f"{value!r} outside {self.ty}")
        return f"(= {self.symbol} (_ bv{value % (1 << width)} {width}))"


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
            b.equality(False if b.ty == "bool" else 0)
            sort = "Bool" if b.ty == "bool" else f"(_ BitVec {b.ty[1:]})"
            if sort != params[b.symbol]:
                raise ValueError(f"width mismatch for {b.symbol}")
        self.prefix, _, tail = script.partition("(check-sat)")
        if tail.strip() or "(assert " not in self.prefix:
            raise ValueError("expected a single nonempty VC")

    def first_violation(self, states):
        """Consume an existing bounded trace in order, without scheduling it."""
        for step, state in enumerate(states):
            replay = self.check(state)
            if replay is not None:
                return {"step": step, "state": dict(state), "smt2": replay}
        return None

    def check(self, state):
        """Return a standalone SMT-LIB replay for a violation, else None."""
        return self.check_many([state])[0]

    def check_many(self, states):
        """Reuse the same VC for a batch of independent states."""
        constraints = ["".join(f"(assert {b.equality(state[k])})\n"
                               for k, b in self.bindings.items()) for state in states]
        if z3 is None:
            statuses = run_smt2(self.prefix + "".join(
                f"(push 1)\n{c}(check-sat)\n(pop 1)\n" for c in constraints))
        else:
            solver = z3.SolverFor("QF_BV")
            solver.from_string(self.prefix)
            statuses = []
            for c in constraints:
                solver.push()
                solver.from_string(c)
                statuses.append(str(solver.check()))
                solver.pop()
        if len(statuses) != len(constraints) or any(s not in ("sat", "unsat") for s in statuses):
            raise RuntimeError(f"inconclusive solver response: {statuses[:5]}")
        return [self.prefix + c + "(check-sat)\n(get-model)\n" if status == "sat" else None
                for c, status in zip(constraints, statuses)]
