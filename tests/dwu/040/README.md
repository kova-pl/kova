# DWU w3-040: zoned date-times

This gate exercises Kovar's `std.time.zoned` package against the pinned IANA
tzdata `2026e-rearguard` fixtures copied from the DWU w1-010 corpus.
Compilable sources use `.keel`; Kovar documentation names use `.kova`.

## Run

```sh
tests/dwu/040/run_tests.sh
```

The runner resolves the compiler in this order:

1. `KEELC`
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

It formats-checks the new sources, type-checks the package, builds the test
binary in a fresh temporary directory, runs it from the repository root, and
removes the temporary directory on every exit path.

Expected final line:

```text
dwu/040: zoned date-time PASS (dirty_files=0)
```

## Coverage

- Canonical names, direct aliases, chained aliases, and UTC aliases
- Explicit invalid-name and unknown-name rejection
- Unambiguous local resolution and exact local/instant round trips
- `America/New_York` spring-forward gap diagnostics
- Gap rejection and shift-forward by the missing interval
- Gap shifting re-reads the active offset and abbreviation at the destination
- Both earlier and later choices for the fall-back overlap
- Zoned formatting with daylight, standard, and historical second-granularity
  offsets, including parser-compatible RFC 3339 UTC fallback
- Elapsed-second arithmetic across spring-forward and calendar-day
  arithmetic that preserves wall time, including the year-9999/10000 boundary
- Instant overflow and zone conversion
- Leap-day resolution, the Unix epoch boundary, and invalid civil dates
- Pinned fixture hashes, source/model digests, input-order reproducibility,
  version-sensitive metadata, and cross-database rejection
