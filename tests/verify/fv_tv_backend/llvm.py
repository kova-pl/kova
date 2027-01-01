"""Symbolic execution of the small, unoptimized LLVM subset emitted for the probes.

Unsupported instructions and incomplete exploration are errors. Each execution
has private stack slots. i1 uses Bool, other integers use fixed-width BVs.
"""

from dataclasses import dataclass
import operator
import re

import z3 as z

from .numeric import ARITH, REL, UNSIGNED, bounds, widen


class Counterexample(AssertionError):
    def __init__(self, label, model):
        self.model = model
        super().__init__(f"{label}: {model}")


def prove(label, violation):
    solver = z.SolverFor("QF_BV")
    solver.set(timeout=15000)
    solver.add(z.simplify(violation))
    result = solver.check()
    if result == z.sat:
        model = solver.model()
        if not z.is_true(model.eval(violation, model_completion=True)):
            raise AssertionError(f"{label}: witness did not replay")
        raise Counterexample(label, model)
    if result != z.unsat:
        raise AssertionError(f"{label}: {solver.reason_unknown()}")


def functions(ir):
    return {name: (args, body) for name, args, body in re.findall(
        r"^define .*?@kova_fn_(?:stage1_fv_backend__)?(\w+)\((.*?)\).*? \{\n([\s\S]*?)^\}", ir, re.M)}


def overflow_pair(op, a, b, signed):
    w = a.size()
    if op == "shl":
        # For a count below w, 2w bits retain every shifted-out bit.
        value = a << b
        exact = widen(a, signed, w) << z.ZeroExt(w, b)
        return value, widen(value, signed, w) != exact
    value = ARITH[op](a, b)
    if op == "mul":
        # The discarded limbs must be the extension of the low limb.
        product = widen(a, signed, w) * widen(b, signed, w)
        low = z.Extract(w - 1, 0, product)
        return low, product != widen(low, signed, w)
    if signed:
        sign_change = (a < 0) != (value < 0)
        same_sign = (a < 0) == (b < 0)
        overflow = z.And(sign_change, same_sign if op == "add" else z.Not(same_sign))
    else:
        overflow = z.ULT(value, a) if op == "add" else z.ULT(a, b)
    return value, overflow


def intrinsic(inst, env):
    m = re.fullmatch(r"call .* @llvm\.([su])(add|sub|mul)\.(sat|with\.overflow)\.i(\d+)"
                     r"\(i\d+ (%\S+), i\d+ (%\S+)\)", inst)
    if not m:
        raise ValueError(inst)
    sign, op, kind, width, left, right = m.groups()
    a, b = env[left], env[right]
    signed = sign == "s"
    value, overflow = overflow_pair(op, a, b, signed)
    if kind == "with.overflow":
        return value, overflow
    lo, hi = bounds(int(width), signed)
    limit = z.If(a < 0, z.BitVecVal(lo, a.size()), z.BitVecVal(hi, a.size())) if signed else (
        hi if op == "add" else lo)
    return z.If(overflow, limit, value)


def operand(token, ty, env):
    if token.startswith("%"):
        return env[token]
    if ty == "ptr":
        return token  # opaque, never dereferenced by the slice probe
    if ty == "%enum.Color":
        # The payloadless enum has only one nonempty field, its i8 tag.
        if token == "zeroinitializer":
            return z.BitVecVal(0, 8)
        tag = re.fullmatch(r"\{ i8 (\d+), \[0 x i8\] zeroinitializer, "
                           r"\[0 x <8 x i8>\] zeroinitializer \}", token)
        if not tag:
            raise ValueError(token)
        return z.BitVecVal(int(tag[1]), 8)
    if token == "zeroinitializer":
        return tuple(operand("0", t, env) for t in ty[2:-2].split(", "))
    if token.startswith("{ "):
        return tuple(typed(item, env) for item in token[2:-2].split(", "))
    if ty == "i1":
        return z.BoolVal({"true": True, "false": False, "0": False}[token])
    return z.BitVecVal(int(token), int(ty[1:]))


def typed(text, env):
    ty, token = re.fullmatch(r"(\{ .*? \}|\S+) (.+)", text).groups()
    return operand(token, ty, env)


BINARY = {**ARITH, "ashr": operator.rshift, "shl": operator.lshift, "lshr": z.LShR,
          "and": operator.and_, "or": operator.or_, "xor": operator.xor}


def evaluate(inst, env, predecessor, path):
    op, _, rest = inst.partition(" ")
    if op == "call":
        return intrinsic(inst, env)
    if op == "getelementptr":
        return inst  # only the accompanying length is observed
    if op == "load":
        slot = rest.split(", ptr ")[1].split(",")[0]
        if slot not in env:
            prove(f"uninitialized load from {slot}", path)
            raise ValueError(f"no stored value for {slot}")
        return env[slot]
    if op == "extractvalue":
        arg, index = rest.rsplit(", ", 1)
        return typed(arg, env)[int(index)]
    if op == "insertvalue":
        arg, item, index = rest.rsplit(", ", 2)
        if arg == "%enum.Color zeroinitializer" and index == "0":
            return typed(item, env)
        pair = list(typed(arg, env))
        pair[int(index)] = typed(item, env)
        return tuple(pair)
    if op == "phi":
        choices = {label: val for val, label in re.findall(r"\[ (\S+), %(\S+) \]", rest)}
        return operand(choices[predecessor], rest.split()[0], env)
    if op == "select":
        return z.If(*(typed(arg, env) for arg in rest.split(", ")))
    if op in ("trunc", "sext", "zext"):
        arg, width = rest.split(" to i")
        x = typed(arg, env)
        if op == "trunc":
            return z.Extract(int(width) - 1, 0, x)
        if z.is_bool(x):
            x = z.If(x, z.BitVecVal(1, 1), z.BitVecVal(0, 1))
        return widen(x, op == "sext", int(width) - x.size())
    if op == "icmp":
        pred, rest = rest.split(" ", 1)
        fn = (UNSIGNED if pred.startswith("u") else REL)[pred[-2:]]
    else:
        fn = BINARY[op]
    flags = []
    while rest.startswith(("nsw ", "nuw ")):
        flag, rest = rest.split(" ", 1)
        flags.append(flag)
    ty, args = rest.split(" ", 1)
    a, b = (operand(t, ty, env) for t in args.split(", "))
    if op in ("shl", "lshr", "ashr"):
        prove(inst, z.And(path, z.UGE(b, a.size())))
    for flag in flags:
        _, overflows = overflow_pair(op, a, b, flag == "nsw")
        prove(inst, z.And(path, overflows))
    return fn(a, b)


@dataclass
class Exit:
    path: z.BoolRef
    value: object  # None denotes an explicit trap


@dataclass
class RangeLoad:
    dst: str
    ref: str
    path: z.BoolRef
    value: z.BitVecRef


def parse_blocks(body):
    blocks = {}
    for line in body.splitlines():
        line = line.partition(";")[0].strip()
        if line.endswith(":"):
            block = blocks[line[:-1]] = []
        elif line:
            block.append(line)
    return blocks


MARKER = re.compile(r"call void @llvm\.lifetime\.(start|end)\.p0\(ptr ([^)]+)\)")

# Kova lowers explicit panics and checked operations to the runtime trap ABI.
TRAP = re.compile(r"call void @(?:llvm\.trap\(\)|keel_trap(?:\(|_with_kind\(i32 \d+, )"
                  r"ptr (?:[@%][\w.]+|null)\))")


def execute(function, inputs, *, range_loads=None):
    args, body = function
    env = dict(zip(re.findall(r"%[\w.]+", args), inputs, strict=True))
    blocks = parse_blocks(body)
    obligations = {(label, line): [] for label, lines in blocks.items() for line in lines
                   if " nsw " in line or " nuw " in line or "@llvm.assume(" in line}
    pending = [("entry", None, z.BoolVal(True), env, 0)]
    while pending:
        label, pred, path, env, depth = pending.pop()
        if depth > 64:
            raise AssertionError(f"unresolved backedge at {label}")
        lines = blocks[label]
        for index, line in enumerate(lines):
            if (label, line) in obligations:
                obligations[label, line].append(path)
            dst, _, inst = line.rpartition(" = ")
            if TRAP.fullmatch(line):
                if lines[index + 1:] != ["unreachable"]:
                    # Report a concrete path if possible, reject the shape in either case.
                    prove(f"{line} must terminate with unreachable", path)
                    raise ValueError(f"unsupported trap block {label}")
                yield Exit(path, None)
                break
            marker = MARKER.fullmatch(line)
            if marker or inst.startswith("alloca "):
                # The next load must observe a store in this lifetime.
                env.pop(marker[2] if marker else dst, None)
                continue
            if inst.startswith("call void @llvm.assume("):
                # Never use the assumption itself as a premise.
                condition = typed(inst.split("(", 1)[1].removesuffix(")"), env)
                prove(inst, z.And(path, z.Not(condition)))
            elif inst.startswith("store "):
                item, addr = inst[6:].split(", ptr ")
                env[addr.split(",")[0]] = typed(item, env)
            elif inst.startswith("br "):
                targets = re.findall(r"label %([\w.]+)", inst)
                paths = [path]
                if inst.startswith("br i1 "):
                    cond = typed(inst[3:].split(",")[0], env)
                    paths = [z.simplify(z.And(path, p)) for p in (cond, z.Not(cond))]
                for target, edge in zip(targets, paths, strict=True):
                    if not z.is_false(edge):
                        pending.append((target, label, edge, env.copy(), depth + 1))
                break
            elif inst.startswith("ret "):
                yield Exit(path, typed(inst[4:], env))
                break
            elif inst == "unreachable":
                raise ValueError("unexplained unreachable")
            else:
                env[dst] = evaluate(inst, env, pred, path)
                if range_loads is not None and inst.startswith("load ") and "!range " in inst:
                    match = re.fullmatch(r"load i8, .*, !range !(\d+)", inst)
                    if not match or env[dst].size() != 8:
                        raise ValueError(inst)
                    range_loads.append(RangeLoad(dst, match[1], path, env[dst]))
        else:
            raise ValueError(f"unterminated block {label}")
    for site, paths in obligations.items():
        solver = z.SolverFor("QF_BV")
        solver.set(timeout=15000)
        solver.add(z.Or(*paths))
        if solver.check() != z.sat:
            raise AssertionError(f"unwitnessed precondition site: {site}")


def refine(function, probe, *, range_loads=None):
    name, _, inputs, expected, valid = probe
    exits = list(execute(function, inputs, range_loads=range_loads))
    prove(name + " coverage", z.Not(z.Or(*(e.path for e in exits))))
    for e in exits:
        if e.value is None:
            wrong = valid
        elif isinstance(expected, tuple):
            tag, payload = expected
            actual_tag, actual_payload = e.value
            wrong = z.Or(tag != actual_tag, z.And(tag, payload != actual_payload))
        else:
            wrong = z.Or(z.Not(valid), e.value != expected)
        violation = z.And(e.path, wrong)
        if name.endswith(("_checked_mul", "_saturating_mul")):
            # Prove the stronger lemma for an arbitrary double-width product.
            # Substitute only the exact term (wrong operands/signs won't match).
            x, y = inputs
            w = x.size()
            signed = name.startswith("i")
            product = widen(x, signed, w) * widen(y, signed, w)
            violation = z.substitute(violation, (product, z.BitVec("product", 2 * w)))
        prove(name, violation)
