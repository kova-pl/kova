"""Watch allows coalescing but returns a consistent latest-value snapshot."""
from .engine import choose

FREE, WRITER, LEFT, RIGHT = range(4)


class Watch:
    depth = 12
    initial = dict(gate=FREE, value=0, version=0, sampled=0,
                   left=0, right=0, left_value=0, right_value=0, skipped=0)
    mutants = {"split_read": "coherent", "forget_version": "deadlock",
               "retry_changed": "completion"}
    anchors = {"std/sync/watch_flight.kova": (
        "pub struct Watch[T]", "pub fn send(self, move value: T)", "self.gate.lock()",
        "defer self.gate.unlock()", "self.value_cell.set(move value)",
        "self.version_cell.set(self.version_cell.get() + 1)",
        "pub fn recv_if_changed(", "self.gate.lock()", "defer self.gate.unlock()",
        "let current = self.version_cell.get()", "if current == seen_version",
        "return None", "value: self.value_cell.get()", "version: current")}

    def steps(self, s, mutant):
        # Each value is tagged with its sending epoch. Unchanged polls do
        # no work, so readers step only when recv_if_changed can return Some.
        yield "send.store", (s.gate == FREE) & (s.value < 2), dict(
            gate=WRITER, value=s.value + 1)
        yield "send.publish", s.gate == WRITER, dict(
            gate=FREE, version=s.version + int(mutant != "forget_version"))
        for slot, actor in (("left", LEFT), ("right", RIGHT)):
            seen = getattr(s, slot)
            yield slot + ".version", (s.gate == FREE) & (s.version != seen), dict(
                gate=actor, sampled=s.version)
            if mutant == "retry_changed":
                # Return None despite a new version. A polling reader stays
                # runnable and can miss the completion bound without deadlock.
                yield slot + ".miss", s.gate == actor, dict(gate=FREE)
            yield slot + ".value", s.gate == actor, {
                "gate": FREE, slot: s.sampled, slot + "_value": s.value,
                "skipped": choose(s.sampled - seen > 1, 1, s.skipped)}
            if mutant == "split_read":
                # Unlock between the two loads, allowing an intervening send.
                yield slot + ".interleave", (s.gate == actor) & (s.value < 2), dict(
                    value=s.value + 1, version=s.version + 1)
        yield "complete", self.terminal(s), {}

    @staticmethod
    def terminal(s):
        return (s.gate == FREE) & (s.left == 2) & (s.right == 2)

    @staticmethod
    def safe(s):
        return dict(coherent=(s.left_value == s.left) & (s.right_value == s.right),
                    current=(s.left <= s.version) & (s.right <= s.version))

    def covers(self, s):
        return dict(coalesced=self.terminal(s) & (s.skipped == 1),
                    all_versions=self.terminal(s) & (s.skipped == 0))
