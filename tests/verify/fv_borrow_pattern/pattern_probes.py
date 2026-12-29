"""Render typed SMT inputs as small, isolated Kova match expressions."""

from functools import cache

import z3 as z

if __package__:
    from .borrow import solve
    from .pattern import BOOL, I8, I64, U8, Arm, Domain, Range, option, product, result
else:
    from borrow import solve
    from pattern import BOOL, I8, I64, U8, Arm, Domain, Range, option, product, result


EVENT = Domain("Event", {"Event.Quit": (), "Event.Data": (BOOL,), "Event.Pair": (BOOL, BOOL)})
NONE = ("None",)
QUIT = ("Event.Quit",)


@cache
def alternatives(interval):
    """Certify the lowering used by compilers without range-pattern syntax."""
    if not 0 < interval.hi - interval.lo + int(interval.inclusive) <= 256:
        raise ValueError("live probes require small nonempty ranges")
    values = list(range(interval.lo, interval.hi))
    if interval.inclusive:
        values.append(interval.hi)
    x = z.Int("literal")
    spec = z.And(interval.lo <= x, x <= interval.hi if interval.inclusive else x < interval.hi)
    counterexample = solve(spec != z.Or(*(x == value for value in values)))
    if counterexample is not None:
        raise AssertionError((interval, counterexample))
    return " | ".join(map(str, values))


def render(pattern, *, native=False):
    if isinstance(pattern, Range):
        if native:
            return f"{pattern.lo}..{'=' if pattern.inclusive else ''}{pattern.hi}"
        return alternatives(pattern)
    if isinstance(pattern, tuple):
        tag, *fields = pattern
        if not fields:
            return tag
        return tag + "(" + ", ".join(render(p, native=native) for p in fields) + ")"
    return str(pattern).lower()


def program(ty, arms, *, native=False):
    params = [f"x: {ty.name}"]
    lines = []
    for i, arm in enumerate(arms):
        guard = ""
        if arm.guarded:
            params.append(f"cond{i}: bool")
            guard = f" if cond{i}"
        lines.append(f"        {render(arm.pattern, native=native)}{guard} => {i},")
    header = [
        "package probe",
        "enum Event { Quit, Data(bool), Pair(bool, bool) }",
        f"fn choose({', '.join(params)}) -> i64 {{",
        "    return match x {",
    ]
    return "\n".join([*header, *lines, "    }", "}", ""]), len(header) + 1


def partitions():
    yield "bool", BOOL, [True, False]
    yield "option", option(BOOL), [NONE, ("Some", True), ("Some", False)]
    yield "event", EVENT, [
        QUIT, ("Event.Data", False), ("Event.Data", True),
        ("Event.Pair", True, "_"), ("Event.Pair", False, "_"),
    ]
    yield "nested", option(result(BOOL, EVENT)), [
        NONE, ("Some", ("Ok", False)), ("Some", ("Ok", True)),
        ("Some", ("Err", QUIT)), ("Some", ("Err", ("Event.Data", "_"))),
        ("Some", ("Err", ("Event.Pair", "_", "_"))),
    ]
    yield "result", result(option(BOOL), product(BOOL, BOOL)), [
        ("Ok", NONE), ("Ok", ("Some", "_")), ("Err", ("", True, "_")),
        ("Err", ("", False, True)), ("Err", ("", False, False)),
    ]
    yield "tuple", product(option(BOOL), result(BOOL, BOOL)), [
        ("", NONE, "_"), ("", ("Some", "_"), ("Ok", True)),
        ("", ("Some", "_"), ("Ok", False)), ("", ("Some", "_"), ("Err", "_")),
    ]
    yield "unsigned", U8, [Range(0, 127), 127, Range(128, 255, True)]
    yield "signed", I8, [Range(-128, 0), Range(0, 127, True)]


def cases():
    for name, ty, patterns in partitions():
        arms = [Arm(p) for p in patterns]
        first = patterns[0]
        guarded = Arm(first, guarded=True)
        yield name, ty, arms
        for i in range(len(arms)):
            yield f"{name}_omit_{i}", ty, arms[:i] + arms[i + 1:]
        yield name + "_guard_gap", ty, [guarded, *arms[1:]]
        yield name + "_retry", ty, [guarded, *arms]
        yield name + "_shadow", ty, [arms[0], guarded, *arms[1:], Arm("_")]
        yield name + "_after_wild", ty, [Arm("_"), arms[-1]]

    yield "guarded_wild", BOOL, [Arm("_", True), Arm(False)]
    yield "independent_guards", BOOL, [Arm(True, True), Arm(True, True), Arm("_")]
    yield "duplicate_with_hole", option(BOOL), [Arm(NONE), Arm(NONE)]
    yield "payload_union", option(BOOL), [
        Arm(("Some", True)), Arm(("Some", False)), Arm(("Some", "_")), Arm(NONE),
    ]
    yield "overlap", product(BOOL, BOOL), [
        Arm(("", True, "_")), Arm(("", "_", False)), Arm(("", True, False)),
        Arm(("", False, True)), Arm("_"),
    ]
    yield "interval_union", I64, [
        Arm(Range(-4, 0)), Arm(Range(0, 4, True)), Arm(Range(-2, 3)), Arm("_"),
    ]
    yield "partial_interval", U8, [
        Arm(Range(10, 18)), Arm(Range(16, 20)), Arm(18), Arm("_"),
    ]
    yield "exclusive_boundary", I64, [Arm(Range(-3, 0)), Arm(0), Arm("_")]
    yield "inclusive_boundary", I64, [Arm(Range(-3, 0, True)), Arm(0), Arm("_")]
    yield "nested_range", option(U8), [
        Arm(("Some", Range(0, 4)), True), Arm(("Some", 2)),
        Arm(("Some", Range(3, 6, True))), Arm(("Some", 6)), Arm(NONE),
    ]
    yield "tuple_range", product(I8, BOOL), [
        Arm(("", Range(-4, 4), True)), Arm(("", 3, True)), Arm(("", 4, True)), Arm("_"),
    ]
