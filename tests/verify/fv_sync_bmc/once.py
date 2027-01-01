"""Two contenders, one optional unwind, then a terminating initializer."""

NEW, SLOW, INIT, WRITTEN, UNLOCK, DONE = range(6)


class Once:
    depth = 10
    initial = dict(owner=0, payload=0, ready=0, writes=0, failed=0, pc0=0, pc1=0, observed=0)
    mutants = {"publish_first": "publication", "strand_owner": "deadlock",
               "skip_recheck": "single_write"}

    def __init__(self, atomic):
        self.atomic = atomic
        if atomic:
            self.anchors = {"std/sync/once_lock.kova": (
                "fn claim(", "let lease = -builtin.lossy_to[i64](id)", "atomic_load_i64(word, .Acquire)", "if state == INIT",
                "atomic_cmpxchg_i64_relaxed_failure(word, UNINIT, lease, 0, .Acquire)",
                "fn arm(", "atomic_store_i64(word, UNINIT, .Release)",
                "keel_cleanup_register_owned(key, rollback, self.word())",
                "fn publish(", "*storage = move value",
                "atomic_store_i64(unsafe { self.word() }, INIT, .Release)",
                "fn with_or_init", "self.slot.arm(key)", "let value = init()",
                "keel_cleanup_remove(key)", "self.slot.publish(move value)")}
        else:
            self.anchors = {"std/sync/locks.kova": (
                "struct OnceState", "fn is_ready(", "self.state.ready.address), .Acquire",
                "fn get_or_init(", "if self.is_ready()", "let guard = slot.lock()",
                "defer guard.drop()", "if let Some(value) = slot.cell.get()",
                "let value = init()", "slot.cell.set(Some(value))",
                "self.state.ready.address), 1, .Release", "struct LazyLock",
                "return self.once.get_or_init(self.init)")}

    def steps(self, s, mutant):
        for actor, field in enumerate(("pc0", "pc1"), 1):
            pc = getattr(s, field)

            def advance(next_pc, **updates):
                return {field: next_pc, **updates}

            yield f"acquire{actor}", (pc == NEW) & (s.ready == 1), advance(
                DONE, observed=s.payload)
            if self.atomic:
                waiting = pc == NEW
            else:
                yield f"miss{actor}", (pc == NEW) & (s.ready == 0), advance(SLOW)
                waiting = pc == SLOW
                yield f"recheck{actor}", waiting & (s.owner == 0) & (s.payload == 1), advance(
                    DONE, observed=s.payload)
            claim = waiting & (s.owner == 0)
            if mutant != "skip_recheck":
                claim = claim & (s.ready == 0)
            yield f"claim{actor}", claim, advance(INIT, owner=actor)
            yield f"panic{actor}", (pc == INIT) & (s.failed == 0), advance(
                NEW, failed=1, owner=actor if mutant == "strand_owner" else 0)
            yield f"write{actor}", pc == INIT, advance(
                WRITTEN, payload=1, writes=s.writes + 1)
            yield f"publish{actor}", pc == WRITTEN, advance(
                DONE if self.atomic else UNLOCK, ready=1, owner=0 if self.atomic else actor)
            if mutant == "publish_first":
                yield f"early{actor}", pc == INIT, advance(INIT, ready=1)
            if not self.atomic:
                yield f"unlock{actor}", pc == UNLOCK, advance(DONE, owner=0)
        yield "complete", self.terminal(s), {}

    @staticmethod
    def terminal(s):
        return (s.pc0 == DONE) & (s.pc1 == DONE) & (s.ready == 1) & (s.owner == 0)

    @staticmethod
    def safe(s):
        return dict(single_write=s.writes <= 1, publication=s.ready <= s.payload,
                    exclusion=(s.pc0 != INIT) | (s.pc1 != INIT),
                    initialized=((s.pc0 != DONE) & (s.pc1 != DONE)) | (s.ready == 1))

    def covers(self, s):
        return dict(recovered=(s.failed == 1) & self.terminal(s), reader=s.observed == 1)
