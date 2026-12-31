"""Ground pure scalar contract expressions over a finite v1 state universe."""
from itertools import product
from operator import eq, ne, lt, le, gt, ge

from . import bmc_model


class GroundingBudgetExceeded(Exception):
    """The cumulative state and input product exceeds the grounding limit."""


class Trap(Exception):
    """A well-definedness condition failed on an evaluated path."""


def require(ok, reason="unsupported or incomplete contract binding"):
    if not ok:
        raise bmc_model.ValidationError(reason)


def bounds(ty):
    require(ty in ("i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64"))
    size = 1 << int(ty[1:])
    low = -size // 2 if ty.startswith("i") else 0
    return low, low + size - 1


def arithmetic(op, ty, x, y=None, mode="trapping"):
    low, high = bounds(ty)
    if op == "value":
        require(low <= x <= high)
        return x
    if op in ("div", "rem"):
        if y == 0:
            raise Trap(op + "_by_zero")
        if op == "div" and x == low < 0 and y == -1:
            raise Trap("signed_div_overflow")
        q = abs(x) // abs(y) * (-1 if (x < 0) != (y < 0) else 1)
        return q if op == "div" else x - y * q
    if op in ("shl", "shr"):
        if not 0 <= y < int(ty[1:]):
            raise Trap("invalid_shift")
        value = x << y if op == "shl" else x >> y
        mode = "wrapping"
    else:
        value = {"add": lambda: x + y, "sub": lambda: x - y,
                 "mul": lambda: x * y, "neg": lambda: -x}[op]()
    if low <= value <= high:
        return value
    if mode == "wrapping":
        return low + (value - low) % (high - low + 1)
    if mode == "saturating":
        return min(high, max(low, value))
    raise Trap("checked_overflow" if mode == "checked" else "arithmetic_overflow")


COMPARE = {"eq": eq, "ne": ne, "lt": lt, "le": le, "gt": gt, "ge": ge}


def compile_expr(node, types):
    """Check both operands eagerly, evaluate WD only under the active path."""
    require(type(node) is list and len(node) >= 2)
    op, *args = node
    if op in ("old", "input"):
        require(len(args) == 1 and (op, args[0]) in types)
        key = (op, args[0])
        return types[key], lambda env: env[key]
    if op == "const":
        ty, value = args
        if ty == "bool":
            require(type(value) is bool)
        else:
            require(type(value) is int)
            arithmetic("value", ty, value)
        return ty, lambda env: value
    require(len(args) == (1 if op == "neg" else 2))
    ty, lhs = compile_expr(args[0], types)
    if op == "neg":
        bounds(ty)
        return ty, lambda env: arithmetic(op, ty, lhs(env))
    other, rhs = compile_expr(args[1], types)
    require(ty == other)
    if op in ("and", "or", "implies"):
        require(ty == "bool")
        if op == "and":
            return ty, lambda env: lhs(env) and rhs(env)
        if op == "or":
            return ty, lambda env: lhs(env) or rhs(env)
        return ty, lambda env: not lhs(env) or rhs(env)
    bounds(ty)
    if op in COMPARE:
        return "bool", lambda env: COMPARE[op](lhs(env), rhs(env))
    require(op in ("add", "sub", "mul", "div", "rem", "shl", "shr"))
    return ty, lambda env: arithmetic(op, ty, lhs(env), rhs(env))


def lower(document, obligations=None):
    """Expand each guarded, simultaneous update into atomic concrete actions."""
    if document.get("schema") != "kova.bmc.contracts.v1":
        return bmc_model.validate(document), {}
    require(set(document) == {"schema", "model", "types", "contracts"})
    model = bmc_model.validate(document["model"])
    types = document["types"]
    require(not model["actions"] and set(types) == {v["id"] for v in model["variables"]})
    for var in model["variables"]:
        low, high = bounds(types[var["id"]])
        require(low <= var["min"] <= var["max"] <= high)
    states = {tuple(sorted(s["values"].items())): s["id"] for s in model["states"]}
    require(len(states) == len(model["states"]))
    actions, inputs, spans = [], {}, list(model["source_map"])
    contracts = document["contracts"]
    require(type(contracts) is dict and contracts)
    work = 0
    for index, (name, clause) in enumerate(sorted(contracts.items())):
        require(name and set(clause) == {"actor", "inputs", "requires", "writes", "source"})
        require(clause["actor"] in [a["id"] for a in model["actors"]])
        require(type(clause["source"]) is dict and "id" not in clause["source"])
        env_types = {("old", k): t for k, t in types.items()}
        domains = {}
        count = len(states)
        for k, (ty, lo, hi) in sorted(clause["inputs"].items()):
            low, high = bounds(ty)
            require(type(lo) is type(hi) is int and low <= lo <= hi <= high)
            env_types["input", k] = ty
            domains[k] = range(lo, hi + 1)
            count *= hi - lo + 1
        work += count
        if work > 50000:
            raise GroundingBudgetExceeded("grounding budget exceeded")
        ty, guard = compile_expr(clause["requires"], env_types)
        require(ty == "bool")
        writes = {}
        for k, expr in clause["writes"].items():
            ty, writes[k] = compile_expr(expr, env_types)
            require(types.get(k) == ty)
        # Validate spans even for permanently disabled actions.
        probe = dict(model, source_map=spans[:len(model["source_map"])] +
                     [dict(clause["source"], id=name)], actors=model["actors"] + [{"id": name}])
        bmc_model.validate(probe)
        rows = []
        for before, sid in sorted(states.items()):
            if sid in model["terminal"]:
                continue
            for values in product(*domains.values()):
                choice = dict(zip(domains, values))
                env = {("old", k): v for k, v in before}
                env.update({("input", k): v for k, v in choice.items()})
                enabled = guard(env)
                if not enabled:
                    rows.append((env, False, dict(before)))
                    continue
                after = dict(before)
                after.update({k: expr(env) for k, expr in writes.items()})
                rows.append((env, True, after))
                target = states.get(tuple(sorted(after.items())))
                require(target is not None, "missing post-state mapping")
                ident = f"{name}#{len(actions)}"
                inputs[ident] = choice
                actions.append({"id": ident, "actor": clause["actor"], "from": sid,
                                "to": target, "frame": [k for k, v in before if after[k] == v]})
                spans.append(dict(clause["source"], id=ident))
        if obligations is not None and rows:
            obligations.append(contract_function(index, clause, env_types, rows))
    return bmc_model.validate(dict(model, actions=actions, source_map=spans)), inputs


def format_int_literal(value, ty):
    """Format a validated integer constant as a typed Kova literal expression."""
    low, high = bounds(ty)
    require(type(value) is int and low <= value <= high)
    if ty.startswith("i") and value == low:
        return f"(({low + 1} as {ty}) - (1 as {ty}))"
    return f"({value} as {ty})"


def contract_function(index, clause, types, rows):
    """Recheck the entire truth table through native HirContract and its WD VCs.

    Use only generated identifiers, typed integers and fixed operator tokens.
    Include disabled bindings so an incorrect guard cannot silently lose edges.
    """
    names = {key: f"p{i}" for i, key in enumerate(types)}
    fields = [key for op, key in types if op == "old"]
    params = [f"{name}: {types[key]}" for key, name in names.items()]
    params += ["enabled: bool"] + [f"v{i}: {types['old', k]}" for i, k in enumerate(fields)]
    operators = dict(add="+", sub="-", mul="*", div="/", rem="%", shl="<<", shr=">>",
                     eq="==", ne="!=", lt="<", le="<=", gt=">", ge=">=", **{"and": "&&", "or": "||"})

    def render(expr):
        op, *args = expr
        if op in ("input", "old"):
            return names[op, args[0]]
        if op == "const":
            return str(args[1]).lower() if args[0] == "bool" else format_int_literal(args[1], args[0])
        if op == "neg":
            return f"(-{render(args[0])})"
        left, right = map(render, args)
        if op == "implies":
            return f"(!{left} || {right})"
        return f"({left} {operators[op]} {right})"

    table = []
    for env, enabled, after in rows:
        terms = [f"{name} == {format_int_literal(env[key], types[key])}" for key, name in names.items()]
        terms.append("enabled" if enabled else "!enabled")
        terms.extend(f"v{i} == {format_int_literal(after[k], types['old', k])}" for i, k in enumerate(fields))
        table.append("(" + " && ".join(terms) + ")")
    checks = [f"enabled == {render(clause['requires'])}"]
    for i, k in enumerate(fields):
        value = render(clause["writes"].get(k, ["old", k]))
        checks.append(f"(!enabled || v{i} == {value})")
    return (f"@requires({' || '.join(table)})\n@ensures(res => {' && '.join(checks)})\n"
            f"pub fn transition_{index}({', '.join(params)}) -> bool {{ return true }}\n")
