"""Check the bridge's integer contracts and marked stack slots on emitted CFGs."""

from functools import lru_cache
import re

import z3 as z

from . import llvm


def check_interval(bits, low, high, count):
    """Half-open, potentially wrapping LLVM range vs the full source domain."""
    value = z.BitVec("source_tag", bits)
    if not 0 < count <= 1 << bits:
        raise ValueError("source domain does not fit tag")
    reachable = z.ULT(z.ZeroExt(1, value), count)
    inside = z.ULT(value - low, (high - low) % (1 << bits))
    llvm.prove("!range", z.And(reachable, z.Not(inside)))


def check_ranges(ir):
    # The bridge attaches range to a tag load after a known store. Check
    # every legal tag, even tags other than the constant in this fixture.
    domains = {"color": 4, "truth": 3}  # Option[bool] includes None = 2.
    bit = z.BitVec("source_bool", 1)
    llvm.refine(llvm.functions(ir)["truth"],
                ("truth", None, (bit == 1,), z.ZeroExt(7, bit), True))
    seen = []
    for name, (_, body) in llvm.functions(ir).items():
        for width, ref in re.findall(r"load i(\d+), .*?!range !(\d+)", body):
            match = re.search(rf"^!{ref} = !\{{i{width} (-?\d+), i{width} (-?\d+)\}}$", ir, re.M)
            if not match:
                raise ValueError(f"missing or unsupported !range !{ref}")
            check_interval(int(width), *map(int, match.groups()), domains[name])
            seen.append(name)
    if set(seen) != domains.keys() or len(seen) != ir.count("!range "):
        raise AssertionError(f"missing or uncovered ranges: {seen}")


def check_arithmetic(ir):
    functions = llvm.functions(ir)
    x, start, end, size = z.BitVecs("x start end size", 64)
    take = z.BitVec("take", 1) == 1
    # Leave the length word unconstrained, including foreign negative lengths.
    length = functions["length"]
    valid = z.And(start >= 0, start <= end, z.ULE(end, size))
    llvm.refine(length, ("length", None, (("ptr", size), start, end), end - start, valid))
    branch = functions["branch"]
    # Execute the entire finite loop on both arms, including the final exit.
    expected = z.If(take, x + 1, x) + sum(i + 2 for i in range(4))
    llvm.refine(branch, ("branch", None, (x, take), expected, True))
    for keyword, required in ((" nsw ", (1, 1)), ("call void @llvm.assume(", (1, 0))):
        counts = [body.count(keyword) for _, body in (length, branch)]
        if sum(counts) != ir.count(keyword) or any(n < k for n, k in zip(counts, required)):
            raise AssertionError(f"missing or uncovered {keyword}: {counts}")


POINTER = re.compile(r'\bptr (%(?:"[^"]+"|[\w.$]+))')


def check_lifetimes(name, body):
    """Search the product of CFG and slot liveness, overapproximating branches.

    Each violation concerns a single slot. Projecting onto that slot gives
    3 * block_count states (dead, uninitialized, initialized) at block entry,
    so even with backedges a shortest failing walk needs no more steps.
    Check all slots in parallel with liveness and initialization masks.
    Returning implicitly ends any remaining live slots.
    """
    blocks = llvm.parse_blocks(body)
    ids = {label: i for i, label in enumerate(blocks)}
    markers = llvm.MARKER.findall(body)
    slots = sorted({slot for _, slot in markers})
    if body.count("@llvm.lifetime.") != len(markers):
        raise ValueError("unknown lifetime marker")
    if not slots:
        return 0
    allocas = set(re.findall(r"^  (\S+) = alloca ", body, re.M))
    if not set(slots) <= allocas:
        raise ValueError(f"unrecognized lifetime pointer in {name}")
    masks = {slot: 1 << i for i, slot in enumerate(slots)}
    graph = []
    for lines in blocks.values():
        events = []
        for line in lines:
            marker = llvm.MARKER.fullmatch(line)
            if marker:
                action, slot = marker.groups()
                events.append((action, masks[slot]))
            else:
                for slot in POINTER.findall(line):
                    if slot in masks:
                        if not (line.startswith("store ") or " = load " in line):
                            raise ValueError(f"unsupported alias or escape: {line}")
                        events.append(("store" if line.startswith("store ") else "load", masks[slot]))
        term = lines[-1]
        if not term.startswith(("br ", "ret ", "unreachable")):
            raise ValueError(term)
        targets = tuple(ids[t] for t in re.findall(r"label %([\w.]+)", term))
        graph.append((tuple(events), targets))
    try:
        prove_graph(tuple(graph), ids["entry"], len(slots))
    except llvm.Counterexample as error:
        raise llvm.Counterexample(f"{name} lifetime {slots}", error.model) from error
    return len(slots)


@lru_cache(maxsize=128)
def prove_graph(graph, entry, width):
    # Reuse proofs only for identical CFGs with identical per-slot events.
    pc = z.BitVecVal(entry, len(graph).bit_length())
    live = z.BitVecVal(0, width)
    initialized = z.BitVecVal(0, width)
    errors = []
    for step in range(3 * len(graph)):
        successor = z.BitVecVal(len(graph), pc.size())  # absorbing exit
        next_live, next_initialized = live, initialized
        branch = z.BitVec(f"edge_{step}", 1)
        for index, (events, targets) in enumerate(graph):
            here = pc == index
            state, stored = live, initialized
            for action, mask in events:
                if action == "start":
                    errors.append(z.And(here, state & mask != 0))
                    state = state | mask
                    stored = stored & ~mask
                elif action == "load":
                    errors.append(z.And(here, stored & mask == 0))
                else:
                    errors.append(z.And(here, state & mask == 0))
                    if action == "end":
                        state = state & ~mask
                        stored = stored & ~mask
                    elif action == "store":
                        stored = stored | mask
            next_live = z.If(here, state, next_live)
            next_initialized = z.If(here, stored, next_initialized)
            if targets:
                target = z.BitVecVal(targets[0], pc.size())
                if len(targets) == 2:
                    target = z.If(branch == 1, target, z.BitVecVal(targets[1], pc.size()))
                successor = z.If(here, target, successor)
        pc, live, initialized = successor, next_live, next_initialized
    llvm.prove("lifetime", z.Or(*errors))
