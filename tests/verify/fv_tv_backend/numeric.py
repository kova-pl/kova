"""Source-level oracle and direct comparison lowerings. All operands are symbolic."""

import operator

import z3 as z

WIDTHS = (8, 16, 32, 64, 128)
ARITH = {"add": operator.add, "sub": operator.sub, "mul": operator.mul}
REL = {"eq": operator.eq, "ne": operator.ne, "lt": operator.lt, "le": operator.le,
       "gt": operator.gt, "ge": operator.ge}
UNSIGNED = {**REL, "lt": z.ULT, "le": z.ULE, "gt": z.UGT, "ge": z.UGE}


def bounds(width, signed):
    top = 1 << (width - int(signed))
    return (-top if signed else 0), top - 1


def widen(x, signed, extra):
    return (z.SignExt if signed else z.ZeroExt)(extra, x)


def arithmetic(mode, op, x, y, signed):
    # Exact even for u128 * u128 and negative unsigned differences.
    w = x.size()
    if op == "mul":
        product = widen(x, signed, w) * widen(y, signed, w)
        exact = widen(product, signed, 1)
    else:
        exact = ARITH[op](widen(x, signed, 2), widen(y, signed, 2))
    lo, hi = bounds(w, signed)
    fits = z.And(exact >= lo, exact <= hi)
    payload = z.Extract(w - 1, 0, exact)
    if mode == "wrapping":
        return payload
    if mode == "checked":
        return fits, payload
    # For a nonzero product the sign follows from the two factor signs.
    negative = exact < 0
    if op == "mul":
        negative = z.Xor(x < 0, y < 0) if signed else False
    limit = z.If(negative, z.BitVecVal(lo, w), z.BitVecVal(hi, w))
    return z.If(fits, payload, limit)


def narrow(x, signed, width, dst_signed):
    value = widen(x, signed, 1)
    lo, hi = bounds(width, dst_signed)
    return z.And(value >= lo, value <= hi), z.Extract(width - 1, 0, x)


def words(x):
    return z.Extract(127, 64, x), z.Extract(63, 0, x)


def win64(rel, x, y, signed, signed_low=False):
    # win64_body.kova: compare_cond(op, x.signed), then compare_cond(op, false).
    a, b = words(x)
    c, d = words(y)
    high = (REL if signed else UNSIGNED)[rel](a, c)
    low = (REL if signed_low else UNSIGNED)[rel](b, d)
    return z.If(a == c, low, high)


def arm64(rel, x, y, signed):
    # arm64_lower_ops.kova: subs; sbcs. Swap for GT/LE to avoid partial Z.
    if rel in ("gt", "le"):
        x, y = y, x
    a, b = words(x)
    c, d = words(y)
    if rel in ("eq", "ne"):
        equal = z.And(b == d, a == c)
        return equal if rel == "eq" else z.Not(equal)
    borrow = z.If(z.ULT(b, d), z.BitVecVal(1, 65), z.BitVecVal(0, 65))
    diff = z.ZeroExt(1, a) - z.ZeroExt(1, c) - borrow
    if signed:
        n = z.Extract(63, 63, diff) == 1
        v = z.And((a < 0) != (c < 0), n != (a < 0))
        less = n != v
    else:
        less = z.Extract(64, 64, diff) == 1
    return less if rel in ("lt", "gt") else z.Not(less)


def probes():
    """Generate a public function and its specification together for each type."""
    for w in WIDTHS:
        x, y = z.BitVecs("x y", w)
        for signed in (False, True):
            ty = ("i" if signed else "u") + str(w)
            args = f"x: {ty}, y: {ty}"
            for mode in ("checked", "wrapping", "saturating"):
                result = f"Option[{ty}]" if mode == "checked" else ty
                for op in ARITH:
                    name = f"{mode}_{op}"
                    body = f"({args}) -> {result} {{ return builtin.{name}(x, y) }}"
                    yield f"{ty}_{name}", body, (x, y), arithmetic(mode, op, x, y, signed), True
            count = widen(y, signed, 1)
            valid = z.And(count >= 0, count < w)
            for op, token, expected in (("shl", "<<", x << y),
                                        ("shr", ">>", x >> y if signed else z.LShR(x, y))):
                body = f"({args}) -> {ty} {{ return x {token} y }}"
                yield f"{ty}_{op}", body, (x, y), expected, valid
            for width in WIDTHS:
                for dst_signed in (False, True):
                    if width > w or (width == w and signed == dst_signed):
                        continue
                    dst = ("i" if dst_signed else "u") + str(width)
                    body = f"(x: {ty}) -> Option[{dst}] {{ return builtin.try_to[{dst}](x) }}"
                    yield f"{ty}_to_{dst}", body, (x,), narrow(x, signed, width, dst_signed), True
            if w == 128:
                for rel, compare in (REL if signed else UNSIGNED).items():
                    yield f"{ty}_{rel}", None, (x, y), compare(x, y), True
