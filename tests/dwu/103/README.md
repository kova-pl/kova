# DWU 103: negotiated bounded HTTP compression

Acceptance coverage for `std/http/mw_compress/**`.

The suite covers:

- `Accept-Encoding` q-value ordering, ties, wildcard overrides, `q=0`,
  malformed weights, case-insensitive tokens, multiple fields, empty fields,
  and the `x-gzip` alias.
- Explicit identity preference, unlisted identity fallback, unsupported coding
  fallback, and rejection when every coding is excluded.
- Bounded gzip and Deflate round trips with RFC 1952 header/CRC32/ISIZE checks
  and RFC 1950 zlib header/Adler-32 checks.
- `Content-Encoding` selection, existing-header preservation, and
  `Vary: Accept-Encoding` creation, merging, duplicate avoidance, and
  `Vary: *` preservation.
- Skip decisions for HEAD, small bodies, 204, 304, compressed media types,
  event streams, and responses that already carry `Content-Encoding`.
- Input, output, and working-memory quotas including a boundary case where the
  source fits but peak compression memory does not; invalid limits;
  not-acceptable negotiation; incompressible-body fallback; and retaining an
  encoded body when the request excludes identity.
- Single-byte and prime-size write chunks, repeated request processing, and
  regular plus `--sanitize=mem` execution.

Run the suite from the repository root:

```sh
tests/dwu/103/run_tests.sh
```

The runner resolves `KEELC`, then `build/keelc`, then a sibling checkout, then
`keelc` on `PATH`. It uses a temporary compiler directory and requires the
three touched sources to pass `keelc fmt --check`.
