"""Width-two Broadcast projected onto one independently lagging subscriber."""
from .engine import choose

IDLE, WAITING, SIGNALED, RETURNED = range(4)


class Ring:
    depth = 12
    initial = dict(head=0, even=-1, odd=-1, cursor=0, lag=0, reads=0, received=-1,
                   expected=-1, prev_head=0, prev_cursor=0, prev_lag=0, closed=0,
                   active=1, wait=IDLE, prev_wait=IDLE, retired=0, refs=2)
    anchors = {"std/sync/queue_core.kova": (
        "fn oldest(", "if head > width { return head - width }", "return 0",
        "fn bucket(", "return sequence % width", "fn publish(",
        "if closed || head == 9223372036854775807 { return -1 }", "return head + 1"),
        "std/sync/broadcast/broadcast.kova": (
        "fn signal_locked(", "slot.active == 1 && (!only_waiting || slot.waiting != 0)",
        "slot.wake.complete()", "fn close_locked(", "self.signal_locked(false)",
        "pub fn send(", "state_closed_word()) != 0", "let next = queue_core.publish(head, closed)",
        "if next < 0", "self.ring.set(queue_core.bucket(head, width), move entry)",
        "state_head_word(), next", "self.signal_locked(true)",
        "fn retire_locked(", "retired.wake.destroy()", "fn take_locked(",
        "slot.active != 1 || slot.generation != self.generation",
        "queue_core.oldest(head, width)", "if slot.cursor < oldest", "let skipped = oldest - slot.cursor", "slot.cursor = oldest",
        "if slot.cursor < head", "slot.cursor = sequence + 1", "retain_entry[T](self.broadcast.ring, queue_core.bucket(sequence, width))",
        "state_closed_word()) != 0", "fn recv_with_timeout(", "broadcast.retain()",
        "defer broadcast.release()", "while true", "let result = self.take_locked()",
        "slot.waiting = 1", "wake.wait_deadline(limit)", "broadcast.lock_gate()",
        "if slot.active == -1", "self.retire_locked(slot)", "broadcast.release()",
        "slot.waiting = 0", "slot.wake = Completion.create()", "slot.active = -1",
        "if slot.waiting != 0", "slot.wake.complete()", "self.retire_locked(slot)")}
    mutants = {"ignore_lag": "sequence", "omit_skip": "accounting",
               "early_drop": "lifetime", "skip_close_wake": "notification",
               "skip_recheck": "recheck"}

    def steps(self, s, mutant):
        for name, guard, updates in self.actions(s, mutant):
            yield name, guard, dict(updates, prev_head=s.head, prev_cursor=s.cursor,
                                    prev_lag=s.lag, prev_wait=s.wait)

    def actions(self, s, mutant):
        notify = choose(s.wait == WAITING, SIGNALED, s.wait)
        pending = (s.wait == WAITING) | (s.wait == SIGNALED)
        # Sequence tags are the values. Higher bits never wrap at this bound.
        yield "send", (s.closed == 0) & (s.head < 4), dict(
            even=choose((s.head & 1) == 0, s.head, s.even),
            odd=choose((s.head & 1) == 1, s.head, s.odd), head=s.head + 1, wait=notify)
        yield "close", s.closed == 0, dict(
            closed=1, wait=s.wait if mutant == "skip_close_wake" else notify)

        # A signaled recv resets the completion and retries take_locked under
        # the same gate. Release its operation reference with the result.
        waking = s.wait == SIGNALED
        ready = (s.active == 1) & (s.wait != WAITING)
        finish = dict(wait=choose(waking, RETURNED, s.wait), refs=choose(waking, s.refs - 1, s.refs))
        oldest = choose(s.head > 2, s.head - 2, 0)
        yield "lagged", ready & (s.cursor < oldest), dict(
            **finish, cursor=oldest, lag=s.lag if mutant == "omit_skip" else s.lag + oldest - s.cursor)
        readable = ready & (s.cursor < s.head)
        if mutant != "ignore_lag":
            readable = readable & (s.cursor >= oldest)
        yield "take", readable, dict(
            **finish, cursor=s.cursor + 1, reads=s.reads + 1, expected=s.cursor,
            received=choose((s.cursor & 1) == 0, s.even, s.odd))
        # One recv may block. Other calls are try_recv.
        yield "arm", (s.wait == IDLE) & ready & (s.cursor == s.head) & (s.closed == 0), dict(
            wait=WAITING, refs=s.refs + 1)
        retire = 1 if mutant == "early_drop" else choose(pending, 0, 1)
        yield "destroy_receiver", s.active == 1, dict(
            active=0, wait=notify, retired=retire, refs=s.refs - retire)
        # Only a destroyed receiver or a drained, closed ring returns Closed.
        closed = (s.active == 0) | ((s.closed == 1) & (s.cursor == s.head))
        yield "return_wait", waking if mutant == "skip_recheck" else waking & closed, dict(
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
            recheck=(s.prev_wait != SIGNALED) | (s.wait != RETURNED) | (s.active == 0)
                    | (s.cursor > s.prev_cursor) | ((s.closed == 1) & (s.prev_cursor == s.prev_head)),
            lifetime=(s.retired == choose(waiting, 0, 1 - s.active))
                     & (s.refs == 2 - s.retired + choose(waiting, 1, 0)))

    def covers(self, s):
        resumed = (s.prev_wait == SIGNALED) & (s.wait == RETURNED) & (s.active == 1)
        return dict(wrapped=(s.head == 4) & (s.lag == 2) & (s.received == 3)
                            & self.terminal(s),
                    wake_take=resumed & (s.received == s.prev_cursor),
                    wake_lag=resumed & (s.lag > s.prev_lag),
                    wake_closed=resumed & (s.closed == 1) & (s.prev_cursor == s.prev_head),
                    draining=(s.closed == 1) & (s.cursor < s.head) & (s.active == 1),
                    deferred=(s.wait == SIGNALED) & (s.active == 0) & (s.retired == 0),
                    retired=(s.retired == 1) & (s.wait == RETURNED) & (s.refs == 1))
