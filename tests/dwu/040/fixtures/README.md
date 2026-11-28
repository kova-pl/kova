# Pinned TZif fixtures

These files are byte-for-byte copies of the DWU w1-010 fixtures from IANA
tzdata `2026e-rearguard`. They are immutable inputs for the
`std.time.zoned` acceptance gate.

The test verifies every SHA-256 before compilation. A changed fixture fails
before it can silently alter the expected transition table.

tzdata files are in the public domain. See
<https://www.iana.org/time-zones> for upstream releases.
