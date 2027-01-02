"""Two separately charged reservation nodes and a draining consumer."""
from .engine import choose

NEW, HELD, RESERVED, QUEUED, CLAIMED, FREED = range(6)
READY, ASLEEP, EOF = range(3)


class Quota:
    depth = 16
    initial = dict(p1=NEW, p2=NEW, free1=0, free2=0, used=0, reserved=0,
                   head=0, tail=0, closed=0, reader=READY, canceled=0, sent=0, taken=0,
                   claimed=0, first_sent=0, second_sent=0)
    anchors = {"std/sync/queue_core.kova": (
        "fn reserve(", "if closed || charge > available - held { return -1 }",
        "return held + charge", "fn release(", "return used - charge"),
        "std/sync/byte_channel.kova": (
        "fn byte_reserve(", "queue_core.reserve(state.closed, state.limit_bytes - state.used_bytes, state.reserved_bytes, node.bytes)",
        "if held < 0",
        "node.held = true", "state.reserved_bytes = held",
        "fn byte_pop_head(", "state.used_bytes = queue_core.release(state.used_bytes, node.bytes)", "fn byte_claim_node(",
        "if claimed != 0", "if state.closed { return BYTE_WAIT_CLOSED }",
        "fn byte_unlink_reservation(", "state.reserved_bytes = queue_core.release(state.reserved_bytes, node.bytes)",
        "fn byte_release_claim(", "keel_sync_resource_publish(gate, owner, 0)",
        "fn finish_request(", "if status != BYTE_WAIT_OK", "__free_state(address)",
        "fn try_send_reserved(", "if current.closed", "__free_state(address)",
        "tail.next = address", "state.tail = address", "state.used_bytes += node.bytes",
        "fn recv_until(", "keel_sync_wait_resource(owner, byte_claim_node",
        "if status != BYTE_WAIT_OK", "assert_msg(claimed == 0", "assert_msg(claimed != 0",
        "keel_sync_resource_publish(gate, owner, 0)", "self.take_node_payload(claimed)",
        "fn take_node_payload(", "__free_state(address)", "state.closed = true",
        "keel_sync_resource_publish(gate, owner, 0)")}
    mutants = {"skip_wake": "wake_reader", "double_free": "ownership",
               "early_eof": "drain", "ignore_reserved": "capacity",
               "cancel_after_claim": "claim_owner", "skip_quota_wake": "wake_producer"}

    def __init__(self, limit):
        self.limit = limit
        if limit == 3:
            self.mutants = {k: v for k, v in self.mutants.items()
                            if k not in ("ignore_reserved", "skip_quota_wake")}
            self.mutants["prepend"] = "fifo"

    def steps(self, s, mutant):
        # A publication makes the other blocked producer runnable. With two
        # requests at most one producer can be held, so precedence is unique.
        def wake(pc):
            return choose(pc == HELD, NEW, pc)

        yield "close", s.closed == 0, dict(closed=1, p1=wake(s.p1), p2=wake(s.p2),
                                            reader=READY)
        available = (s.reader == READY) & (s.claimed == 0)
        yield "wait_read", available & (s.used == 0) & (s.closed == 0), dict(
            reader=ASLEEP)
        yield "cancel_read_retry", (s.reader == ASLEEP) & (s.canceled == 0), dict(
            reader=READY, canceled=1)
        if mutant == "cancel_after_claim":
            yield "discard_claim", (s.claimed != 0) & (s.canceled == 0), dict(claimed=0, canceled=1)
        finish = available & (s.closed == 1)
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
            head, tail = choose(s.head == 0, n, s.head), n
            if mutant == "prepend":
                head, tail = n, choose(s.tail == 0, n, s.tail)
            yield f"send{n}", (pc == RESERVED) & (s.closed == 0), {
                key: QUEUED, "reserved": s.reserved - n, "used": s.used + n,
                "head": head, "tail": tail, "sent": s.sent + 1,
                # Record successful sends independently of the queue links.
                "first_sent": choose(s.sent == 0, n, s.first_sent),
                "second_sent": choose(s.sent == 1, n, s.second_sent),
                "reader": s.reader if mutant == "skip_wake" else READY}
            # Detach and publish capacity before loading/freeing the private node.
            yield f"pop_publish{n}", available & (s.head == n), {
                key: CLAIMED, "claimed": n, "used": s.used - n,
                peer: other if mutant == "skip_quota_wake" else wake(other),
                "head": choose(s.tail == n, 0, s.tail), "tail": choose(s.tail == n, 0, s.tail)}
            yield f"take_free{n}", s.claimed == n, {
                key: FREED, "claimed": 0, "taken": s.taken + 1,
                f"free{n}": count + (2 if mutant == "double_free" else 1)}
        yield "joined", self.terminal(s), {}

    def safe(self, s):
        def charge(pc):
            return choose(s.p1 == pc, 1, 0) + choose(s.p2 == pc, 2, 0)

        # A claim stays private until take_free advances the delivery index.
        expected = choose(s.taken == 0, s.first_sent, s.second_sent)
        return dict(
            capacity=(s.used + s.reserved <= self.limit) & (s.used == charge(QUEUED))
                     & (s.reserved == charge(RESERVED)),
            ownership=(s.free1 == choose(s.p1 == FREED, 1, 0))
                      & (s.free2 == choose(s.p2 == FREED, 1, 0)),
            claim_owner=(s.claimed == charge(CLAIMED)) & ((s.claimed == 0) | (s.reader == READY)),
            wake_reader=(s.reader != ASLEEP) | ((s.used == 0) & (s.closed == 0)),
            wake_producer=(charge(HELD) == 0) | ((s.closed == 0)
                          & (charge(HELD) + s.used + s.reserved > self.limit)),
            drain=(s.reader != EOF) | ((s.closed == 1) & (s.sent == s.taken) & (s.used == 0)),
            fifo=((s.head == 0) == (s.used == 0)) & ((s.tail == 0) == (s.head == 0))
                 & ((s.head != 1) | (s.p1 == QUEUED)) & ((s.head != 2) | (s.p2 == QUEUED))
                 & ((s.claimed == 0) | ((s.taken < s.sent) & (s.claimed == expected))))

    @staticmethod
    def terminal(s):
        return (s.reader == EOF) & (s.p1 == FREED) & (s.p2 == FREED)

    def covers(self, s):
        return dict(pressure=((s.p1 == HELD) | (s.p2 == HELD)) if self.limit == 2 else s.used == 3,
                    draining=(s.closed == 1) & (s.used > 0),
                    close_during_take=(s.closed == 1) & (s.claimed != 0),
                    quota_reused=(s.claimed != 0) & (s.reserved > 0),
                    canceled=(s.canceled == 1) & (s.taken > 0),
                    drained=(s.taken == 2) & self.terminal(s))
