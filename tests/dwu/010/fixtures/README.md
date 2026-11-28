# Pinned TZif fixtures

These files are byte-for-byte snapshots of IANA tzdata
`2026e-rearguard` as installed on the fixture host. They are test
inputs for the Kovar `std.time.tzdb` compiler and are intentionally
immutable.

The companion `SHA256SUMS` file pins every input. The DWU test checks
these hashes before compiling so a changed fixture fails loudly instead
of silently changing the expected transition table.

Coverage:

- `UTC.tzif`: fixed zero offset and a POSIX footer.
- `Etc_GMT_plus5.tzif`: fixed negative offset with a quoted POSIX name.
- `America/New_York.tzif`: historical pre-epoch transitions, DST gaps
  and folds, and a north-hemisphere POSIX rule.
- `Europe/Berlin.tzif`: central-European DST transitions and a POSIX
  rule with an explicit transition time.
- `Australia/Lord_Howe.tzif`: a thirty-minute DST adjustment and a
  south-hemisphere rule.

tzdata files are in the public domain. See
<https://www.iana.org/time-zones> for upstream releases.
