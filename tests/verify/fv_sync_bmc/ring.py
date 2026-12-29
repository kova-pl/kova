"""Width-two Broadcast projected onto one independently lagging subscriber."""
from .engine import choose

IDLE, WAITING, SIGNALED, RETURNED = range(4)


class Ring:
    depth = 12
    initial = dict(head=0, even=-1, odd=-1, cursor=0, lag=0, reads=0, received=-1,
                   expected=-1, prev_head=0, prev_cursor=0, prev_lag=0, closed=0,
                   active=1, wait=IDLE, retired=0, refs=2)
    anchors = {"std/sync/broadcast/broadcast.kova": (
        "fn signal_locked(", "slot.active == 1 && (!only_waiting || slot.waiting != 0)",
        "slot.wake.complete()", "fn close_locked(", "self.signal_locked(false)",
        "pub fn send(", "state_closed_word()) != 0", "self.ring.set(head % width, value)",
        "state_head_word(), head + 1", "self.signal_locked(true)",
        "fn retire_locked(", "retired.wake.destroy()", "fn take_locked(",
        "slot.active != 1 || slot.generation != self.generation",
        "if slot.cursor < oldest", "let skipped = oldest - slot.cursor", "slot.cursor = oldest",
        "if slot.cursor < head", "slot.cursor = sequence + 1", "ring.iter_get(sequence % width)",
        "state_closed_word()) != 0", "slot.waiting = 1", "if slot.active == -1",
        "self.retire_locked(slot)", "broadcast.release()", "slot.active = -1",
        "if slot.waiting != 0", "slot.wake.complete()", "self.retire_locked(slot)")}
    mutants = {"ignore_lag": "sequence", "omit_skip": "accounting",
               "early_drop": "lifetime", "skip_close_wake": "notification"}

    def steps(self, s, mutant):
        for name, guard, updates in self.actions(s, mutant):
            yield name, guard, dict(updates, prev_head=s.head, prev_cursor=s.cursor, prev_lag=s.lag)

    def actions(self, s, mutant):
        notify = choose(s.wait == WAITING, SIGNALED, s.wait)
        pending = (s.wait == WAITING) | (s.wait == SIGNALED)
        # Sequence tags are the values. Higher bits never wrap at this bound.
        yield "send", (s.closed == 0) & (s.head < 4), dict(
            even=choose((s.head & 1) == 0, s.head, s.even),
            odd=choose((s.head & 1) == 1, s.head, s.odd), head=s.head + 1, wait=notify)
        yield "close", s.closed == 0, dict(
            closed=1, wait=s.wait if mutant == "skip_close_wake" else notify)

        ready = (s.active == 1) & ((s.wait == IDLE) | (s.wait == RETURNED))
        oldest = choose(s.head > 2, s.head - 2, 0)
        yield "lagged", ready & (s.cursor < oldest), dict(
            cursor=oldest, lag=s.lag if mutant == "omit_skip" else s.lag + oldest - s.cursor)
        readable = ready & (s.cursor < s.head)
        if mutant != "ignore_lag":
            readable = readable & (s.cursor >= oldest)
        yield "take", readable, dict(
            cursor=s.cursor + 1, reads=s.reads + 1, expected=s.cursor,
            received=choose((s.cursor & 1) == 0, s.even, s.odd))
        # One recv may block. Other calls are try_recv. The in-flight recv
        # owns a temporary reference until it returns from the wait.
        yield "arm", (s.wait == IDLE) & ready & (s.cursor == s.head) & (s.closed == 0), dict(
            wait=WAITING, refs=s.refs + 1)
        retire = 1 if mutant == "early_drop" else choose(pending, 0, 1)
        yield "destroy_receiver", s.active == 1, dict(
            active=0, wait=notify, retired=retire, refs=s.refs - retire)
        yield "return_wait", s.wait == SIGNALED, dict(
            wait=RETURNED, refs=s.refs - 1 - (1 - s.active), retired=1 - s.active)
        yield "complete", self.terminal(s), {}

    @staticmethod
    def terminal(s):
        return (s.closed == 1) & ((s.wait == IDLE) | (s.wait == RETURNED)) & (
            (s.retired == 1) | (s.head == s.cursor))

    @staticmethod
    def safe(s):
        waiting = (s.wait == WAITING) | (s.wait == SIGNALED)
        return dict(
            monotonic=(s.head >= s.prev_head) & (s.cursor >= s.prev_cursor) & (s.lag >= s.prev_lag),
            accounting=(s.cursor <= s.head) & (s.cursor == s.reads + s.lag),
            sequence=s.received == s.expected,
            notification=(s.wait != WAITING) | ((s.closed == 0) & (s.active == 1)
                                               & (s.cursor == s.head)),
            lifetime=(s.retired == choose(waiting, 0, 1 - s.active))
                     & (s.refs == 2 - s.retired + choose(waiting, 1, 0)))

    def covers(self, s):
        return dict(wrapped=(s.head == 4) & (s.lag == 2) & (s.received == 3)
                            & self.terminal(s),
                    draining=(s.closed == 1) & (s.cursor < s.head) & (s.active == 1),
                    deferred=(s.wait == SIGNALED) & (s.active == 0) & (s.retired == 0),
                    retired=(s.retired == 1) & (s.wait == RETURNED) & (s.refs == 1))
