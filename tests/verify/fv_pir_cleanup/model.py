"""Bounded ownership semantics for the structured CBPIR cleanup fragment.

A step is a source effect, including its synchronous (R27) cleanup. A registration
retains its stack position across SET. The ordinal of the initializing instruction
is also a one-hot generation token. The verifier's four CO_* states are the
product of the guard and whether that token has already been destroyed. We keep
Uninit and Moved distinct as well, and track transfers separately from drops.
"""

from dataclasses import dataclass

import z3 as z

K = 8
PLACES = ("x", "y", "z", "p.a", "p.b", "tmp")
UNINIT, LIVE, MOVED, DROPPED = range(4)
OPS = ("fall", "return", "error", "loop", "break", "continue", "suspend",
       "resume", "cancel", "unstarted", "defer", "errdefer", "give p", "idle") + tuple(
    f"{op} {p}" for p in PLACES for op in ("init", "set", "move", "give")
)
MUTANTS = {
    "skip_error": "leak",
    "double_after_move": "double",
    "partial_uninit": "uninit",
    "skip_cancel": "frame",
    "skip_old": "generation",
    "stale_field": "guard",
    "dead_uninit": "uninit",
    "skip_dead": "storage",
    "double_dead": "storage",
    "early_dead": "storage",
    "old_on_unwind": "generation",
    "unstarted_drop": "frame",
    "store_first": "generation",
    "skip_defer": "defer",
    "skip_errdefer": "errdefer",
    "out_of_order": "order",
    "consume_parent": "leak",
}


@dataclass
class Slot:
    phase: object
    registered: object  # 0 or the stack position of DEFER
    rank: object        # execution priority in the unwind stack, lowest first
    armed: object
    saved: object       # corresponding bit of the suspended cleanup mask
    token: object       # payload currently addressed by the glue
    issued: object
    dropped: object
    moved: object


@dataclass
class Event:
    enabled: object
    order: object
    kind: str
    place: str
    token: object
    registered: object = None  # source stamp for unwind effects


class Machine:
    def __init__(self, depth=K, mutant=None):
        if mutant is not None and mutant not in MUTANTS:
            raise ValueError(mutant)
        self.solver = z.SolverFor("QF_BV")
        self.solver.set(timeout=60000)
        self.actions = [z.BitVec(f"op_{i}", 6) for i in range(depth)]
        self.bad = {key: [] for key in ("double", "leak", "uninit", "generation",
                                        "frame", "guard", "defer", "errdefer", "order", "storage")}
        self.events = []
        self.masks = []
        zero = z.BitVecVal(0, depth)

        def pos(n):
            return z.BitVecVal(n, depth.bit_length())

        def execution(rank):
            # Reserve the following position for storage.dead.
            return z.Concat(rank, z.BitVecVal(0, 1))

        # A push takes the front slot. Shift earlier entries down each
        # step, allowing holes for actions that do not push anything.
        slots = {p: Slot(z.BitVecVal(UNINIT, 2),
                         pos(0), zero, False, False, zero, zero, zero, zero) for p in PLACES}
        # A single lexical loop scope can be entered repeatedly. Its timestamp
        # partitions the active stack on a break or continue.
        loop = pos(0)
        done = suspended = pair_armed = False
        markers = []
        pending = pending_error = zero
        storage = zero
        temporary_in_loop = False
        for i, action in enumerate(self.actions, 1):
            self.solver.add(z.ULT(action, len(OPS)))

            def has(*names):
                return z.Or(*(action == OPS.index(n) for n in names))

            end = has("fall", "return", "error", "cancel", "unstarted", "give p",
                      *(f"give {p}" for p in PLACES))
            local = has("break", "continue")
            destroy = has("cancel", "unstarted")
            self.solver.add(has("idle") == done, has("resume", "cancel") == suspended,
                            z.Implies(has("unstarted"), i == 1),
                            z.Implies(has("loop"), loop == 0),
                            z.Implies(local, loop != 0))
            fresh = z.BitVecVal(1 << (i - 1), depth)
            # Track the lifetime from the source actions independently of
            # the guard and destructor. SET reuses the existing storage.
            temporary_in_loop = z.If(has("init tmp"), loop != 0, temporary_in_loop)
            storage_exit = z.Or(end, z.And(local, temporary_in_loop))
            storage = z.If(has("init tmp", "set tmp"), fresh,
                           z.If(has("move tmp", "give tmp"), zero, storage))
            events = []
            drops = {}
            # PartialInit(mask) is the set of independently owned fields.
            a, b = slots["p.a"], slots["p.b"]
            mask = z.Concat(*(z.If(f.phase == LIVE, z.BitVecVal(1, 1), z.BitVecVal(0, 1))
                              for f in (b, a)))
            self.masks.append(mask)
            self.solver.add(z.Implies(has("init p.b"), z.And(mask == 1, b.registered == 0)),
                            z.Implies(has("init p.a"), b.registered == 0))
            constructing = z.And(a.registered != 0, b.registered == 0)
            self.solver.add(z.Implies(constructing,
                                      has("init p.b", "error", "suspend", "resume", "cancel")))
            # KOV-2070 transfers rollback ownership to the aggregate on
            # commit. Its root gates all field arms until the whole is moved
            # or unwound. KOV-2142 settlement of a projection only tests it.
            self.solver.add(z.Implies(has("give p"), mask == 3))
            committed = b.registered != 0
            parent = z.And(z.Or(pair_armed, has("init p.b")), z.Not(has("give p")))
            replace_field = has("set p.a", "set p.b")
            for p, s in slots.items():
                init, store, move, give = (has(f"{verb} {p}") for verb in ("init", "set", "move", "give"))
                field = p in ("p.a", "p.b")
                if field:
                    give = z.Or(give, has("give p"))
                write = z.Or(init, store)
                transfer = z.Or(move, give)
                live = s.phase == LIVE
                active = s.registered != 0
                self.solver.add(z.Implies(init, z.Not(active)),
                                z.Implies(store, active),
                                z.Implies(transfer, live))
                # KOV-2142: settle the old payload, SET, then rearm. A moved
                # place may be reinitialized without settling it again.
                gate = z.Or(not field, z.Not(committed), parent)
                old = z.And(store, gate, s.armed, mutant != "skip_old")
                disarm = give if mutant == "stale_field" and p == "p.a" else transfer
                armed = z.If(write, True, z.And(s.armed, z.Not(disarm)))
                reg = z.If(init, pos(i), s.registered)
                rank = z.If(init, z.BitVecVal(1, depth), s.rank << 1)
                pop = z.Or(end, z.And(local, z.UGT(reg, loop)))
                selected = z.If(destroy, s.saved, reg != 0)
                unwind = z.And(pop, selected, gate, armed)
                if mutant == "skip_error" and p == "x":
                    unwind = z.And(unwind, z.Not(has("error")))
                if mutant == "double_after_move" and p == "x":
                    unwind = z.Or(unwind, z.And(end, active, s.phase == MOVED))
                if mutant == "partial_uninit" and p == "p.b":
                    unwind = z.Or(unwind, z.And(has("error"), mask == 1, s.phase == UNINIT))
                if mutant == "skip_cancel" and p == "x":
                    unwind = z.And(unwind, z.Not(has("cancel")))
                if mutant == "unstarted_drop" and p == "x":
                    unwind = z.Or(unwind, has("unstarted"))
                token = z.If(write, fresh, s.token)
                target = token
                if mutant == "old_on_unwind":
                    target = z.If(z.And(unwind, s.dropped != 0), s.dropped & -s.dropped, token)
                dropping = z.Or(old, unwind)
                # A store that precedes settlement changes what glue sees.
                before_store = z.And(old, mutant != "store_first")
                payload = z.If(before_store, s.token, target)
                drops[p] = Event(unwind, execution(rank), "drop", p, target, reg)
                events.extend((Event(before_store, pos(0), "drop", p, s.token),
                               Event(write, pos(0), "store", p, fresh),
                               Event(z.And(old, z.Not(before_store)), pos(0), "drop", p, token),
                               Event(move, pos(0), "move", p, s.token),
                               Event(give, pos(0), "give", p, s.token),
                               drops[p]))
                if p == "tmp":
                    dead = z.And(unwind, mutant != "skip_dead")
                    if mutant == "dead_uninit":
                        dead = z.Or(dead, z.And(end, s.phase == UNINIT))
                    offset = -1 if mutant == "early_dead" else 1
                    events.append(Event(dead, execution(rank) + offset, "dead", p, target))
                    if mutant == "double_dead":
                        events.append(Event(dead, execution(rank) + 1, "dead", p, target))
                    self.bad["uninit"].append(z.And(dead, z.Or(z.Not(live), z.Not(unwind), target != s.token)))

                # Independent ledger: every issued generation must be discharged
                # exactly once by a transfer or a real destructor invocation.
                issued = s.issued | z.If(write, fresh, zero)
                moved = s.moved | z.If(transfer, s.token, zero)
                dropped = s.dropped | z.If(dropping, payload, zero)
                outstanding = issued & ~(moved | dropped)
                self.bad["double"].append(z.And(dropping, (payload & (s.dropped | moved)) != 0))
                self.bad["leak"].append(z.And(pop, outstanding != 0))
                self.bad["uninit"].append(z.And(dropping, z.Or(payload == 0, (payload & s.issued) != payload)))
                self.bad["generation"].append(z.Or(
                    z.And(store, z.Or(before_store != live, outstanding != fresh)),
                    z.And(unwind, target != s.token)))
                self.bad["frame"].append(z.And(destroy, z.Or(unwind != live, outstanding != 0)))
                phase = z.If(write, z.BitVecVal(LIVE, 2),
                             z.If(transfer, z.BitVecVal(MOVED, 2),
                                  z.If(unwind, z.BitVecVal(DROPPED, 2), s.phase)))
                guard = z.And(armed, z.Not(pop))
                self.bad["guard"].append(guard != (phase == LIVE))
                slots[p] = Slot(phase, z.If(pop, pos(0), reg), rank, guard,
                                z.If(has("suspend"), active, s.saved),
                                token, issued, dropped, moved)

            pair_armed = z.And(parent, z.Not(end), z.Not(z.And(local, z.UGT(b.registered, loop))),
                               z.Not(z.And(replace_field, mutant == "consume_parent")))

            # DEFER registers when reached. Unwind runs in reverse order and
            # skips AUX_A (errdefer) except on the error arm of TRY.
            markers.append((pos(i), z.BitVecVal(1, depth), has("defer", "errdefer"), has("errdefer")))
            pending = pending | z.If(has("defer"), fresh, zero)
            pending_error = pending_error | z.If(has("errdefer"), fresh, zero)
            for j, (stamp, rank, active, error_only) in enumerate(markers):
                pop = z.Or(end, z.And(local, z.UGT(stamp, loop)))
                fire = z.And(active, pop, z.Or(z.Not(error_only), has("error")),
                             mutant != "skip_defer",
                             z.Not(z.And(error_only, mutant == "skip_errdefer")))
                events.append(Event(fire, execution(rank), "defer", "", zero, stamp))
                bit = z.BitVecVal(1 << j, depth)
                # Check discharge at this scope boundary, even on an open
                # prefix. A normal pop retires error-only registrations.
                self.bad["defer"].append(z.And(fire, z.Not(error_only)) !=
                                         z.And(pop, pending & bit != 0))
                self.bad["errdefer"].append(z.And(fire, error_only) !=
                                            z.And(pop, has("error"), pending_error & bit != 0))
                pending = pending & ~z.If(fire, bit, zero)
                pending_error = pending_error & ~z.If(z.Or(fire, z.And(pop, z.Not(has("error")))), bit, zero)
                markers[j] = stamp, rank << 1, z.And(active, z.Not(pop)), error_only
            self.bad["defer"].append(z.And(end, pending != 0))
            self.bad["errdefer"].append(z.And(has("error"), pending_error != 0))
            if mutant == "out_of_order":
                x, y = drops["x"], drops["y"]
                swap = z.And(x.enabled, y.enabled)
                x.order, y.order = z.If(swap, y.order, x.order), z.If(swap, x.order, y.order)

            for event in events:
                # Only the first termination can consume the live token.
                if event.kind == "dead":
                    drop = drops["tmp"]
                    self.bad["storage"].append(z.And(event.enabled, z.Or(
                        z.Not(storage_exit), storage == 0, event.token != storage,
                        z.Not(drop.enabled), drop.token != storage, event.order != drop.order + 1)))
                    storage = z.If(event.enabled, zero, storage)
                if event.registered is None:
                    continue
                # Registration j must execute in reverse slot i-j. Comparing
                # exact slots enforces strict LIFO even with inactive entries.
                stamp = z.ZeroExt(depth - event.registered.size(), event.registered)
                reverse_slot = z.BitVecVal(1, depth) << (i - stamp)
                self.bad["order"].append(z.And(event.enabled, event.order != execution(reverse_slot)))
            self.bad["storage"].append(z.And(storage_exit, storage != 0))
            self.events.append(events)
            loop = z.If(has("loop"), pos(i), z.If(local, pos(0), loop))
            done = z.Or(done, end)
            suspended = has("suspend")
        # Safety also covers incomplete prefixes. Only a scope exit (or a
        # replacement) demands discharge. A completed path stutters on idle.
        self.done = done

    def path(self, names):
        if len(names) > len(self.actions):
            raise ValueError("path exceeds bound")
        padded = list(names) + ["idle"] * (len(self.actions) - len(names))
        return z.And(self.done, *(a == OPS.index(n) for a, n in zip(self.actions, padded)))

    def replay(self, names):
        if self.solver.check(self.path(names)) != z.sat:
            raise AssertionError(f"infeasible or unknown path {names}")
        return self.trace(self.solver.model())

    def violation(self, key=None):
        return z.Or(*(self.bad[key] if key else [v for vs in self.bad.values() for v in vs]))

    def trace(self, model):
        """Concrete source actions, field mask before each action and ordered edges."""
        steps = []
        for op, mask, events in zip(self.actions, self.masks, self.events):
            name = OPS[model.eval(op).as_long()]
            if name == "idle":
                break
            fired = [e for e in events if z.is_true(model.eval(e.enabled))]
            fired.sort(key=lambda e: model.eval(e.order).as_long())
            edges = [(e.kind, e.place, model.eval(e.token).as_long().bit_length()) for e in fired]
            steps.append((name, model.eval(mask).as_long(), edges))
        return steps
