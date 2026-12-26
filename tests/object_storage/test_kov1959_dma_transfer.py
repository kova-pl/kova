"""KOV-1959 in-flight DMA cancel and late-completion contract model.

The model replays the public `std.io.DmaTransfer` ownership contract over a
controlled completion queue. It is independent of the allocator: cases are
scripted sequences of submission, rejection, cancellation, device takeover,
parent retirement, and terminal completion. Real adapter observations are
checked separately by `RealAdapterEvidence`, which runs the companion Kova
fixture against the live runtime pin ledger.
"""
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("kov1959_dma_transfer.kova")
EXPECTED_TRACE = "SFCTQCTQGH"
TRACE_FIELDS = {
    "S": "submission_rejected_before_admission",
    "F": "submission_rejected_after_admission",
    "C": "cancel_in_flight",
    "T": "device_takeover_write",
    "Q": "platform_quiescence",
    "G": "generation_reuse",
    "H": "confirmed_handoff",
}


class ContractError(ValueError):
    """A transition that the DmaTransfer contract must forbid."""


@dataclass
class Buffer:
    generation: int
    size: int
    payload: int
    pin: bool = True
    state: str = "pinned"
    committed: int = 0
    confirmed: int = 0
    handed: int = 0
    releases: int = 0
    destroyed: int = 0
    reclaimed: int = 0


@dataclass
class Ledger:
    buffers: dict = field(default_factory=dict)
    next_generation: int = 1
    parent_alive: bool = True
    terminal: set = field(default_factory=set)
    ignored: list = field(default_factory=list)
    events: list = field(default_factory=list)
    pins: int = 0


class ControlledQueue:
    """Simulated platform notifications, one terminal packet per operation."""

    def __init__(self):
        self.ledger = Ledger()

    def _buffer(self, slot):
        buffer = self.ledger.buffers.get(slot)
        if buffer is None:
            raise ContractError(f"unknown slot {slot}")
        return buffer

    def _live(self, slot, generation):
        buffer = self._buffer(slot)
        if buffer.generation != generation:
            return None
        return buffer

    def _release_pin(self, buffer):
        if not buffer.pin:
            raise ContractError("double release of an arena DMA pin")
        buffer.pin = False
        buffer.releases += 1
        self.ledger.pins -= 1

    def admit(self, slot, size, payload=0xA5):
        if size <= 0:
            self.ledger.events.append(("reject-before-admission", slot, size))
            raise ContractError("invalid buffer size")
        existing = self.ledger.buffers.get(slot)
        if existing is not None and existing.pin:
            raise ContractError("slot reuse while a generation is live")
        generation = self.ledger.next_generation
        self.ledger.next_generation += 1
        self.ledger.buffers[slot] = Buffer(generation, size, payload)
        self.ledger.pins += 1
        self.ledger.events.append(("admit", slot, generation, size, "pin"))
        return generation

    def submit(self, slot, generation):
        buffer = self._live(slot, generation)
        if buffer is None or buffer.state != "pinned" or not buffer.pin:
            raise ContractError("submission without an owned pinned buffer")
        buffer.state = "submitted"
        self.ledger.events.append(("submit", slot, generation))
        return generation

    def reject(self, slot, generation, error="InvalidInput"):
        buffer = self._live(slot, generation)
        if buffer is None or buffer.state != "submitted" or not buffer.pin:
            raise ContractError("rejection outside an admitted submission")
        buffer.state = "returned"
        self._release_pin(buffer)
        self.ledger.events.append(("returned", slot, generation, error, buffer.payload))
        return buffer

    def cancel(self, slot, generation):
        buffer = self._live(slot, generation)
        if buffer is None or buffer.state != "submitted" or not buffer.pin:
            raise ContractError("cancel outside an in-flight submission")
        buffer.state = "orphaned"
        self.ledger.events.append(("waiter-exit", slot, generation, "pin-held"))
        return "CanceledInFlight"

    def device_write(self, slot, generation, committed):
        buffer = self._live(slot, generation)
        if buffer is None or buffer.state not in ("submitted", "orphaned") or not buffer.pin:
            raise ContractError("device write after quiescence")
        if committed < 0 or committed > buffer.size:
            raise ContractError("impossible committed byte count")
        buffer.committed = committed
        self.ledger.events.append(("device-write", slot, generation, committed))
        return committed

    def retire_parent(self, slot):
        buffer = self._buffer(slot)
        if buffer.state not in ("submitted", "orphaned") or not buffer.pin:
            raise ContractError("parent retirement without an outstanding transfer")
        self.ledger.parent_alive = False
        self.ledger.events.append(("parent-retired", slot, buffer.generation))
        return buffer

    def deliver(self, slot, generation, outcome="final"):
        buffer = self._buffer(slot)
        key = (slot, generation)
        if generation > buffer.generation:
            raise ContractError("unknown completion id")
        if generation < buffer.generation or key in self.ledger.terminal:
            self.ledger.ignored.append((slot, generation, "stale-or-duplicate"))
            self.ledger.events.append(("ignored-notification", slot, generation))
            return "ignored"
        if buffer.state in ("completed", "returned", "quiesced", "rejected"):
            self.ledger.ignored.append((slot, generation, "after-terminal"))
            self.ledger.events.append(("ignored-notification", slot, generation))
            return "ignored"
        self.ledger.terminal.add(key)
        if outcome == "error":
            buffer.state = "quiesced"
            buffer.destroyed += 1
            self._release_pin(buffer)
            self.ledger.events.append(("destroyed", slot, generation, buffer.committed))
            return None
        if buffer.state == "orphaned":
            buffer.state = "quiesced"
            buffer.destroyed += 1
            self._release_pin(buffer)
            self.ledger.events.append(("quiesced", slot, generation, buffer.committed))
            return None
        buffer.state = "completed"
        self.ledger.events.append(("completion", slot, generation, buffer.committed))
        return buffer

    def handoff(self, slot, generation):
        buffer = self._live(slot, generation)
        if buffer is None or buffer.state != "completed" or not buffer.pin:
            raise ContractError("handoff without a confirmed live completion")
        buffer.state = "returned"
        buffer.handed += 1
        buffer.confirmed = buffer.committed
        self._release_pin(buffer)
        self.ledger.events.append(
            ("handoff", slot, generation, buffer.confirmed, buffer.payload))
        return buffer

    def unpin(self, slot, generation):
        buffer = self._live(slot, generation)
        if buffer is None or not buffer.pin:
            raise ContractError("double release of an arena DMA pin")
        self._release_pin(buffer)
        self.ledger.events.append(("manual-unpin", slot, generation))
        return buffer

    def reclaim(self, slot, generation):
        buffer = self._live(slot, generation)
        if buffer is None:
            raise ContractError("reclaim of an unknown generation")
        if buffer.pin:
            raise ContractError("parent revoked before platform quiescence")
        if buffer.state not in ("returned", "quiesced"):
            raise ContractError("reclaim before terminal completion")
        if buffer.reclaimed:
            raise ContractError("double destruction of buffer and pin")
        buffer.reclaimed += 1
        buffer.state = "gone"
        self.ledger.events.append(("reclaimed", slot, generation))
        return buffer


def cancel_to_quiescence(queue, size=4096):
    slot = "slot"
    generation = queue.admit(slot, size)
    queue.submit(slot, generation)
    queue.cancel(slot, generation)
    queue.device_write(slot, generation, size)
    return slot, generation


class SimulatedNotifications(unittest.TestCase):
    def test_submission_rejection_before_admission(self):
        queue = ControlledQueue()
        with self.assertRaises(ContractError):
            queue.admit("slot", 0)
        self.assertEqual(queue.ledger.pins, 0)
        self.assertEqual(queue.ledger.buffers, {})
        self.assertEqual(queue.ledger.events[0][0], "reject-before-admission")

    def test_submission_rejection_after_admission_returns_once(self):
        queue = ControlledQueue()
        generation = queue.admit("slot", 512, payload=0x42)
        queue.submit("slot", generation)
        buffer = queue.reject("slot", generation)
        self.assertFalse(buffer.pin)
        self.assertEqual(buffer.state, "returned")
        self.assertEqual(buffer.payload, 0x42)
        self.assertEqual(queue.ledger.pins, 0)
        with self.assertRaises(ContractError):
            queue.unpin("slot", generation)
        queue.reclaim("slot", generation)
        self.assertEqual(buffer.reclaimed, 1)

    def test_inflight_cancel_exits_waiter_but_keeps_pin(self):
        queue = ControlledQueue()
        slot, generation = cancel_to_quiescence(queue, 131089)
        buffer = queue.ledger.buffers[slot]
        self.assertEqual(buffer.state, "orphaned")
        self.assertTrue(buffer.pin)
        self.assertEqual(buffer.committed, 131089)
        kinds = [event[0] for event in queue.ledger.events]
        self.assertEqual(kinds, ["admit", "submit", "waiter-exit", "device-write"])
        with self.assertRaises(ContractError):
            queue.reclaim(slot, generation)
        self.assertIsNone(queue.deliver(slot, generation))
        self.assertEqual(buffer.destroyed, 1)
        self.assertEqual(buffer.releases, 1)
        self.assertEqual(buffer.state, "quiesced")
        self.assertFalse(buffer.pin)
        self.assertEqual(queue.ledger.pins, 0)
        queue.reclaim(slot, generation)
        self.assertEqual(buffer.reclaimed, 1)

    def test_stale_duplicate_after_terminal_never_releases_newer(self):
        queue = ControlledQueue()
        slot, old = cancel_to_quiescence(queue, 4096)
        queue.deliver(slot, old)
        newer = queue.admit(slot, 8192, payload=0x11)
        queue.submit(slot, newer)
        queue.device_write(slot, newer, 8192)
        self.assertEqual(queue.deliver(slot, old), "ignored")
        self.assertEqual(queue.deliver(slot, old), "ignored")
        buffer = queue.ledger.buffers[slot]
        self.assertEqual(buffer.generation, newer)
        self.assertEqual(buffer.state, "submitted")
        self.assertTrue(buffer.pin)
        self.assertEqual(buffer.payload, 0x11)
        self.assertEqual(queue.ledger.ignored,
                         [(slot, old, "stale-or-duplicate"),
                          (slot, old, "stale-or-duplicate")])

    def test_confirmed_handoff_once_with_committed_bytes(self):
        queue = ControlledQueue()
        generation = queue.admit("slot", 4096, payload=0x70)
        queue.submit("slot", generation)
        queue.device_write("slot", generation, 256)
        buffer = queue.deliver("slot", generation)
        self.assertEqual(buffer.state, "completed")
        self.assertTrue(buffer.pin)
        handed = queue.handoff("slot", generation)
        self.assertEqual(handed.handed, 1)
        self.assertEqual(handed.releases, 1)
        self.assertEqual(handed.confirmed, 256)
        self.assertEqual(handed.payload, 0x70)
        with self.assertRaises(ContractError):
            queue.handoff("slot", generation)
        with self.assertRaises(ContractError):
            queue.unpin("slot", generation)
        self.assertEqual(queue.ledger.pins, 0)

    def test_duplicate_completion_before_handoff_is_ignored(self):
        queue = ControlledQueue()
        generation = queue.admit("slot", 64)
        queue.submit("slot", generation)
        queue.deliver("slot", generation)
        self.assertEqual(queue.deliver("slot", generation), "ignored")
        self.assertEqual(queue.handoff("slot", generation).handed, 1)

    def test_negative_committed_bytes_rejected(self):
        queue = ControlledQueue()
        generation = queue.admit("slot", 64)
        queue.submit("slot", generation)
        with self.assertRaises(ContractError):
            queue.device_write("slot", generation, -1)
        with self.assertRaises(ContractError):
            queue.device_write("slot", generation, 65)

    def test_parent_revocation_requires_quiescence(self):
        queue = ControlledQueue()
        slot, generation = cancel_to_quiescence(queue, 4096)
        queue.retire_parent(slot)
        self.assertFalse(queue.ledger.parent_alive)
        with self.assertRaises(ContractError):
            queue.reclaim(slot, generation)
        queue.deliver(slot, generation)
        queue.reclaim(slot, generation)
        self.assertEqual(queue.ledger.buffers[slot].reclaimed, 1)
        self.assertEqual(queue.ledger.buffers[slot].releases, 1)
        with self.assertRaises(ContractError):
            queue.reclaim(slot, generation)

    def test_double_cancel_and_double_completion_rejected(self):
        queue = ControlledQueue()
        generation = queue.admit("slot", 64)
        queue.submit("slot", generation)
        queue.cancel("slot", generation)
        with self.assertRaises(ContractError):
            queue.cancel("slot", generation)
        queue.deliver("slot", generation)
        with self.assertRaises(ContractError):
            queue.handoff("slot", generation)

    def test_generation_reuse_across_multiple_cycles(self):
        queue = ControlledQueue()
        observed = []
        for _ in range(4):
            generation = queue.admit("slot", 128)
            queue.submit("slot", generation)
            queue.device_write("slot", generation, 128)
            queue.deliver("slot", generation)
            queue.handoff("slot", generation)
            observed.append(generation)
            queue.reclaim("slot", generation)
        self.assertEqual(observed, sorted(set(observed)))
        self.assertEqual(queue.ledger.pins, 0)

    def test_waiter_exit_is_distinct_from_quiescence(self):
        queue = ControlledQueue()
        slot, generation = cancel_to_quiescence(queue, 4096)
        buffer = queue.ledger.buffers[slot]
        self.assertEqual(buffer.state, "orphaned")
        self.assertTrue(buffer.pin)
        self.assertEqual(buffer.destroyed, 0)
        queue.retire_parent(slot)
        self.assertTrue(buffer.pin)
        queue.deliver(slot, generation)
        kinds = [event[0] for event in queue.ledger.events if event[0] != "ignored-notification"]
        self.assertEqual(
            kinds,
            ["admit", "submit", "waiter-exit", "device-write",
             "parent-retired", "quiesced"],
        )
        self.assertEqual(buffer.destroyed, 1)

    def test_adapter_stale_id_rejection(self):
        queue = ControlledQueue()
        generation = queue.admit("slot", 256)
        queue.submit("slot", generation)
        with self.assertRaises(ContractError):
            queue.deliver("slot", generation + 1)
        self.assertEqual(queue.ledger.buffers["slot"].state, "submitted")
        self.assertTrue(queue.ledger.buffers["slot"].pin)


class RealAdapterEvidence(unittest.TestCase):
    def test_real_adapter_trace(self):
        binary = os.environ.get("KOVA_BIN")
        if not binary:
            self.skipTest("KOVA_BIN is not set")
        result = subprocess.run(
            [binary, "run", str(FIXTURE), "--sanitize=mem"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), EXPECTED_TRACE)
        self.assertEqual(set(EXPECTED_TRACE), set(TRACE_FIELDS))


if __name__ == "__main__":
    unittest.main()
