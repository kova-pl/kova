# Compiler-query contract (v1)

This directory is the standalone v0.5.0 contract and reference fixture module
for the compiler-query boundary shared by:

- `kovar daemon` (warm workspace owner),
- `kovar mcp` (native stdio MCP), and
- the browser playground worker.

It is intentionally not wired into the compiler yet. The contract can be
consumed by daemon, MCP, playground, and parity work before those modules land.

## Contents

- `compiler-query.contract.md` - normative protocol, snapshot, cancellation,
  diagnostics, and parity rules.
- `schema/compiler-query.v1.schema.json` - canonical request/result envelopes,
  all operation payloads, diagnostics, spans, fixes, and the tool-catalog shape.
- `schema/mcp-tools.v1.json` - the exactly-seven MCP tool inventory.
- `fixtures/corpus/demo.json` - deterministic source corpus, variant diagnostics,
  symbols, hovers, and tests.
- `fixtures/project/` - the fixture sources and unsaved overlay variants.
- `fixtures/scenarios/` - executable snapshot isolation, workspace-reopen
  monotonicity, cancellation (including non-cancellable targets), protocol-error,
  check-mode publication, pinned test resolution, and seven-operation
  request/result trajectories.
- `fixtures/parity/` - cold one-shot versus warm overlay result fixtures.
- `verify.py` - standard-library reference validator and state machine.
- `run_tests.sh` - convenience wrapper around `verify.py`.

## Verify

```sh
python3 contracts/compiler-query/verify.py
```

or:

```sh
bash contracts/compiler-query/run_tests.sh
```

The script prints one `PASS` line per check and exits non-zero on the first
failure. It exercises only files in this directory and uses no network.

## Design summary

- Snapshots are immutable and pinned by `snapshot_id` plus exact `revision`.
- `workspace_revision` and `overlay_revision` only increase; every accepted
  overlay produces a new logical revision. Snapshots also bind resolved
  dependency fingerprints.
- Diagnostics carry `severity`, `code`, `span`, `revision`, and ordered
  `fixes`; publication never moves backwards and cancelled work publishes
  nothing.
- Requests carry client-generated request IDs and cancellation tokens.
  Cooperative and preemptive cancellation have identical observable outcomes.
- Unknown operations return a schema-valid `E_UNKNOWN_OP` result that preserves
  the unknown operation name; non-cancellable targets acknowledge
  `not_cancellable` without changing state.
- The seven operations are `open_snapshot`, `update_overlay`, `check`,
  `diagnostics`, `hover_or_symbols`, `run_test`, and `cancel`.
- Cold one-shot output and warm daemon/MCP output share a semantic digest that
  ignores revision pinning but covers target, options, diagnostics, spans, and
  fixes.
