"""CBPIR v1 reader and concrete execution of the probe's structured subset.

Instruction and block IDs are pod-local, ExtraU32 indices are module-global.
Only block roots (and tails) execute. Walking InstTab in serialization order
would execute both arms of guards and unwind actions before registration.
"""

from dataclasses import dataclass
import re
import struct

NONE = 0xFFFFFFFF
AUX = 0x4000
MAY_SUSPEND = 8
HAS_DEFER = 32


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


@dataclass(frozen=True)
class Inst:
    op: int
    flags: int
    result: int
    ty: int
    a: int
    b: int
    c: int
    span: int
    scope: int


@dataclass
class Block:
    roots: list
    tail: int
    cleanups: list
    roots_offset: int


@dataclass
class Pod:
    entry: int
    flags: int
    blocks: list
    inst: list
    offset: int


class Module:
    def __init__(self, blob):
        require(struct.unpack_from("<4sHH", blob) == (b"CBPR", 1, 64), "expected CBPIR v1")
        offsets = {}

        def section(index, fmt):
            kind, size, offset, count = struct.unpack_from("<IIQQ", blob, 64 + 24 * index)
            end = offset + size * count
            require(kind == index + 1 and size == struct.calcsize("<" + fmt)
                    and end <= len(blob), f"invalid section {index}")
            offsets[index] = offset
            return list(struct.iter_unpack("<" + fmt, blob[offset:end]))

        strings = blob[struct.unpack_from("<Q", blob, 72)[0]:]
        self.sym = [strings[a:a + n].decode("utf-8") for a, n, *_ in section(1, "4I")]
        self.fn = [(self.sym[row[0]], row[8]) for row in section(6, "12I")]
        self.extra = [n for n, in section(10, "I")]
        self.extra_offset = offsets[10]
        self.const = [n for n, *_ in section(11, "QII")]
        inst = [Inst(*row) for row in section(9, "HH7I")]
        blocks = [Block(self.extra[a:a+n], tail, self.extra[b:b+m], self.extra_offset + 4*a)
                  for a, n, tail, b, m, _ in section(8, "6I")]
        self.pods = {}
        for fid, b, nb, i, ni, *_, entry, _ in section(7, "12I"):
            name, flags = self.fn[fid]
            require(name not in self.pods and entry < nb, name)
            self.pods[name] = Pod(entry, flags, blocks[b:b+nb], inst[i:i+ni], offsets[9] + 32*i)

    def guard_kind(self, pod, ins):
        """Identify probe guard branches from their condition, ignoring AUX."""
        if ins.op != 19 or pod.inst[ins.a].op != 50:
            return None
        name = self.sym[pod.inst[ins.a].a]
        if name.startswith("$df_agg_"):
            return "rollback"
        if name.startswith("$df_f_"):
            return "field"
        if name.startswith("$df_"):
            return "whole"
        return None

    def args(self, ins):
        args = self.extra[ins.a:ins.a + ins.b]
        require(len(args) == ins.b, f"truncated operands {ins}")
        return args


@dataclass(frozen=True)
class Item:
    number: int
    place: str = ""


class Exit(Exception):
    def __init__(self, kind, value=None):
        self.kind, self.value = kind, value


class Structured:
    def __init__(self, module, name, **params):
        self.module = module
        self.name = name
        self.pod = module.pods[name]
        self.env = params
        self.edges = []
        self.guards = set()
        self.exit = "fall"

    def run(self):
        try:
            self.block(self.pod.entry)
        except Exit as flow:
            self.exit = flow.kind
            return flow.value

    def block(self, bid):
        if bid == NONE:
            return
        block = self.pod.blocks[bid]
        explicit = [self.pod.inst[i].a for i in block.roots if self.pod.inst[i].op == 64]
        require(not explicit or self.pod.flags & HAS_DEFER, "DEFER without function flag")
        require([b for b in block.cleanups if b in explicit] == explicit[::-1], "cleanup table")
        stack = [(b, False) for b in reversed(block.cleanups) if b not in explicit]
        error = False
        try:
            for i in block.roots:
                ins = self.pod.inst[i]
                if ins.op == 64:  # DEFER becomes active only when reached
                    stack.append((ins.a, bool(ins.flags & AUX)))
                else:
                    self.value(i)
            return self.value(block.tail)
        except Exit as flow:
            error = flow.kind == "error"
            raise
        finally:
            for target, error_only in reversed(stack):
                if error or not error_only:
                    self.block(target)

    def store(self, name, value):
        if isinstance(value, Item) and not name.startswith("$assign_rhs_"):
            place = name.split("$")[0]
            if name.startswith("$drop_"):
                place = "tmp"
            if name.startswith("$agg_f_"):
                field = re.fullmatch(r"\$agg_f_\d+_([01])_\d+", name)
                require(field, name)
                place = ("p.a", "p.b")[int(field[1])]
            value = Item(value.number, place)
            self.edges.append(("store", place, value.number))
        self.env[name] = value

    def call(self, ins):
        name, flags = self.module.fn[ins.c]
        require(not flags & MAY_SUSPEND, f"suspending call {name}")
        args = [self.value(v) for v in self.module.args(ins)]
        if name in ("Item.drop", "consume"):
            item, = args
            kind = "drop" if name == "Item.drop" else "move"
            self.edges.append((kind, item.place, item.number))
            if name == "consume":
                # Check the receiving pod really consumes this generation.
                receiver = Structured(self.module, name, x=item)
                receiver.run()
                self.guards.update(receiver.guards)
                require(receiver.edges == [("drop", item.place, item.number)], receiver.edges)
        elif name == "marker":
            self.edges.append(("defer", "", 0))
        elif name in ("maybe", "make"):
            helper = Structured(self.module, name, **dict(zip(["fail"], args)))
            result = helper.run()
            require(not helper.edges, helper.edges)
            return result
        else:
            raise AssertionError(name)

    def value(self, i):
        if i == NONE:
            return None
        ins = self.pod.inst[i]
        op, a, b, c = ins.op, ins.a, ins.b, ins.c
        if op == 116:  # VOID_VAL
            return None
        if op == 3:  # CONST
            return self.module.const[a]
        if op == 50:  # VAR
            return self.env[self.module.sym[a]]
        if op == 51:  # LET
            self.store(self.module.sym[a], self.value(b))
        elif op == 52:  # SET
            tag, dst, rhs_tag, rhs = self.module.args(ins)
            require(rhs_tag == 1, ins)
            val = self.value(rhs)
            if tag == 4:
                self.store(self.module.sym[dst], val)
            else:
                target = self.pod.inst[dst]
                require(tag == 1 and target.op in (43, 71), ins)
                if target.op == 71:  # stable local FIELD projection
                    pair, index = self.value(target.a), target.b
                else:  # captured address, DEREF
                    pair, index = self.value(target.a)
                place = ("p.a", "p.b")[index]
                pair[index] = Item(val.number, place)
                self.edges.append(("store", place, val.number))
        elif op == 44:  # ADDR_LOCAL reserves an evaluated projection
            field = self.pod.inst[a]
            require(field.op == 71 and b == 1, ins)
            return self.value(field.a), field.b
        elif op == 43:  # DEREF
            pair, index = self.value(a)
            return pair[index]
        elif op == 71:  # FIELD
            base = self.value(a)
            return base.number if isinstance(base, Item) else base[b]
        elif op == 7:
            return self.value(a) + self.value(b)
        elif op == 15:  # AGGREGATE
            parts = [self.value(v) for v in self.module.args(ins)]
            return Item(parts[0]) if b == 1 else parts
        elif op == 26:
            return self.call(ins)
        elif op == 101:  # BRANCH_HINT
            return self.value(a)
        elif op == 19:  # BRANCH, including drop.obligation
            if self.module.guard_kind(self.pod, ins):
                require(c == NONE, ins)
                self.guards.add((self.name, i))
            return self.block(b if self.value(a) else c)
        elif op == 54:  # WHILE
            vtag, cond, btag, body = self.module.args(ins)
            require((vtag, btag) == (1, 3), ins)
            if self.value(cond):
                try:
                    self.block(body)
                except Exit as flow:
                    if flow.kind not in ("break", "continue"):
                        raise
                    if flow.kind == "continue":
                        require(not self.value(cond), "probe loop exceeded one iteration")
        elif op in (56, 57):
            kind = "break" if op == 56 else "continue"
            self.edges.append((kind, "", 0))
            raise Exit(kind)
        elif op == 69:  # WRAP
            return b, self.value(a)
        elif op == 20:
            val = self.value(a)
            returned = val[1] if isinstance(val, tuple) else val
            for item in returned if isinstance(returned, list) else [returned]:
                if isinstance(item, Item) and item.place:
                    self.edges.append(("give", item.place, item.number))
            raise Exit("error" if isinstance(val, tuple) and val[0] == 4 else "return", val)
        elif op in (61, 67, 115):  # TRY, WITH_EXPR, EXPR_STMT
            tag, arg = self.module.args(ins)
            require(tag == (3 if op == 67 else 1), ins)
            if tag == 3:
                return self.block(arg)
            val = self.value(arg)
            if op == 61:
                if val[0] == 4:
                    raise Exit("error", val)
                require(val[0] == 3, val)
                return val[1]
        elif op == 0 and ins.flags & AUX:  # storage.dead is not an implicit drop
            require(b == c == NONE, ins)
            item = self.value(a)
            self.edges.append(("dead", item.place, item.number))
        else:
            raise AssertionError(f"unsupported structured instruction {ins}")


# Frozen stackless ABI in pir_coro_frame.kova.
RESUME, DESTROY, POINT, STATE, FLAGS, MASK = 0, 1, 4, 6, 7, 9
COMPLETED = 16


class Frame:
    """Execute the split pods as SSA, retaining only frame memory across calls.

    Use a successful allocation, null context/out pointer and a scheduler that
    returns a child for each yield. No uninitialized frame field defaults to 0.
    """

    def __init__(self, module):
        self.module = module
        self.fields = {}
        self.edges = []
        self.runtime = []
        self.pointer = object()
        require(self.execute("frame$sl_init", (0, 0)) is self.pointer, "frame allocation")
        require(self.fields[RESUME] == "frame$sl_resume" and
                self.fields[DESTROY] == "frame$sl_destroy", "frame dispatch")
        require(self.fields[STATE] == self.fields[MASK] == 0, "unstarted frame")

    def call(self, fn, args):
        name, flags = self.module.fn[fn]
        if name == "Item.drop":
            require(not flags & MAY_SUSPEND, name)
            item, = args
            require(self.runtime[-1] == "cleanup_enter", "drop outside cleanup")
            require(not self.fields[MASK] & (1 << (item.number - 1)), "drop before mask clear")
            self.edges.append(("drop", item.place, item.number))
        elif name == "keel_task_frame_alloc":
            return self.pointer
        elif name == "keel_sl_yield_init":
            return 1
        elif name == "keel_task_frame_free":
            require(args[1] is self.pointer, name)
            self.runtime.append("free")
        elif name in ("keel_sl_cleanup_claim", "keel_sl_cleanup_enter",
                      "keel_sl_cleanup_leave", "keel_sl_cleanup_finish"):
            self.runtime.append(name.removeprefix("keel_sl_"))
        else:
            raise AssertionError(name)

    def execute(self, name, params):
        pod = self.module.pods[name]
        bid = pod.entry
        values = {}
        scratch = {}
        seen = set()
        while bid not in seen:
            seen.add(bid)
            block = pod.blocks[bid]
            require(block.tail == NONE and not block.cleanups, block)
            for i in block.roots:
                ins = pod.inst[i]
                op, a, b, c = ins.op, ins.a, ins.b, ins.c
                if op == 2:  # PARAM
                    val = params[a]
                elif op == 3:
                    val = self.module.const[a]
                elif op == 48:  # SIZEOF affects only the stubbed allocator
                    val = 256
                elif op == 23:
                    val = ("scratch", i)
                elif op == 92:
                    val = self.module.fn[a][0]
                elif op in (24, 46):  # CAST, BITCAST
                    val = values[a]
                elif op == 44:
                    field = pod.inst[a]
                    require(field.op == 71 and values[field.a] is self.pointer, field)
                    val = ("frame", field.b)
                elif op == 6:  # STORE
                    area, index = values[a]
                    dest = self.fields if area == "frame" else scratch
                    dest[index] = values[b]
                    continue
                elif op == 5:
                    val = scratch[values[a][1]]
                elif op == 71:  # FIELD
                    base = values[a]
                    if base is self.pointer:
                        require(b in self.fields, f"uninitialized frame field {b} in {name}")
                        val = self.fields[b]
                    else:
                        require(isinstance(base, Item) and b == 0, ins)
                        val = base.number
                elif op == 15:
                    # One construction can be spilled to multiple frame fields.
                    # Preserve object identity through every STORE and FIELD.
                    source, = self.module.args(ins)
                    number = values[source]
                    require(1 <= number <= 3, number)
                    val = Item(number, "xyz"[number - 1])
                    self.edges.append(("store", val.place, number))
                elif op == 7:
                    val = values[a] + values[b]
                elif op == 28:
                    val = values[a] != values[b]
                elif op == 29:  # LE guards checked frame size alignment
                    val = values[a] <= values[b]
                elif op == 32:
                    val = values[a] & values[b]
                elif op == 33:
                    val = values[a] | values[b]
                elif op in (13, 26):
                    val = self.call(c, [values[v] for v in self.module.args(ins)])
                elif op == 116:  # VOID_VAL
                    val = None
                elif op == 20:
                    return values[a]
                elif op == 14:  # SWITCH: default, (constant ID, block ID)*
                    default, *cases = self.module.args(ins)
                    targets = {self.module.const[k]: v for k, v in zip(cases[::2], cases[1::2], strict=True)}
                    bid = targets.get(values[c], default)
                    break
                elif op == 19:
                    bid = b if values[a] else c
                    break
                elif op == 18:
                    bid = a
                    break
                else:
                    raise AssertionError(f"unsupported frame instruction {ins}")
                values[i] = val
            else:
                raise AssertionError(f"unterminated {name} block {bid}")
        raise AssertionError(f"unexpected cycle in {name}")

    def resume(self, step):
        status = self.execute(self.fields[RESUME], (self.pointer, 0))
        if step <= 2:
            require(status == 2 and self.fields[POINT] == self.fields[STATE] == step, "yield")
            require(self.fields[MASK] == (1 << step) - 1, "suspended cleanup mask")
            require(not self.runtime, "cleanup before cancellation")
        else:
            require(status == 0 and self.fields[FLAGS] & COMPLETED, "completion")

    def destroy(self):
        self.execute(self.fields[DESTROY], (self.pointer, 0))
        require(self.fields[MASK] == 0 and self.fields[STATE] == NONE, "unfinished frame")
        require(self.runtime == ["cleanup_claim", "cleanup_enter", "cleanup_leave",
                                 "cleanup_finish", "free"], self.runtime)
