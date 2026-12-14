# std.time.tzdb

Keel's versioned IANA transition model. The package is deliberately
host-agnostic: callers provide immutable TZif bytes and an explicit tzdb
release identifier. No system timezone discovery or host `TZ` mutation
occurs.

## Compilation

`TzifInput` binds a canonical zone name to a raw TZif file. `ZoneLink`
adds an IANA alias. `compile_tzdb(tzdb_version, inputs, links)` validates both
32-bit and 64-bit TZif headers, leap-record extents and corrections,
transition ordering, type indices, abbreviations, and the newline-delimited
POSIX footer. Leap-aware transition instants are converted from UNIX leap
time to the POSIX time scale, including version 4 truncation and expiration
tables.

The explicit `Tzdb.tzdb_version` is retained alongside the matching
`Tzdb.version` field. Zones and links are canonicalized before hashing,
so input order does not affect either digest. `source_digest` covers the
versioned raw inputs;
`digest` covers the normalized model (zone names, types, transitions, and
resolved link aliases).

## Lookup

The primary APIs are available both as methods and free functions:

- `offset_at(zone, at: Timestamp)` returns the UTC offset, DST flag, and
  abbreviation active at an instant.
- `resolve_local(zone, civil_dt)` returns `Unique`, `Gap`, or `Fold`.
  A gap includes the missing local interval and the transition instant.
  A fold returns both valid instants as `earlier` and `later`.

Historical transitions use the 64-bit TZif table. Instants after the last
stored transition use the parsed POSIX footer, including `M`, `J`, and
day-of-year rules, explicit transition times, and UTC/standard/wall bases.
Coincident DST end/start pairs are collapsed so all-year DST remains in
effect across the year boundary.
Gap scans are restricted to the query's possible UTC instants, so extreme
table entries cannot overflow otherwise unrelated civil resolutions.
Civil resolution accepts years `-9999..9999`; the POSIX evaluator covers
the adjacent UTC years `-10000..10000`.

`Tzdb` and `Zone` are shared handles. Zone transition and type tables are
private; use `transition_count`/`transition_at` and
`type_count`/`type_at` for read-only indexed access. Destroy only the
owning `Tzdb` once, after all lookups are complete.

## Validation

Malformed TZif data is rejected as `MalformedTzif`, unsupported format
versions as `UnsupportedTzifVersion`, malformed footer rules as
`InvalidFooter`, and unknown names as `UnknownZone`. Duplicate zones,
aliases, alias cycles, invalid names, and dangling links are compile-time
errors, not lookup-time surprises.
