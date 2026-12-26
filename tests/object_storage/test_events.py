"""RFC 0010 object and storage lifetime traces."""
from dataclasses import dataclass
import unittest


@dataclass(frozen=True)
class Event:
    action: str
    object_id: str
    storage_id: str
    generation: int
    owner: str
    recipient: str = ""


def validate(events):
    """Replay independent of the allocator. A retained slot may stay idle."""
    slots = {}
    owners = {}
    finished = set()
    ended = set()
    dropped = set()
    pinned = set()
    returned = set()
    outcomes = []
    for e in events:
        a, obj, slot, gen = e.action, e.object_id, e.storage_id, e.generation
        key = (obj, slot, gen)
        old = slots.get(slot)
        if a in ("allocate", "reuse"):
            if old in pinned:
                raise ValueError("reuse while pinned")
            if (obj in owners or slot in returned or
                    (a == "allocate" and old is not None) or
                    (a == "reuse" and (old not in dropped or gen <= old[2]))):
                raise ValueError("invalid slot transition")
            slots[slot] = key
            owners[obj] = e.owner
            continue
        if old != key or slot in returned or owners[obj] != e.owner:
            raise ValueError("stale access or wrong owner")
        if a == "return" and key in dropped:
            returned.add(slot)
        elif key in dropped:
            raise ValueError("double drop or use after drop")
        elif a == "move" and e.recipient and e.recipient != e.owner:
            owners[obj] = e.recipient
        elif a in ("commit", "abort") and key not in finished:
            finished.add(key)
            outcomes.append((obj, a))
        elif a == "pin" and key not in pinned and key not in ended:
            pinned.add(key)
        elif a == "last_access" and key not in ended:
            ended.add(key)
        elif a == "unlock" and key in pinned:
            if key not in ended:
                raise ValueError("premature unlock")
            pinned.remove(key)
        elif a == "destructor" and key in ended and key not in pinned:
            dropped.add(key)
        else:
            raise ValueError("invalid event order")
    if len(owners) != len(dropped) or finished != dropped:
        raise ValueError("lost responsibility")
    return outcomes


def lifetime(obj, slot, gen, outcome):
    def row(action):
        return Event(action, obj, slot, gen, "worker")

    return [
        Event("allocate" if gen == 1 else "reuse", obj, slot, gen, "caller"),
        Event("move", obj, slot, gen, "caller", "worker"),
        row("pin"), row(outcome), row("last_access"), row("unlock"),
        row("destructor"),
    ]


class Criteria(unittest.TestCase):
    def test_pool_and_heap(self):
        first = lifetime("a", "slot", 1, "commit")
        pooled = first + lifetime("b", "slot", 2, "abort")
        heap = (first + [Event("return", "a", "slot", 1, "worker")] +
                lifetime("b", "other", 1, "abort") +
                [Event("return", "b", "other", 1, "worker")])
        self.assertEqual(validate(heap), [("a", "commit"), ("b", "abort")])
        self.assertEqual(validate(pooled), validate(heap))

    def test_handle_can_die_while_payload_pinned(self):
        payload = lifetime("payload", "block", 1, "commit")
        handle = lifetime("handle", "stack", 1, "commit")
        validate(payload[:3] + handle + payload[3:])

    def test_invalid(self):
        t = lifetime("a", "slot", 1, "commit")
        for reason, trace in [
            ("premature unlock", t[:4] + [t[5], t[4], t[6]]),
            ("double drop", t + t[-1:]),
            ("reuse while pinned", t[:5] + lifetime("b", "slot", 2, "abort")),
            ("lost responsibility", t[:-1]),
            ("lost responsibility", t[:3] + t[4:]),
            ("wrong owner", t[:2] + t[1:]),
            ("stale access", t + lifetime("b", "slot", 2, "abort") + t[-1:]),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                validate(trace)


if __name__ == "__main__":
    unittest.main()
