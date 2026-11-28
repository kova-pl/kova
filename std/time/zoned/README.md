# std.time.zoned

Kovar's version-pinned zoned civil date-time layer over `std.time.tzdb`.
Compilable sources use the `.keel` bridge suffix; package documentation uses
the Kovar `.kova` naming.

## Zone identity

`ZoneId.lookup(db, name)` and `zone_id(db, name)` resolve a syntactically
valid IANA name or alias to a `ZoneId`. `ZoneId.name` is canonical and
`ZoneId.requested_name` retains the caller's spelling. Chained aliases are
followed, so `Eastern` and `US/Eastern` both canonicalize to
`America/New_York` when those links are present.

Invalid syntax returns `ZonedErr.InvalidZoneName`. A well-formed name absent
from the pinned database returns `ZonedErr.UnknownZone`. Empty names, leading
or repeated slashes, and characters outside the IANA identifier alphabet are
invalid rather than silently ignored.

Every `ZoneId` records `tzdb_version`, `tzdb_digest`, and
`tzdb_source_digest`. All operations that take both a `Tzdb` and a `ZoneId`
verify the model and source digests first. Reusing a handle with a database
compiled under a different version returns `ZonedErr.DatabaseMismatch`
instead of applying the wrong transition table.

## Resolution

`resolve(db, zone, local)` returns `ZonedResolution`:

- `Unique(ZonedDateTime)` for an unambiguous local time.
- `Gap(GapInfo)` for a spring-forward gap, with the transition instant and
  the missing local interval.
- `Ambiguous(Ambiguity)` for a fall-back overlap, with both `earlier` and
  `later` candidates.

`resolve_local_with(db, zone, local, gap_policy, fold_choice)` applies an
explicit policy and returns one `ZonedDateTime`:

- `GapPolicy.Reject` returns `ZonedErr.NonexistentLocalTime`.
- `GapPolicy.ShiftForward` advances by the gap duration. In
  `America/New_York`, `2024-03-10 02:30` becomes `2024-03-10 03:30 -04:00`.
- `FoldChoice.Earlier` selects the earlier instant and offset.
- `FoldChoice.Later` selects the later instant and offset.

`ZoneId.resolve_local(...)` is the method form of the policy API.
`ZoneId.at_instant(...)` and `ZonedDateTime.from_instant(...)` perform the
reverse conversion.

## Instants and arithmetic

`Instant` is a signed Unix-second instant scoped to this package; it is not
the monotonic `std.time.Instant`. Conversions preserve the exact transition
offset and abbreviation.

`ZonedDateTime.plus_seconds` and `minus_seconds` add elapsed time and then
re-resolve the resulting instant in the same zone. A calendar day across a
spring transition can therefore have 23 local hours.

`ZonedDateTime.plus_days` adds nominal local days, preserving the wall clock
and applying the supplied gap/fold policy. This distinguishes elapsed-time
arithmetic from calendar arithmetic.

`ZonedDateTime.to_string()` emits a civil timestamp with the exact historical
offset, including `+HH:MM:SS` when the offset has a second component.
`format_rfc3339()` returns a `Result` and emits a parser-compatible `+HH:MM`
offset or `Z`. When the local representation would require a sub-minute or
out-of-range offset, or a year outside `0000..9999`, it emits the equivalent
UTC timestamp instead. It returns `ZonedErr.TimeOverflow` when the UTC year
cannot be represented by RFC 3339.

## Data metadata

`tzdb_metadata(db)` returns `TzdbMetadata` with the release identifier,
normalized model digest, and raw source digest. `TzdbMetadata.matches`
compares all four fields. `ZoneId.metadata()` returns the same tuple captured
when the zone handle was created, allowing replay or cache consumers to pin
both the IANA release and the exact input data.

This package performs no host timezone discovery, does not read `TZ`, and
does not mutate process-global state.
