"""Strict adapter for the M1 subset of Herd7 7.59 exists reports."""
import re

from matrix import ROOT, read_json

INTEROP = read_json(ROOT / "tests/fixtures/shared_evidence/v1/evidence_interop_v1.json")
TERM = re.compile(r"(\d+:X\d+|[a-z]+|\[[a-z]+\])=(\d+)")


def bindings(terms):
    result = {}
    for term in terms:
        match = TERM.fullmatch(term.strip())
        if not match:
            raise ValueError(f"unsupported binding {term}")
        key, value = match.groups()
        key = key.strip("[]")
        if key in result:
            raise ValueError("duplicate binding")
        result[key] = int(value)
    return result


def condition(predicate):
    match = re.fullmatch(r"exists \((.+)\)", predicate)
    if not match:
        raise ValueError("only positive exists conjunctions are supported")
    return bindings(match[1].split("/\\"))


def parse_exists(stdout, name, predicate):
    pattern = (
        rf"Test {re.escape(name)} Allowed\nStates (\d+)\n"
        r"((?:[^\n]+;\n)+)(Ok|No)\nWitnesses\nPositive: (\d+) Negative: (\d+)\n"
        r"Condition (.+)\n"
        rf"Observation {re.escape(name)} (Never|Sometimes|Always) (\d+) (\d+)\n"
        rf"Time {re.escape(name)} [0-9]+(?:\.[0-9]+)?\nHash=([a-f0-9]{{32}})"
    )
    match = re.fullmatch(pattern, stdout.rstrip("\n"))
    if not match:
        raise ValueError("missing, malformed or duplicate Herd7 report")
    count, lines, answer, pos, neg, query, verdict, yes, no, fingerprint = match.groups()
    target = condition(predicate)
    if condition(query) != target:
        raise ValueError("condition mismatch")
    states = [bindings(line[:-1].split(";")) for line in lines.splitlines()]
    unique = {tuple(sorted(state.items())) for state in states}
    if len(states) != int(count) or len(unique) != len(states):
        raise ValueError("missing or duplicate states")
    if any(state.keys() != states[0].keys() or not target.keys() <= state.keys()
           for state in states):
        raise ValueError("incomplete state")
    hits = sum(target.items() <= state.items() for state in states)
    positive, negative = int(pos), int(neg)
    if ((yes, no) != (pos, neg) or positive < hits or negative < len(states) - hits
            or answer != ("Ok" if hits else "No")
            or verdict != ("Never" if not hits else "Always" if hits == len(states) else "Sometimes")
            or bool(positive) != bool(hits) or bool(negative) != (hits < len(states))):
        raise ValueError("inconsistent verdict, witnesses or states")
    return dict(verdict=verdict, positive=positive, negative=negative,
                states=states, condition=query, herd_hash=fingerprint)


def envelope(status, detail, observation=None):
    """Use KOV-1827 non-proof anchors and keep the model verdict separate."""
    categories = INTEROP["categories"]
    if status == "ok":
        anchor = categories["positive_and_non_upgrade_anchors"]["verify_not_checked"]
    elif status == "cancelled":
        anchor = categories["partial_coverage"]["verify_anchor_kov1817"]
    else:
        key = {"timeout": "timeout", "conflict": "counterexample"}.get(status, "tool_error")
        anchor = categories[key]["verify"]
    fields = {key: anchor[key] for key in
              ("verdict", "status", "evidence_class", "exit_code", "ok", "proved")}
    if (INTEROP["schema"] != "kova.evidence.interop.v1" or fields["proved"] is not False
            or fields["status"] not in INTEROP["forbidden_upgrades_to_proved"]):
        raise ValueError("invalid shared evidence anchor")
    return dict(schema=INTEROP["schema"], verify=fields, kind="model",
                hardware_verified=False, optimization_allowed=False,
                model_status=status, detail=detail, observation=observation)
