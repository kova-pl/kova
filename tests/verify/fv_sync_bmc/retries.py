"""SingleFlight with two registered followers, including recursive retry."""
from .engine import choose

WAIT, COPY, RETRY, LEAD, AGAIN, RETURN, DONE = range(7)
ACTIVE, SUCCESS, PANIC, CANCEL = range(4)


class Flight:
    depth = 10
    initial = dict(first=ACTIVE, refs=2, permits=0, live=1, payload=0, epoch=1,
                   a=WAIT, b=WAIT, value_a=0, value_b=0, epoch_a=1, epoch_b=1,
                   joined=0, ticket=0, result=0)
    mutants = {"short_signal": "deadlock", "early_release": "lifetime",
               "stale_copy": "epoch", "read_after_unlock": "epoch"}
    anchors = {"std/sync/watch_flight.kova": (
        "fn release_entry(", "retired.push(value_index)", "signal_word(), 0)", "fn signal_waiters(",
        "while released < count", "signal.release()", "fn store_value(",
        "Some(reused)", "values.set(reused, value)", "fn finish_entry(",
        "lock_unconditionally(self.gate)", "self.store_value(slot, result)",
        "flight_failed_word(), 1", "flight_done_word(), 1", "flight_active_word(), 0",
        "calls.remove(key)", "self.signal_waiters(slot, waiters)",
        "fn take_follower_result(", "status == 1 && !failed && value_index >= 0",
        "items.iter_get(value_index)", "flight_waiters_word()) - 1",
        "if waiters == 0 && done && !active", "self.release_entry(slot)",
        "flight_waiters_word()) + 1", "if !finished", "self.finish_entry(slot, key, None)",
        "self.finish_entry(slot, key, Some(value))", "keel_sync_sem_acquire(signal_handle)",
        "self.take_follower_result(slot, status)", "if let Some(hook) = after_follower_unlock",
        "return self.call_with_follower_hook")}

    def steps(self, s, mutant):
        for outcome, label in ((SUCCESS, "success"), (PANIC, "panic"), (CANCEL, "cancel")):
            yield label, s.first == ACTIVE, dict(
                first=outcome, payload=int(outcome == SUCCESS),
                permits=s.refs - int(mutant == "short_signal"),
                live=int(mutant != "early_release"))

        # A subsequent call can overwrite the retired value index while
        # a follower is paused at after_follower_unlock.
        yield "reuse_index", (s.first == SUCCESS) & (s.live == 0) & (s.epoch == 1), dict(
            epoch=2, payload=2)

        for field, pc, peer in (("a", s.a, s.b), ("b", s.b, s.a)):
            value = "value_" + field
            epoch = "epoch_" + field
            yield field + ".acquire", (pc == WAIT) & (s.permits > 0), {
                field: COPY, "permits": s.permits - 1}
            # Copy while holding the gate, before releasing the last slot reference.
            yield field + ".take", pc == COPY, {
                field: choose(s.first == SUCCESS, RETURN, RETRY), value: s.payload,
                "refs": s.refs - 1, "live": choose(s.refs == 1, 0, s.live)}
            returned = s.payload if mutant == "read_after_unlock" else getattr(s, value)
            yield field + ".return", pc == RETURN, {field: DONE, value: returned}

            # Failure removes the key. A retry can run concurrently with
            # the first slot's last reader, or join the retry already running.
            yield field + ".lead", (pc == RETRY) & (peer != LEAD), {
                field: LEAD, epoch: s.epoch + 1, "epoch": s.epoch + 1}
            yield field + ".join", (pc == RETRY) & (peer == LEAD), {
                field: AGAIN, epoch: s.epoch, "joined": s.epoch}
            yield field + ".finish", pc == LEAD, {
                field: DONE, value: s.epoch, "ticket": choose(peer == AGAIN, 1, 0),
                "result": choose(peer == AGAIN, s.epoch, 0)}
            yield field + ".retry_take", (pc == AGAIN) & (s.ticket == 1), {
                field: DONE, value: 1 if mutant == "stale_copy" else s.result,
                "ticket": 0, "result": 0}
        yield "complete", self.terminal(s), {}

    @staticmethod
    def terminal(s):
        return (s.a == DONE) & (s.b == DONE) & (s.live == 0) & (s.ticket == 0)

    @staticmethod
    def safe(s):
        return dict(lifetime=(s.live == choose(s.refs > 0, 1, 0))
                    & (s.refs == choose(s.a <= COPY, 1, 0) + choose(s.b <= COPY, 1, 0)),
                    epoch=((s.a != DONE) | (s.value_a == s.epoch_a))
                          & ((s.b != DONE) | (s.value_b == s.epoch_b)),
                    permits=(s.permits >= 0) & (s.permits <= s.refs),
                    exclusive=(s.a != LEAD) | (s.b != LEAD))

    def covers(self, s):
        return dict(success=(s.first == SUCCESS) & self.terminal(s),
                    reused=(s.first == SUCCESS) & (s.epoch == 2)
                           & ((s.a == RETURN) | (s.b == RETURN)),
                    panic=(s.first == PANIC) & self.terminal(s),
                    canceled=(s.first == CANCEL) & self.terminal(s),
                    overlap=(s.refs > 0) & (s.epoch > 1),
                    shared=(s.joined == 2) & self.terminal(s),
                    sequential=(s.epoch == 3) & self.terminal(s))
