"""KOV-1915 two-request protocol. Run as a module for the KOV-1987 JSON handoff."""
import json
from pathlib import Path
from typing import NamedTuple

from .bmc_apps import graph, check

PACK = Path(__file__).resolve().parents[2] / "tests/fixtures/kov1915/refunds_v1.json"
INPUTS = json.loads(PACK.read_text(encoding="utf-8"))["inputs"]
PAID = INPUTS["pay"]["units"]
AMOUNT = INPUTS["a"]["units"]
DEPTH = 6
NEW, READY, CONFIRMED, UNKNOWN, REJECTED, RETRIED = range(6)


class Ledger(NamedTuple):
    a: int = NEW
    b: int = NEW
    reserved: int = 0
    external: int = 0


def transitions(s, variant):
    for actor in ("a", "b"):
        phase = getattr(s, actor)

        def move(stage, **effects):
            return s._replace(**{actor: stage}, **effects)

        if phase == NEW:
            if s.reserved + AMOUNT > PAID:
                yield actor, "reject", move(REJECTED)
            elif variant == "stale":
                yield actor, "read", move(READY)
            else:
                yield actor, "reserve", move(READY, reserved=s.reserved + AMOUNT)
        elif phase == READY:
            reserved = s.reserved + AMOUNT if variant == "stale" else s.reserved
            yield actor, "pay", move(CONFIRMED, reserved=reserved, external=s.external + AMOUNT)
            if variant != "stale":
                yield actor, "lost_ack", move(UNKNOWN, external=s.external + AMOUNT)
        elif phase == UNKNOWN:
            if variant == "retry":
                yield actor, "retry", move(RETRIED, external=s.external + AMOUNT)
            else:
                # Same transaction key. No second write or success without exact readback.
                yield actor, "deduplicate", move(RETRIED)
        elif phase == RETRIED:
            yield actor, "readback", move(CONFIRMED)


def schedule(variant):
    if variant not in ("stale", "retry", "fixed"):
        raise ValueError("unknown protocol")
    return graph(Ledger(), DEPTH, lambda s: transitions(s, variant),
                 lambda s: dict(phase_a=s.a, phase_b=s.b, reserved=s.reserved, external=s.external),
                 dict(payout=lambda s: s.external <= PAID))


def replay(variant, events):
    schedule(variant)  # Reject unknown protocols even on a partial prefix.
    if not 0 < len(events) <= DEPTH:
        raise ValueError("invalid prefix")
    state = Ledger()
    rows = []
    for actor, event in events:
        state, = [t for a, e, t in transitions(state, variant) if (a, e) == (actor, event)]
        phase = getattr(state, actor)
        rows.append(dict(actor=actor, event=event, external=state.external, reserved=state.reserved,
                         success=phase == CONFIRMED, unknown=phase in (UNKNOWN, RETRIED)))
    return rows


def export():
    if (PAID != 100 or AMOUNT != 60 or INPUTS["b"]["units"] != AMOUNT
            or INPUTS["a"]["key"] == INPUTS["b"]["key"]):
        raise ValueError("KOV-1915 fixture drift")
    cases = {}
    for variant in ("stale", "retry", "fixed"):
        report = check(schedule(variant))
        if variant == "fixed":
            if report["status"] != "bounded_safe":
                raise ValueError("repair failed")
            events = [("a", "reserve"), ("b", "reject"), ("a", "lost_ack"),
                      ("a", "deduplicate"), ("a", "readback")]
        else:
            steps = report["counterexamples"]["payout"]["steps"]
            events = [(s["actor"], s["action"].split("#")[0]) for s in steps]
        cases[variant] = dict(report, events=events, replay=replay(variant, events))
    return dict(schema="kova.bmc.refunds.v1", paid=PAID, amount=AMOUNT,
                valid_single_amount=0 < AMOUNT <= PAID, cases=cases)


if __name__ == "__main__":
    print(json.dumps(export(), sort_keys=True))
