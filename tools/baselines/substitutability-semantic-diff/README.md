# Substitutability semantic diff (KOV-1909)

This tooling compares two public API snapshots without treating name
similarity as semantic equivalence. It is explicitly test/tooling-only: there
are no compiler, `std/`, runtime, or C++ changes in this ticket.

## Inputs

`compare` accepts the checked-in `kova.api-surface.v1` JSON from
`kova inspect api-surface --json`, compiler `keel.analysis.v1` snapshots from
`kova check --emit-analysis=...`, or a versioned fixture snapshot
(`kova.substitutability.snapshot.v1`). Declaration identity is canonical
symbol/package/owner/trait/kind, along with target triple, pointer width and
ABI.

## How to run

```text
python tools/baselines/substitutability-semantic-diff/classify.py \
  --before before.json --after after.json --strict
```

Use `--format=text` for a human-readable report. The JSON schema is
`kova.substitutability.diff.v1`.

## Classification rules

- `breaking`: widened preconditions, lost return guarantees, widened error
  sets, changed failure-return policy, phase-vs-total deadlines, lost Copy,
  tightened Clone conditions, added suspension, changed ABI, nominal changes
  under the same layout, or aspect execution order/call count/error-path drift.
- `needs_review`: semantic changes that cannot be proven safe from the
  supplied snapshots, such as widened output domains, narrowed errors, looser
  total deadlines, or layout changes without a nominal contract.
- `derived_fact_change`: implementation facts changed while public promises
  stayed intact; it is caller-compatible but remains separately visible.
- `incomparable`: missing or changed stable identity, target, pointer width,
  or ABI. It never collapses into `compatible`.
- `compatible`: no observed public promise was weakened.

Performance and backend options are emitted under `performance_hints`; they
are never treated as compatibility guarantees. Real call sites for public
capability changes are retained in the report when supplied.
