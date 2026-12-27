# KOV-1898 · Pooled handoff synchronization

**Model only.** `witnesses.json` indexes events from zero within each case. Take the
transitive closure of program order and synchronizes-with pairs for happens-before.
The probe tests ordering between the indicated events using RFC 0049 (KOV-1895).
Shortest violations are breadth-first prefixes, not runtime logs. A missing-edge
prefix can reach the read before the writer runs; stale is allowed, not inevitable.

- **R17 / 241:** successful send → matching receive publishes the payload even
  after a delay. Wake or migration alone does not. Early close models an invalid
  attempt to consume without delivery; close does not undo a successful publish.
- **R21 / 280:** publication orders the new worker's access; completion → successful
  join orders return. Retaining access during exclusive transfer violates ownership
  even with fresh data. Cancellation notification has its own send/receive edge;
  a late wake is not publication, and cancelled join is not successful join.
- **RFC 0010 R3:** last access → unpin → release → acquire → bump → reuse.
  Generation alone cannot drain pins. Releasing before unpin can even order the
  last access and still admit an overwrite while pinned.

**Execution only.** From the repository root set `KOVA_BIN` to the compiler,
`KOVA_STD_DIR` to the absolute `std` directory and `KOVA_NO_CACHE=1`. Run
`python -B -m unittest discover -s tests/cli/pooled-sync -v` or CTest
`-R '^kova_pooled_sync_edges$'`. The separate hardware test runs KOV-1824's
existing Kova transfer/cancel and pooled lease fixtures with memory sanitization.
Passing does not establish worker placement, reproduce every modeled schedule,
or prove safety. Regenerate only the model with
`python -B tests/cli/pooled-sync/witness.py --write`.
