# DWU 005: Deflate

Acceptance coverage for `std/compress/deflate`.

The suite covers:

- Stored, fixed, and dynamic RFC-conformant vectors.
- Empty streams and mixed multi-block streams with `BFINAL`.
- Fixed and dynamic encode/decode round trips, including all 256 octets.
- Dynamic code-length repeat codes and empty/single-code distance alphabets.
- Reserved block types, invalid canonical trees, reserved symbols, invalid
  back-references, bad stored complements, truncation, and trailing bytes.
- Exact output quotas, zero-byte quotas, overlapping copies, and a 40 KiB
  window-bounded round trip.

Run the suite with a temporary build directory:

```sh
./tests/dwu/005/run_tests.sh
```

The runner honors `KEELC`, forwards extra flags such as `--sanitize=mem` to
`keelc test`, defaults to `build/keelc` (falling back to `keelc` on `PATH`),
and removes its temporary directory on exit.
