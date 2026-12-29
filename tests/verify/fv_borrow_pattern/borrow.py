"""Symbolic transitions for one overlapping, non-Copy place on a CFG path."""

from enum import IntEnum, auto
from typing import NamedTuple

import z3 as z


class Op(IntEnum):
    READ = auto()
    SHARED = auto()
    MUT = auto()
    END_SHARED = auto()
    END_MUT = auto()
    USE_VIEW = auto()
    RETURN_VIEW = auto()
    MOVE = auto()
    PARTIAL_MOVE = auto()
    REPLACE = auto()
    LEAVE = auto()
    CAPTURE_SEND = auto()
    CAPTURE_LOCAL = auto()
    SUSPEND = auto()
    MIGRATE = auto()
    SPAWN = auto()


LIVE, MOVED, PARTIAL, GONE = range(4)
EMPTY, SEND, LOCAL = range(3)


class State(NamedTuple):
    owner: z.ArithRef
    shared: z.ArithRef
    exclusive: z.ArithRef
    env: z.ArithRef

    @classmethod
    def fresh(cls, tag):
        return cls(*(z.Int(f"{tag}_{field}") for field in cls._fields))

    def initial(self):
        return z.And(self.owner == LIVE, self.shared == 0, self.exclusive == 0, self.env == EMPTY)

    def invariant(self):
        return z.And(
            self.owner >= LIVE, self.owner <= GONE, self.env >= EMPTY, self.env <= LOCAL,
            self.shared >= 0, self.exclusive >= 0, self.exclusive <= 1,
            z.Implies(self.exclusive > 0, self.shared == 0),
            z.Implies(self.shared + self.exclusive > 0, self.owner == LIVE),
        )


class Place(NamedTuple):
    # An external slice handle may outlive this frame. A stack owner may not.
    external: z.BoolRef
    writable: z.BoolRef


def one_of(op, *choices):
    return z.Or(*(op == c for c in choices))


def transition(s, op, t, place, mutant=None):
    """Return the update relation and first diagnostic (zero means admitted).

    Input is a path after overlap and backwards liveness analysis. END means
    last use or whole-holder kill. PARTIAL is a whole-place access with a
    moved field, never an access to an independent sibling.
    """
    moving = one_of(op, Op.MOVE, Op.PARTIAL_MOVE)
    suspend = one_of(op, Op.SUSPEND, Op.MIGRATE)
    uses = one_of(op, Op.READ, Op.SHARED, Op.MUT, Op.MOVE, Op.PARTIAL_MOVE)
    invalidates = one_of(op, Op.MOVE, Op.PARTIAL_MOVE, Op.REPLACE, Op.LEAVE)
    borrowed = s.shared + s.exclusive > 0

    # -1 denotes malformed input events, e.g. use without a holder.
    rules = [
        (-1, z.Or(op < min(Op), op > max(Op))),
        (-1, z.And(op == Op.END_SHARED, s.shared == 0)),
        (-1, z.And(op == Op.END_MUT, s.exclusive == 0)),
        (-1, z.And(op == Op.SPAWN, s.env == EMPTY)),
        (-1, z.And(op == Op.REPLACE, s.owner == GONE)),
        (-1, z.And(one_of(op, Op.USE_VIEW, Op.RETURN_VIEW), z.Not(borrowed))),
        (203, z.And(one_of(op, Op.MUT, Op.REPLACE), z.Not(place.writable),
                    mutant != "write_immutable")),
        (713, z.And(moving, place.external)),
        (208, z.And(uses, s.owner != LIVE, z.If(moving, mutant != "repeat_move", mutant != "read_moved"))),
        (712, z.And(invalidates, borrowed, mutant != "invalidate_live")),
        (712, z.And(one_of(op, Op.READ, Op.SHARED, Op.MUT), s.exclusive > 0,
                    z.Or(op != Op.MUT, mutant != "double_mut"),
                    z.Or(op != Op.READ, mutant != "read_exclusive"))),
        (712, z.And(op == Op.MUT, s.shared > 0, mutant != "mut_after_shared")),
        (712, z.And(op == Op.RETURN_VIEW, z.Not(place.external), mutant != "escape_stack")),
        (912, z.And(suspend, s.exclusive > 0, mutant != "suspend_mut")),
        (912, z.And(suspend, s.shared > 0, z.Not(place.external), mutant != "suspend_short")),
        (912, z.And(op == Op.SUSPEND, s.env == LOCAL, mutant != "suspend_local")),
        (945, z.And(one_of(op, Op.SPAWN, Op.MIGRATE), s.env == LOCAL, mutant != "drop_send")),
    ]
    diagnostic = z.IntVal(0)
    for code, reject in reversed(rules):
        diagnostic = z.If(reject, code, diagnostic)

    update = z.And(
        t.owner == z.If(op == Op.MOVE, MOVED,
                   z.If(op == Op.PARTIAL_MOVE, PARTIAL,
                   z.If(op == Op.LEAVE, GONE, z.If(op == Op.REPLACE, LIVE, s.owner)))),
        t.shared == s.shared + z.If(op == Op.SHARED, 1, z.If(op == Op.END_SHARED, -1, 0)),
        t.exclusive == s.exclusive + z.If(op == Op.MUT, 1, z.If(op == Op.END_MUT, -1, 0)),
        t.env == z.If(op == Op.CAPTURE_SEND, SEND, z.If(op == Op.CAPTURE_LOCAL, LOCAL,
                 z.If(op == Op.SPAWN, EMPTY, s.env))),
    )
    return update, diagnostic


def violation(s, op, t, place):
    """Safety specification, independent of the switchable admission rules."""
    return z.Or(
        z.Not(t.invariant()),
        z.And(one_of(op, Op.READ, Op.SHARED, Op.MUT, Op.USE_VIEW, Op.RETURN_VIEW),
              s.owner != LIVE),
        z.And(op == Op.READ, s.exclusive != 0),
        z.And(one_of(op, Op.MOVE, Op.PARTIAL_MOVE), s.owner != LIVE),
        z.And(one_of(op, Op.MUT, Op.REPLACE), z.Not(place.writable)),
        z.And(op == Op.RETURN_VIEW, z.Not(place.external)),
        z.And(one_of(op, Op.MOVE, Op.PARTIAL_MOVE), place.external),
        z.And(op == Op.REPLACE, s.shared + s.exclusive != 0),
        z.And(one_of(op, Op.SUSPEND, Op.MIGRATE),
              z.Or(s.exclusive != 0, z.And(z.Not(place.external), s.shared != 0))),
        z.And(one_of(op, Op.SUSPEND, Op.SPAWN, Op.MIGRATE), s.env == LOCAL),
    )


def solve(*constraints):
    solver = z.Solver()
    solver.set(timeout=10000)
    solver.add(*constraints)
    result = solver.check()
    if result == z.unknown:
        raise AssertionError(solver.reason_unknown())
    return solver.model() if result == z.sat else None


def prove():
    """Induction over arbitrary path length and unbounded shared counts."""
    s, t = State.fresh("s"), State.fresh("t")
    op = z.Int("op")
    place = Place(*z.Bools("external writable"))
    update, diagnostic = transition(s, op, t, place)
    for name, query in [
        ("base", (s.initial(), z.Not(s.invariant()))),
        ("step", (s.invariant(), update, diagnostic == 0, violation(s, op, t, place))),
    ]:
        counterexample = solve(*query)
        if counterexample is not None:
            raise AssertionError(f"{name} failed: {counterexample}")


def verdict(ops, *, external=False, writable=True):
    """Solve a concrete trace. Stop at the first rejected operation."""
    s = State.fresh(0)
    prefix = [s.initial()]
    for i, op in enumerate(ops, 1):
        t = State.fresh(i)
        update, code = transition(s, op, t, Place(external, writable))
        prefix.append(update)
        model = solve(*prefix)
        if model is None:
            raise AssertionError(f"inconsistent updates for {ops}")
        error = model.eval(code).as_long()
        if error == -1:
            raise ValueError(f"malformed trace {ops} at {op.name}")
        if error:
            return f"E{error:04d}"
        s = t
    return "OK"


def counterexample(mutant, depth=4):
    """BMC from the real entry state, with no invariant assumed after entry."""
    s = State.fresh(0)
    place = Place(*z.Bools("external writable"))
    path = [s.initial()]
    ops = []
    for i in range(1, depth + 1):
        op = z.Int(f"op{i}")
        ops.append(op)
        t = State.fresh(i)
        update, code = transition(s, op, t, place, mutant)
        path.extend([update, code == 0])
        model = solve(*path, violation(s, op, t, place))
        if model is not None:
            return (tuple(Op(model.eval(o).as_long()) for o in ops),
                    {k: z.is_true(model.eval(v, model_completion=True))
                     for k, v in place._asdict().items()})
        s = t
    return None
