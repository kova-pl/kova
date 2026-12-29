"""Two separately charged reservation nodes and a draining consumer."""
from .engine import choose

NEW, HELD, RESERVED, QUEUED, FREED = range(5)
READY, ASLEEP, EOF = range(3)


class Quota:
    depth = 14
    initial = dict(p1=NEW, p2=NEW, free1=0, free2=0, used=0, reserved=0,
                   head=0, tail=0, closed=0, reader=READY, canceled=0, sent=0, taken=0)
    anchors = {"std/sync/byte_channel.kova": (
        "fn byte_reserve(", "node.bytes > state.limit_bytes - state.used_bytes - state.reserved_bytes",
        "node.held = true", "state.reserved_bytes += node.bytes",
        "fn byte_pop_head(", "state.used_bytes -= node.bytes", "fn byte_claim_node(",
        "if claimed != 0", "if state.closed { return BYTE_WAIT_CLOSED }",
        "fn byte_unlink_reservation(", "state.reserved_bytes -= node.bytes",
        "fn byte_release_claim(", "keel_sync_resource_publish(gate, owner, 0)",
        "fn finish_request(", "if status != BYTE_WAIT_OK", "__free_state(address)",
        "fn try_send_reserved(", "if current.closed", "__free_state(address)",
        "state.tail = address", "state.used_bytes += node.bytes",
        "fn take_node_payload(", "__free_state(address)", "state.closed = true",
        "keel_sync_resource_publish(gate, owner, 0)")}
    mutants = {"skip_wake": "wake_reader", "double_free": "ownership",
               "early_eof": "drain", "ignore_reserved": "capacity"}

    def __init__(self, limit):
        self.limit = limit
        if limit == 3:
            self.mutants = {k: v for k, v in self.mutants.items() if k != "ignore_reserved"}

    def steps(self, s, mutant):
        # A publication makes the other blocked producer runnable. With two
        # requests at most one producer can be held, so precedence is unique.
        def wake(pc):
            return choose(pc == HELD, NEW, pc)

        yield "close", s.closed == 0, dict(closed=1, p1=wake(s.p1), p2=wake(s.p2),
                                            reader=READY)
        yield "wait_read", (s.reader == READY) & (s.used == 0) & (s.closed == 0), dict(
            reader=ASLEEP)
        yield "cancel_read_retry", (s.reader == ASLEEP) & (s.canceled == 0), dict(
            reader=READY, canceled=1)
        finish = (s.reader == READY) & (s.closed == 1)
        if mutant != "early_eof":
            finish = finish & (s.head == 0)
        yield "read_closed", finish, dict(reader=EOF)

        for n, pc, count, other in ((1, s.p1, s.free1, s.p2), (2, s.p2, s.free2, s.p1)):
            key, peer = f"p{n}", f"p{3-n}"
            fits = s.used + (0 if mutant == "ignore_reserved" else s.reserved) + n <= self.limit
            request = (pc == NEW) & (s.closed == 0)
            yield f"reserve{n}", request & fits, {key: RESERVED, "reserved": s.reserved + n}
            yield f"hold{n}", request & (fits == False), {key: HELD}
            free = {key: FREED, f"free{n}": count + 1}
            yield f"cancel_or_reject{n}", (pc == HELD) | (pc == NEW), free
            yield f"release_or_reject_send{n}", pc == RESERVED, {
                **free, peer: wake(other), "reserved": s.reserved - n}
            yield f"send{n}", (pc == RESERVED) & (s.closed == 0), {
                key: QUEUED, "reserved": s.reserved - n, "used": s.used + n,
                "head": choose(s.head == 0, n, s.head), "tail": n, "sent": s.sent + 1,
                "reader": s.reader if mutant == "skip_wake" else READY}
            yield f"pop_free{n}", (s.reader == READY) & (s.head == n), {
                **free, peer: wake(other), "used": s.used - n, "taken": s.taken + 1,
                "head": choose(s.tail == n, 0, s.tail), "tail": choose(s.tail == n, 0, s.tail),
                f"free{n}": count + (2 if mutant == "double_free" else 1)}
        yield "joined", self.terminal(s), {}

    def safe(self, s):
        def charge(pc):
            return choose(s.p1 == pc, 1, 0) + choose(s.p2 == pc, 2, 0)

        return dict(
            capacity=(s.used + s.reserved <= self.limit) & (s.used == charge(QUEUED))
                     & (s.reserved == charge(RESERVED)),
            ownership=(s.free1 == choose(s.p1 == FREED, 1, 0))
                      & (s.free2 == choose(s.p2 == FREED, 1, 0)),
            wake_reader=(s.reader != ASLEEP) | ((s.used == 0) & (s.closed == 0)),
            wake_producer=(charge(HELD) == 0) | ((s.closed == 0)
                          & (charge(HELD) + s.used + s.reserved > self.limit)),
            drain=(s.reader != EOF) | ((s.closed == 1) & (s.sent == s.taken) & (s.used == 0)),
            fifo=((s.head == 0) == (s.used == 0)) & ((s.tail == 0) == (s.head == 0))
                 & ((s.head != 1) | (s.p1 == QUEUED)) & ((s.head != 2) | (s.p2 == QUEUED)))

    @staticmethod
    def terminal(s):
        return (s.reader == EOF) & (s.p1 == FREED) & (s.p2 == FREED)

    def covers(self, s):
        return dict(pressure=((s.p1 == HELD) | (s.p2 == HELD)) if self.limit == 2 else s.used == 3,
                    draining=(s.closed == 1) & (s.used > 0),
                    canceled=(s.canceled == 1) & (s.taken > 0),
                    drained=(s.taken == 2) & self.terminal(s))
