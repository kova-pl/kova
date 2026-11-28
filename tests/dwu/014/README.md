# DWU 014: Kovar Registry Index Format

This directory is the acceptance gate for `tools/registry/index_format/`.
It validates the `kovar.registry.index/v1` snapshot schema, strict JSON and
NDJSON codecs, canonical serializer, digest contract, and fail-closed
validation rules.

## Coverage

- Golden canonical JSON and NDJSON snapshots with stable epoch and digest.
- Byte-for-byte round-trips from JSON to NDJSON and back.
- Shuffled object members, package arrays, dependency arrays, and feature
  arrays under fixed and randomized hash seeds.
- SemVer precedence and canonical dependency requirement normalization.
- Tarball and Git source identities, SHA-256 artifact digest normalization,
  signature key IDs, and immutable HTTPS URL checks.
- Yanked versions with mandatory reasons and unyanked versions that forbid one.
- A corpus of malformed snapshots covering duplicate JSON keys, duplicate
  versions and dependencies, missing digests, bad digests, invalid SemVer,
  bad epochs, unknown fields, unsafe URLs, and corrupt NDJSON headers.

The tool and tests are dependency-free and target Python 3.10 or newer. They do
not perform network I/O and write temporary files outside the repository.

## Run

```bash
tests/dwu/014/run_tests.sh
```

The shell runner uses `python3 -B` and the Python runner disables bytecode
generation, so a passing run leaves the worktree unchanged.

## Fixtures

`fixtures/golden/index_snapshot.json` is the canonical one-line JSON snapshot;
`fixtures/golden/index_snapshot.ndjson` is the canonical header-plus-records
encoding. Both carry the same digest:

```text
sha256:22b442b7e2496f4bb980f7a4951207164c45ee7216414c686d08a63c85bb6d0f
```

`fixtures/malformed/cases.json` maps each rejection fixture to its stable
`IndexFormatError.code`. The test asserts that every fixture is consumed and
that no undeclared fixture is silently ignored.

The public API and format contract are documented in
`tools/registry/index_format/README.md`. Documentation uses the Kovar name and
`*.kova` source suffix; this Python tooling remains implementation support for
that package ecosystem.
