# DWU 076: Registry Lock, Trust, and Offline Replay

This directory is the acceptance gate for `tools/registry/lock_trust/`. It
validates canonical signed lockfiles, Ed25519 trust decisions, atomic cache
staging, offline replay, and integration with the registry index and solver.

## Coverage

- Golden signed lockfile serialization, canonical round-trips, digest
  preimages, edge/package order independence, and signature normalization.
- Duplicate packages and edges, cycles, missing targets, source mismatch,
  signer mismatch, malformed signatures, unknown fields, and digest tampering.
- RFC 8032 Ed25519 vectors plus active, revoked, explicitly expired, and
  time-expired signer keys.
- Whole-index and per-package index signatures over canonical payloads.
- Lock generation from solver resolutions, required dependency completeness,
  source/index cross-checks, and Git artifact identity.
- Content-addressed cache hits, missing/corrupt objects, interrupted fetches,
  digest-mismatch aborts, crash-left staging files, and idempotent commits.
- Offline replay with all-artifact preflight, output materialization, unknown
  and revoked signer rejection, and missing/corrupt cache failures.
- CLI success and failure paths for `lock`, `verify`, `replay`, and `trust`,
  including deterministic JSON output, text output, and exit codes.

The suite uses only the Python standard library, performs no network access,
and writes temporary data outside the worktree.

## Run

```bash
tests/dwu/076/run_tests.sh
```

The shell runner uses `python3 -B` and the Python runner disables bytecode
generation, so a passing run leaves the worktree unchanged.

## Fixtures

`fixtures/lockfile.json` is a canonical signed lock for the shared release
snapshot. `fixtures/trust_store.json` is the matching canonical key ring.
`fixtures/malformed/cases.json` maps every malformed lockfile fixture to its
stable `LockTrustError.code`, and the tests assert that no fixture is silently
ignored.
