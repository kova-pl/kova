# DWU w1-010: versioned IANA tzdb

This gate exercises the Kovar `std.time.tzdb` model against pinned IANA
tzdata `2026e-rearguard` TZif files. Compilable sources use the current
bridge suffix `.keel`; Kovar documentation names use `.kova`.

## Run

```sh
tests/dwu/010/run.sh
```

The runner formats-checks the new sources, builds the test binary in a
fresh temporary directory, runs it from the repository root, and removes
the temporary directory on exit. Set `KEELC` or `KOVAR_BIN` to override
the compiler path. Otherwise the runner uses `build/keelc` when present,
then falls back to `keelc` on `PATH`.

Expected final line:

```text
dwu-010 tzdb transitions PASS
```

## Coverage

- Byte-for-byte SHA-256 pins for UTC, `Etc/GMT+5`, `America/New_York`,
  `Europe/Berlin`, and `Australia/Lord_Howe` fixture inputs
- Explicit tzdb version and canonical source/model SHA-256 digests
- Input-order-independent compilation of complete transition tables
- Historical transition ordering and negative/pre-epoch instants
- UTC and fixed-offset lookups, including the low signed-`i64` boundary
- New York spring gaps and fall folds in 2024
- POSIX-footer gaps and folds in 2040, beyond the stored 64-bit table
- POSIX resolution at both supported civil-year endpoints
- Permanent DST across coincident end/start boundaries
- A gap lookup following an `i64::MIN` table transition
- Berlin DST and Lord Howe's thirty-minute adjustment
- Leap-day civil resolution, POSIX-scale conversion for synthetic v1/v4
  leap records, truncation and expiration validation, and local
  gap-boundary reporting
- Zone links, chained links, the 4,096-link limit, alias lookup, and
  sorted alias metadata
- Read-only zone type and transition accessors that cannot invalidate
  the model digest
- Duplicate zones, malformed TZif, invalid names/versions, link cycles,
  unsupported TZif versions, and unknown-zone rejection
