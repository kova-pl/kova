# DWU 053: Registry Dependency Solver

This directory is the acceptance gate for `tools/registry/solver/`. It
validates deterministic PubGrub-style resolution over canonical
`kovar.registry.index/v1` snapshots.

## Coverage

- Diamond dependencies with a conflicting highest candidate, requiring
  backtracking to the highest globally consistent selection.
- Highest compatible non-yanked selection, pins, locks, and explicit yanked
  allowances.
- Additive feature requests and opt-in normal/dev/build dependency groups.
- Missing packages, unpublished pins, dependency cycles, and unsatisfiable
  diamonds with human-readable incompatibility derivation chains.
- Cycle candidates that backtrack to an acyclic lower version.
- Byte-for-byte stable selections and conflict explanations after shuffling
  every package record, dependency array, and JSON member order.
- Canonical JSON and NDJSON round-trips through `tools.registry.index_format`,
  including digest and yanked metadata preservation.
- CLI success and conflict exit behavior in an isolated temporary directory.

The suite uses only the Python standard library, performs no network access,
and never writes fixtures inside the worktree. The runner uses `python3 -B`
and disables bytecode generation, so a passing run leaves the worktree clean.

## Run

```bash
tests/dwu/053/run_tests.sh
```
