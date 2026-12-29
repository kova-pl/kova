"""SMT specification and independent first-match decision tree for Kova patterns.

A constructor is (tag, *fields), with an empty tag for a tuple. Each guard
is an independent opaque input, as in Kova's static usefulness check.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

import z3 as z

if __package__:
    from .borrow import solve
else:
    from borrow import solve


@dataclass(frozen=True)
class Domain:
    name: str
    variants: dict[str, tuple[Domain, ...]] | None = None
    bounds: tuple[int, int] | None = None


BOOL = Domain("bool")
U8 = Domain("u8", bounds=(0, 255))
I8 = Domain("i8", bounds=(-128, 127))
I64 = Domain("i64", bounds=(-(1 << 63), (1 << 63) - 1))


def option(t):
    return Domain(f"Option[{t.name}]", {"None": (), "Some": (t,)})


def result(ok, err):
    return Domain(f"Result[{ok.name}, {err.name}]", {"Ok": (ok,), "Err": (err,)})


def product(*types):
    return Domain("(" + ", ".join(t.name for t in types) + ")", {"": types})


class Range(NamedTuple):
    lo: int
    hi: int
    inclusive: bool = False


class Arm(NamedTuple):
    pattern: object
    guarded: bool = False


class Witness(NamedTuple):
    value: object
    guards: tuple[bool, ...]


class TreeMismatch(AssertionError):
    def __init__(self, witness):
        self.witness = witness
        super().__init__(f"decision tree disagrees with first match on {witness}")


class Coverage(NamedTuple):
    missing: Witness | None
    selected: tuple[Witness | None, ...]

    @property
    def unreachable(self):
        return tuple(i for i, w in enumerate(self.selected) if w is None)


class Subject:
    """Bound every tag and integer. Only the selected payload is observable."""

    def __init__(self, domain, path, constraints):
        self.fields = {}
        self.tags = {}
        if domain == BOOL:
            self.key = z.Bool(path)
            return
        self.key = z.Int(path)
        if domain.variants is not None:
            for i, (tag, types) in enumerate(domain.variants.items()):
                self.tags[tag] = i
                self.fields[tag] = tuple(Subject(t, f"{path}_{i}_{j}", constraints)
                                         for j, t in enumerate(types))
            lo, hi = 0, len(self.tags) - 1
        else:
            lo, hi = domain.bounds
        constraints.extend((lo <= self.key, self.key <= hi))

    def predicate(self, pat):
        if pat == "_":
            return z.BoolVal(True)
        if self.tags:
            tag, *args = pat
            fields = self.fields[tag]
            return z.And(self.key == self.tags[tag],
                         *(f.predicate(p) for f, p in zip(fields, args, strict=True)))
        if isinstance(pat, Range):
            return z.And(self.key >= pat.lo,
                         self.key <= pat.hi if pat.inclusive else self.key < pat.hi)
        if type(pat) is not (bool if z.is_bool(self.key) else int):
            raise ValueError(pat)
        return self.key == pat

    def decode(self, model):
        key = model.eval(self.key, model_completion=True)
        if self.tags:
            tag = tuple(self.tags)[key.as_long()]
            return (tag, *(f.decode(model) for f in self.fields[tag]))
        return z.is_true(key) if z.is_bool(key) else key.as_long()


def matches(pat, value):
    """Concrete replay, also used on representatives of integer intervals."""
    if pat == "_":
        return True
    if isinstance(pat, Range):
        return pat.lo <= value < pat.hi + int(pat.inclusive)
    if isinstance(pat, tuple):
        return pat[0] == value[0] and all(matches(p, v) for p, v in
                                          zip(pat[1:], value[1:], strict=True))
    return pat == value


def replay(arms, witness):
    for i, arm in enumerate(arms):
        if matches(arm.pattern, witness.value) and (not arm.guarded or witness.guards[i]):
            return i
    return -1


def decision_tree(columns, rows, guards):
    """Specialize the first column, preserving source order at every leaf."""
    if not rows:
        return z.IntVal(-1)
    if not columns:
        choice = z.IntVal(-1)
        for i, _ in reversed(rows):
            choice = z.If(guards[i], i, choice)
        return choice

    head, *tail = columns
    if head.tags:
        choice = z.IntVal(-1)
        for tag, fields in head.fields.items():
            branch = []
            for i, (pat, *rest) in rows:
                if pat == "_":
                    branch.append((i, ["_"] * len(fields) + rest))
                elif pat[0] == tag:
                    branch.append((i, list(pat[1:]) + rest))
            subtree = decision_tree([*fields, *tail], branch, guards)
            choice = z.If(head.key == head.tags[tag], subtree, choice)
        return choice

    def specialize(value):
        branch = [(i, rest) for i, (pat, *rest) in rows if matches(pat, value)]
        return decision_tree(tail, branch, guards)

    if z.is_bool(head.key):
        return z.If(head.key, specialize(True), specialize(False))

    # All literals and ranges have constant membership between adjacent cuts.
    # Use mathematical integers so the cut just past i64::MAX cannot wrap.
    cuts = set()
    for _, patterns in rows:
        pat = patterns[0]
        if isinstance(pat, Range):
            cuts.update((pat.lo, pat.hi + int(pat.inclusive)))
        elif pat != "_":
            cuts.update((pat, pat + 1))
    if not cuts:
        return specialize(0)
    choice = specialize(min(cuts) - 1)
    for lower in sorted(cuts):
        choice = z.If(head.key >= lower, specialize(lower), choice)
    return choice


def analyze(domain, arms, *, tree_arms=None):
    """Return SAT witnesses, or None for each UNSAT query. Reject tree drift."""
    constraints = []
    subject = Subject(domain, "input", constraints)
    flags = [z.Bool(f"guard_{i}") for i in range(len(arms))]
    covered = z.BoolVal(False)
    selected = []
    for arm, flag in zip(arms, flags):
        hit = subject.predicate(arm.pattern)
        if arm.guarded:
            hit = z.And(hit, flag)
        selected.append(z.And(hit, z.Not(covered)))
        covered = z.Or(covered, hit)
    missing = z.Not(covered)

    def witness(query):
        model = solve(*constraints, query)
        if model is None:
            return None
        return Witness(subject.decode(model),
                       tuple(z.is_true(model.eval(f, model_completion=True)) for f in flags))

    implementation = arms if tree_arms is None else tree_arms
    guards = [f if a.guarded else z.BoolVal(True)
              for a, f in zip(implementation, flags, strict=True)]
    tree = decision_tree([subject], [(i, [a.pattern]) for i, a in enumerate(implementation)], guards)
    differs = z.Or((tree == -1) != missing,
                   *((tree == i) != condition for i, condition in enumerate(selected)))
    counterexample = witness(differs)
    if counterexample is not None:
        raise TreeMismatch(counterexample)

    coverage = Coverage(witness(missing), tuple(witness(query) for query in selected))
    for i, example in enumerate((coverage.missing, *coverage.selected), start=-1):
        if example is not None and replay(arms, example) != i:
            raise AssertionError("invalid witness", i, example)
    return coverage
