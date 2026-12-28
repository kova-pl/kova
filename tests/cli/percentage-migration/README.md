# Percentage migration (KOV-1985, RFC-0059 R2 / RFC-0056)

Run with KOVA_BIN set to the stage1 executable from the repository root.

    python3 -B tests/cli/test_kov1985_percentage_migration.py -v
    "$KOVA_BIN" run --opt=0 tests/cli/percentage-migration/migration.kova

## Replay contract for KOV-1987

Read replay.v1.json independently of the compiler. Each case is independent.
The fixture schema version is separate from the event version. An event is
[version, signed i64 value]. The inclusive lower bound is zero for both
versions. The read result is a current value or an error name. Only v1 rows
have a migration result, either a new event or an error with no output.
InvalidInput on a v1 row stops decoding before conversion. Every valid v1
event must re-encode identically, including 95. No implicit rewrite occurs.

The semantic diff models the same public constructor in two releases with
identical nominal identity and a single i64 layout. KOV-1909 classifies the
declared input change as breaking. The executable replay supplies the actual
counterexample. The snapshots are declarative, not inferred from compiled code.

## Impact inventory and rollback

* Inventory stored rows, event streams, snapshots and queued imports by
  version and value. Count convertible v1 rows (0–90), historical exceptions
  (91–100), invalid rows and unknown versions separately. Preserve source IDs,
  ordering, raw payloads and stream offsets.
* Deploy version-aware readers before enabling v2 writers. Check API/DTO
  producers, replay consumers and derived projections. Reject new 95 input.
  Retain historical 95 for legacy replay and manual review. Never substitute
  90, skip the record or publish a partially migrated stream.
* Under RFC-0056 R3, invalidate stale proof receipts that depend on the v1
  bound. Re-verify affected proofs under the tightened constraint `<= 90`.
  Before cutover, check that every required receipt is present and valid
  for that constraint. Block cutover if any receipt is missing, stale or
  invalid. This fixture does not generate proof receipts.
* Write conversions to a separate projection keyed by source ID. Reconcile
  counts and round trips before cutover. Block cutover on unresolved errors.
* To roll back, pause writers, save the v2 tail and offsets, switch readers
  back to the untouched v1 source and rebuild its projections. Reconcile
  post-cutover writes via a reviewed reverse conversion before resuming.
  Never feed v2 envelopes directly to a v1 decoder.

This fixture covers typed DTOs and in-memory replay. Storage transactions,
wire parsing and operational rollback are outside the executable test.
